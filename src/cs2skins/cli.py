"""Command line entry point: `cs2skins <command>`.

The pipeline, in the order a fresh clone should run it:

    cs2skins init-db            create the database and the schema
    cs2skins ingest-metadata    pull ByMykel CSGO-API, load items/collections
    cs2skins build-universe     contract universe + pricing universe
    cs2skins fetch-fx           today's EUR and CNY rates
    cs2skins snapshot-prices    one pass over every enabled venue
    cs2skins build-fair-value   apply the fair-value rule
    cs2skins evaluate-contracts enumerate, evaluate, filter and rank contracts
    cs2skins export             parquet dumps for notebooks

    cs2skins refresh            the scheduled job: fx, snapshot, fair value,
                                evaluate, export
    cs2skins status             what is loaded and what the last pulls did

Analysis and publishing, run when wanted:

    cs2skins rank               print the latest ranked table
    cs2skins validate-prices    Phase 2 diagnostics (cross-venue fit, min sales)
    cs2skins dynamics           Phase 3: refresh gaps, days-positive, event study
    cs2skins optimize           Phase 4: best inputs for a budget and target
    cs2skins export-site        Phase 5: write site/data/*.json for the dashboard

Each command is independently runnable and idempotent, so a failed step can be
retried without redoing the ones before it.
"""

from __future__ import annotations

import argparse
import io
import logging
import sys
from datetime import date, datetime

from .config import Config, load_config
from .db import scalar, session, table_counts

EXIT_OK = 0
EXIT_FAILED = 1


def _echo(*parts: object) -> None:
    """Print to stdout with Windows-safe encoding.

    Skin names contain characters (the star on knives, the StatTrak trademark)
    that the Windows console codepage cannot encode, and an unhandled
    UnicodeEncodeError mid-pass would lose the run.
    """
    text = " ".join(str(p) for p in parts)
    encoding = sys.stdout.encoding or "utf-8"
    sys.stdout.write(text.encode(encoding, errors="replace").decode(encoding) + "\n")
    sys.stdout.flush()


def _configure_logging(verbosity: int) -> None:
    """Per-request logging to stderr, so stdout keeps the summary only.

    -v   one line per HTTP request (status, size, elapsed), one per retry or
         back-off, and one per name in a per-item pass.
    -vv  also the rate limiter's own sleeps between requests.
    """
    if verbosity <= 0:
        logging.getLogger("cs2skins").setLevel(logging.WARNING)
        return
    level = logging.INFO if verbosity == 1 else logging.DEBUG
    # Skin names carry characters the Windows console codepage cannot encode.
    stream = io.TextIOWrapper(
        sys.stderr.buffer, encoding=sys.stderr.encoding or "utf-8",
        errors="replace", line_buffering=True,
    )
    handler = logging.StreamHandler(stream)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")
    )
    root = logging.getLogger("cs2skins")
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)
    root.propagate = False
    # requests/urllib3 are noisy at DEBUG and say nothing the lines above do not.
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def _parse_date(raw: str | None) -> date | None:
    if not raw:
        return None
    return datetime.strptime(raw, "%Y-%m-%d").date()


# ---- commands -------------------------------------------------------------

def cmd_init_db(cfg: Config, args: argparse.Namespace) -> int:
    with session(cfg.database) as con:
        counts = table_counts(con)
    _echo(f"database ready at {cfg.database}")
    _echo(f"{len(counts)} tables; {sum(counts.values())} rows total")
    return EXIT_OK


def cmd_ingest_metadata(cfg: Config, args: argparse.Namespace) -> int:
    from .metadata import ingest_metadata

    with session(cfg.database) as con:
        reports = ingest_metadata(cfg, con, offline=args.offline)
        for report in reports:
            _echo(report.summary())
            for warning in report.warnings[:10]:
                _echo(f"  note: {warning}")
        counts = table_counts(con)
    for table in ("skins", "items", "collections", "collection_skins", "crate_rare_pool"):
        _echo(f"  {table}: {counts.get(table, 0)}")
    return EXIT_OK


def cmd_build_universe(cfg: Config, args: argparse.Namespace) -> int:
    from .universe import build_universe

    with session(cfg.database) as con:
        report = build_universe(cfg, con)
        _echo(report.summary())
        for note in report.notes:
            _echo(f"  note: {note}")
        _echo(f"  knife/glove pools built: {report.knife_pools}")
        infeasible = con.execute(
            "SELECT reason, COUNT(*) FROM tradeup_pools WHERE NOT feasible "
            "GROUP BY 1 ORDER BY 2 DESC"
        ).fetchall()
        for reason, count in infeasible:
            _echo(f"  infeasible: {count} pools - {reason}")
    return EXIT_OK


def cmd_fetch_fx(cfg: Config, args: argparse.Namespace) -> int:
    from .fx import backfill_rates, fetch_rates

    with session(cfg.database) as con:
        if args.since:
            start = _parse_date(args.since)
            written, problems = backfill_rates(cfg, con, start, date.today())
            _echo(f"fx backfill {start} to {date.today()}: {written} rates written")
            for problem in problems[:5]:
                _echo(f"  {problem}")
        else:
            written, message = fetch_rates(cfg, con, _parse_date(args.on))
            _echo(f"fx: {written} rates written; {message}")
    return EXIT_OK


def cmd_snapshot_prices(cfg: Config, args: argparse.Namespace) -> int:
    from .fx import FxConverter, fetch_rates
    from .prices import VENUE_QUEUES, VENUE_SNAPSHOTS
    from .universe import pricing_names

    requested = args.venue or list(VENUE_SNAPSHOTS)
    unknown = [v for v in requested if v not in VENUE_SNAPSHOTS]
    if unknown:
        _echo(f"unknown venue(s): {unknown}; known: {sorted(VENUE_SNAPSHOTS)}")
        if "steam" in unknown:
            _echo(
                "  steam is not a price source (decision 2026-11-09, see docs/SCOPE.md)"
            )
        return EXIT_FAILED

    with session(cfg.database) as con:
        names = pricing_names(con)
        if not names:
            _echo("pricing universe is empty; run `cs2skins build-universe` first")
            return EXIT_FAILED
        _echo(f"pricing universe: {len(names)} market_hash_names")

        fetch_rates(cfg, con)
        fx = FxConverter(con)

        failures = 0
        for venue in requested:
            kwargs = {"fx": fx}
            venue_names = names
            if venue != "skinport":
                kwargs["limit"] = args.limit
            if venue in VENUE_QUEUES:
                venue_names, queue_summary = VENUE_QUEUES[venue](cfg, con, names)
                _echo(queue_summary)
                if not venue_names:
                    _echo(f"{venue}: nothing to do this run")
                    continue
            result = VENUE_SNAPSHOTS[venue](cfg, con, venue_names, **kwargs)
            _echo(result.summary())
            if result.skip_reason and not result.skipped:
                _echo(f"  {result.skip_reason}")
            for error in result.errors[:3]:
                _echo(f"  error: {error[:200]}")
            if not result.skipped and result.inserted == 0:
                failures += 1

        total = scalar(con, "SELECT COUNT(*) FROM price_observations")
        _echo(f"price_observations now holds {total} rows")

    if failures == len(requested):
        _echo("every venue failed or returned nothing")
        return EXIT_FAILED
    return EXIT_OK


def _observation_dates(con) -> list[date]:
    """Every date with at least one price observation, oldest first."""
    return [
        row[0]
        for row in con.execute(
            "SELECT DISTINCT CAST(observed_at AS DATE) FROM price_observations "
            "WHERE executable ORDER BY 1"
        ).fetchall()
    ]


def cmd_build_fair_value(cfg: Config, args: argparse.Namespace) -> int:
    from .transform import build_fair_value

    with session(cfg.database) as con:
        if getattr(args, "all_dates", False):
            # Rebuild history after a pricing-rule change, so every stored day
            # is priced by the same rule.
            written = 0
            for day in _observation_dates(con):
                report = build_fair_value(cfg, con, day)
                written += report.rows_written
                _echo(report.summary())
            return EXIT_OK if written else EXIT_FAILED
        report = build_fair_value(cfg, con, _parse_date(args.as_of))
        _echo(report.summary())
        for warning in report.warnings:
            _echo(f"  warning: {warning}")
    return EXIT_OK if report.rows_written else EXIT_FAILED


def cmd_evaluate_contracts(cfg: Config, args: argparse.Namespace) -> int:
    from .rank import evaluate_contracts

    with session(cfg.database) as con:
        if getattr(args, "all_dates", False):
            days = [
                row[0]
                for row in con.execute(
                    "SELECT DISTINCT as_of FROM fair_value ORDER BY 1"
                ).fetchall()
            ]
        else:
            days = [_parse_date(getattr(args, "as_of", None))]
        stored = 0
        for day in days:
            report = evaluate_contracts(cfg, con, day)
            stored += report.stored
            _echo(report.summary())
            for warning in report.warnings:
                _echo(f"  note: {warning}")
        if report.topup_queued:
            _echo(f"  csfloat top-up queue: {report.topup_queued} names")
    return EXIT_OK if stored else EXIT_FAILED


def cmd_rank(cfg: Config, args: argparse.Namespace) -> int:
    from .rank import ranked_table

    with session(cfg.database, read_only=True) as con:
        table = ranked_table(con, _parse_date(args.as_of), args.limit)
        if args.variant:
            table = table[table["variant"] == args.variant]
    if table.empty:
        _echo("no ranked contracts; run `cs2skins evaluate-contracts` first")
        return EXIT_FAILED
    _echo(
        f"{'#':>4} {'cost':>8} {'EV':>8} {'ret':>7} {'lower':>7} {'P(win)':>6} "
        f"{'p10':>8} {'sales':>5}  contract"
    )
    for row in table.itertuples(index=False):
        flags = ("*" if row.float_sensitive else "") + (
            "" if row.confidence == "high" else f" [{row.confidence}]"
        )
        tag = "ST " if row.variant == "stattrak" else ""
        _echo(
            f"{row.rank:>4} {row.cost_usd:>8.2f} {row.ev_usd:>8.2f} "
            f"{row.expected_return:>+7.1%} {row.lower_bound_return:>+7.1%} "
            f"{row.mc_prob_profit:>6.0%} {row.p10_usd:>8.2f} "
            f"{row.min_outcome_sales:>5}  {tag}{row.description}{flags}"
        )
    _echo("")
    _echo("ret = expected return, lower = return at EV minus one SD of the EV,")
    _echo("p10 = 10th percentile payoff, sales = 30-day sales of the thinnest outcome,")
    _echo("* = an outcome changes wear tier inside the input tier's float range.")
    return EXIT_OK


def cmd_validate_prices(cfg: Config, args: argparse.Namespace) -> int:
    from .validate import run_validation

    with session(cfg.database, read_only=True) as con:
        report = run_validation(cfg, con, _parse_date(args.as_of))
    for line in report.lines():
        _echo(line)
    current = int(cfg.fair_value.get("min_sale_count", 5))
    if report.recommended_min_sales and report.recommended_min_sales != current:
        _echo(
            f"   config/fees.yaml has min_sale_count: {current}; "
            "change it by hand if you accept the estimate"
        )
    return EXIT_OK


def cmd_dynamics(cfg: Config, args: argparse.Namespace) -> int:
    from .dynamics import run_dynamics

    with session(cfg.database, read_only=True) as con:
        for line in run_dynamics(cfg, con):
            _echo(line)
    return EXIT_OK


def cmd_optimize(cfg: Config, args: argparse.Namespace) -> int:
    from .optimize import optimize

    with session(cfg.database, read_only=True) as con:
        result = optimize(
            cfg, con, args.budget, target=args.target, wear=args.wear,
            variant="stattrak" if args.stattrak else "normal",
            input_rarity=args.rarity, as_of=_parse_date(args.as_of),
        )
    goal = f"target {args.target}" + (f" ({args.wear})" if args.wear else "") \
        if args.target else "best lower-bound profit"
    _echo(f"budget ${args.budget:,.2f}, {goal}, prices as of {result['as_of']}")
    if result["note"]:
        _echo(f"  {result['note']}")
    for key in ("milp", "greedy"):
        solution = result[key]
        if solution is None:
            continue
        _echo("")
        _echo(f"  {solution.describe()}")
        if key == "milp":
            for cand, n in solution.parts:
                _echo(
                    f"    buy {n:>2} x {cand.name} at about ${cand.cost:.2f} on "
                    f"{cand.buy_venue} (float near {cand.float_value:.3f})"
                )
            for outcome in solution.outcomes[:12]:
                _echo(
                    f"    {outcome['probability']:>6.1%}  {outcome['name']}  "
                    f"net ${outcome['sell_net_usd']:.2f}  float {outcome['float_value']:.3f}"
                )
    return EXIT_OK if result["milp"] else EXIT_FAILED


def cmd_export_site(cfg: Config, args: argparse.Namespace) -> int:
    from .site_export import export_site

    with session(cfg.database, read_only=True) as con:
        summary = export_site(cfg, con, _parse_date(args.as_of))
    _echo(
        f"site data for {summary['as_of']} written to {summary['dir']}: "
        f"{summary['contracts']} contracts, {summary['budgets']} optimizer budgets, "
        f"{summary['bytes'] / 1024:.0f} KB"
    )
    return EXIT_OK if summary["contracts"] else EXIT_FAILED


def cmd_load_events(cfg: Config, args: argparse.Namespace) -> int:
    from .events import event_table, load_seed_events

    with session(cfg.database) as con:
        count = load_seed_events(cfg, con)
        _echo(f"loaded {count} curated events from config/events.yaml")
        for event_date, event_id, kind, name, confirmed in event_table(con):
            flag = "" if confirmed else "  (unconfirmed)"
            _echo(f"  {event_date}  {kind:<14} {name}{flag}")
    return EXIT_OK


def cmd_harvest_events(cfg: Config, args: argparse.Namespace) -> int:
    from .events import harvest_candidates

    with session(cfg.database) as con:
        seen, stored = harvest_candidates(
            cfg, con, count=args.count, only_interesting=not args.all
        )
        _echo(f"steam news: {seen} items seen, {stored} candidates stored")
        _echo("review event_candidates and promote real events into config/events.yaml")
    return EXIT_OK


def cmd_export(cfg: Config, args: argparse.Namespace) -> int:
    from .transform import export_analysis_tables

    with session(cfg.database) as con:
        written = export_analysis_tables(cfg, con)
    _echo(f"exported to {cfg.export_dir}")
    for name, count in written:
        _echo(f"  {name}.parquet: {count} rows")
    return EXIT_OK


def cmd_refresh(cfg: Config, args: argparse.Namespace) -> int:
    """The scheduled job. Metadata is not refreshed here; it changes rarely."""
    steps = [
        ("fetch-fx", cmd_fetch_fx, argparse.Namespace(on=None, since=None)),
        (
            "snapshot-prices",
            cmd_snapshot_prices,
            argparse.Namespace(venue=args.venue, limit=args.limit, verbose=args.verbose),
        ),
        ("build-fair-value", cmd_build_fair_value, argparse.Namespace(as_of=None)),
        ("evaluate-contracts", cmd_evaluate_contracts, argparse.Namespace(as_of=None)),
        ("export", cmd_export, argparse.Namespace()),
    ]
    worst = EXIT_OK
    for label, func, namespace in steps:
        _echo(f"--- {label}")
        code = func(cfg, namespace)
        worst = max(worst, code)
    return worst


def cmd_status(cfg: Config, args: argparse.Namespace) -> int:
    from .ingest import ingest_log

    _echo(f"database: {cfg.database}")
    _echo(f"raw dir:  {cfg.raw_dir}")
    if not cfg.database.exists():
        _echo("not created yet; run `cs2skins init-db`")
        return EXIT_OK

    with session(cfg.database, read_only=True) as con:
        _echo("")
        _echo("rows by table")
        for name, count in table_counts(con).items():
            if count:
                _echo(f"  {name:<28} {count:>9,}")

        pools = con.execute(
            "SELECT route, feasible, COUNT(*) FROM tradeup_pools GROUP BY 1, 2 "
            "ORDER BY 1, 2"
        ).fetchall()
        if pools:
            _echo("")
            _echo("trade-up pools")
            for route, feasible, count in pools:
                _echo(f"  {route:<14} {'feasible' if feasible else 'invalid':<10} {count:>6}")

        coverage = con.execute(
            "SELECT role, variant, rarity, n_names, n_priced, n_high_conf "
            "FROM v_price_coverage ORDER BY n_names DESC"
        ).fetchall()
        if coverage:
            _echo("")
            _echo(
                f"  {'role':<8} {'variant':<9} {'rarity':<16} {'names':>7} "
                f"{'priced':>7} {'high':>7}"
            )
            for role, variant, rarity, n_names, n_priced, n_high in coverage:
                _echo(
                    f"  {role:<8} {variant:<9} {rarity or '-':<16} {n_names:>7,} "
                    f"{n_priced or 0:>7,} {n_high or 0:>7,}"
                )

        _echo("")
        _echo("recent ingests")
        for requested_at, source, ok, status, rows, error in ingest_log(con, 12):
            flag = "ok " if ok else "FAIL"
            detail = f" {error[:70]}" if error else ""
            _echo(
                f"  {requested_at:%Y-%m-%d %H:%M}  {flag} {source:<24} "
                f"{rows if rows is not None else '-':>8}{detail}"
            )

    _echo("")
    _echo("fees in use (confirmed flag from config/fees.yaml)")
    for name, venue in cfg.venues.items():
        kind = "executable" if venue.executable else "reference only"
        mark = "confirmed" if venue.confirmed else "UNCONFIRMED"
        _echo(
            f"  {name:<10} seller {venue.seller_fee:>6.1%}  buyer "
            f"{venue.buyer_fee:>5.1%}  {kind:<14} {mark}"
        )
    return EXIT_OK


def cmd_check_venues(cfg: Config, args: argparse.Namespace) -> int:
    """Probe each venue so a credential or endpoint problem surfaces early."""
    from .prices import csfloat

    ok, message = csfloat.probe(cfg)
    _echo(f"csfloat: {'ok' if ok else 'unavailable'} - {message}")
    _echo("skinport: no credentials needed")
    return EXIT_OK


# ---- parser ---------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cs2skins",
        description="CS2 skin economy: price pipeline and trade-up contract evaluator",
    )
    parser.add_argument("--root", help="project root; defaults to the repo this lives in")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="create the database and schema").set_defaults(
        func=cmd_init_db
    )

    metadata = sub.add_parser(
        "ingest-metadata", help="pull and load ByMykel CSGO-API metadata"
    )
    metadata.add_argument(
        "--offline",
        action="store_true",
        help="reparse the newest archived payload instead of fetching",
    )
    metadata.set_defaults(func=cmd_ingest_metadata)

    sub.add_parser(
        "build-universe", help="build the contract and pricing universes"
    ).set_defaults(func=cmd_build_universe)

    fx = sub.add_parser("fetch-fx", help="fetch FX rates")
    fx.add_argument("--on", help="a single date (YYYY-MM-DD)")
    fx.add_argument("--since", help="backfill daily rates from this date to today")
    fx.set_defaults(func=cmd_fetch_fx)

    snapshot = sub.add_parser("snapshot-prices", help="one price pass per venue")
    snapshot.add_argument(
        "--venue", action="append", help="venue to run; repeatable, default all enabled"
    )
    snapshot.add_argument(
        "--limit",
        type=int,
        help="cap the names fetched from per-item venues (CSFloat). "
        "Useful for a smoke test.",
    )
    snapshot.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=0,
        help="log every request to stderr with status and timing; "
        "-vv adds the rate limiter's sleeps",
    )
    snapshot.set_defaults(func=cmd_snapshot_prices)

    fair = sub.add_parser("build-fair-value", help="apply the fair-value rule")
    fair.add_argument("--as-of", help="as-of date (YYYY-MM-DD), default today")
    fair.add_argument(
        "--all-dates", action="store_true",
        help="rebuild every date that has observations (after a rule change)",
    )
    fair.set_defaults(func=cmd_build_fair_value)

    evaluate = sub.add_parser(
        "evaluate-contracts", help="enumerate, evaluate, filter and rank contracts"
    )
    evaluate.add_argument("--as-of", help="as-of date, default the latest fair value")
    evaluate.add_argument(
        "--all-dates", action="store_true", help="every date that has a fair value"
    )
    evaluate.set_defaults(func=cmd_evaluate_contracts)

    validate = sub.add_parser(
        "validate-prices", help="Phase 2: cross-venue fit, CSFloat premium, min sales"
    )
    validate.add_argument("--as-of", help="as-of date, default the latest observation")
    validate.set_defaults(func=cmd_validate_prices)

    sub.add_parser(
        "dynamics", help="Phase 3: coverage, days-positive, returns, event study"
    ).set_defaults(func=cmd_dynamics)

    optimize = sub.add_parser(
        "optimize", help="Phase 4: best ten inputs for a budget and optional target"
    )
    optimize.add_argument("--budget", type=float, required=True, help="USD for all ten inputs")
    optimize.add_argument("--target", help='outcome skin without wear, e.g. "AK-47 | Redline"')
    optimize.add_argument(
        "--wear", choices=["Factory New", "Minimal Wear", "Field-Tested",
                           "Well-Worn", "Battle-Scarred"],
        help="wear tier the target must land in",
    )
    optimize.add_argument("--rarity", help="input rarity; default all configured")
    optimize.add_argument("--stattrak", action="store_true")
    optimize.add_argument("--as-of", help="as-of date, default the latest fair value")
    optimize.set_defaults(func=cmd_optimize)

    site = sub.add_parser(
        "export-site", help="Phase 5: write site/data/*.json for the dashboard"
    )
    site.add_argument("--as-of", help="as-of date, default the latest evaluation")
    site.set_defaults(func=cmd_export_site)

    rank = sub.add_parser("rank", help="print the ranked contract table")
    rank.add_argument("--as-of", help="as-of date, default the latest evaluation")
    rank.add_argument("--limit", type=int, default=25)
    rank.add_argument("--variant", choices=["normal", "stattrak"])
    rank.set_defaults(func=cmd_rank)

    sub.add_parser(
        "load-events", help="load the curated Valve event timeline"
    ).set_defaults(func=cmd_load_events)

    harvest = sub.add_parser(
        "harvest-events", help="pull Steam news into event_candidates for review"
    )
    harvest.add_argument("--count", type=int, default=200)
    harvest.add_argument(
        "--all", action="store_true", help="store every news item, not just likely ones"
    )
    harvest.set_defaults(func=cmd_harvest_events)

    sub.add_parser("export", help="write parquet dumps for notebooks").set_defaults(
        func=cmd_export
    )

    refresh = sub.add_parser("refresh", help="the scheduled job")
    refresh.add_argument("--venue", action="append")
    refresh.add_argument("--limit", type=int)
    refresh.add_argument("-v", "--verbose", action="count", default=0)
    refresh.set_defaults(func=cmd_refresh)

    sub.add_parser("status", help="what is loaded, and recent pulls").set_defaults(
        func=cmd_status
    )
    sub.add_parser(
        "check-venues", help="probe venue credentials and endpoints"
    ).set_defaults(func=cmd_check_venues)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _configure_logging(getattr(args, "verbose", 0))
    cfg = load_config(args.root)
    try:
        return int(args.func(cfg, args))
    except KeyboardInterrupt:
        _echo("interrupted")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
