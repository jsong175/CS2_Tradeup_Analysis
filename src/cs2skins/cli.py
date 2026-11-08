"""Command line entry point: `cs2skins <command>`.

The pipeline, in the order a fresh clone should run it:

    cs2skins init-db            create the database and the schema
    cs2skins ingest-metadata    pull ByMykel CSGO-API, load items/collections
    cs2skins build-universe     contract universe + pricing universe
    cs2skins fetch-fx           today's EUR and CNY rates
    cs2skins snapshot-prices    one pass over every enabled venue
    cs2skins build-fair-value   apply the fair-value rule
    cs2skins export             parquet dumps for notebooks

    cs2skins refresh            the daily job: fx, snapshot, fair value, export
    cs2skins status             what is loaded and what the last pulls did

Each command is independently runnable and idempotent, so a failed step can be
retried without redoing the ones before it.
"""

from __future__ import annotations

import argparse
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
    from .prices import VENUE_SNAPSHOTS
    from .universe import pricing_names

    requested = args.venue or list(VENUE_SNAPSHOTS)
    unknown = [v for v in requested if v not in VENUE_SNAPSHOTS]
    if unknown:
        _echo(f"unknown venue(s): {unknown}; known: {sorted(VENUE_SNAPSHOTS)}")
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
            if venue != "skinport":
                kwargs["limit"] = args.limit
            result = VENUE_SNAPSHOTS[venue](cfg, con, names, **kwargs)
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


def cmd_build_fair_value(cfg: Config, args: argparse.Namespace) -> int:
    from .transform import build_fair_value

    with session(cfg.database) as con:
        report = build_fair_value(cfg, con, _parse_date(args.as_of))
        _echo(report.summary())
        for warning in report.warnings:
            _echo(f"  warning: {warning}")
    return EXIT_OK if report.rows_written else EXIT_FAILED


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
        seen, stored = harvest_candidates(cfg, con, count=args.count, only_interesting=not args.all)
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
    """The daily job. Metadata is not refreshed here; it changes rarely."""
    steps = [
        ("fetch-fx", cmd_fetch_fx, argparse.Namespace(on=None, since=None)),
        (
            "snapshot-prices",
            cmd_snapshot_prices,
            argparse.Namespace(venue=args.venue, limit=args.limit),
        ),
        ("build-fair-value", cmd_build_fair_value, argparse.Namespace(as_of=None)),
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

    from .prices import steam as steam_client

    has_cookies = steam_client.history_client(cfg) is not None
    _echo(
        "steam pricehistory: "
        + ("session cookies present" if has_cookies else "no session cookies in .env")
    )
    return EXIT_OK


# ---- parser ---------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cs2skins",
        description="CS2 skin economy data pipeline (Phase 0: data foundation)",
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
        help="cap the names fetched from per-item venues (Steam, CSFloat). "
        "Useful for a smoke test; a full Steam pass takes hours.",
    )
    snapshot.set_defaults(func=cmd_snapshot_prices)

    fair = sub.add_parser("build-fair-value", help="apply the fair-value rule")
    fair.add_argument("--as-of", help="as-of date (YYYY-MM-DD), default today")
    fair.set_defaults(func=cmd_build_fair_value)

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

    refresh = sub.add_parser("refresh", help="the daily job")
    refresh.add_argument("--venue", action="append")
    refresh.add_argument("--limit", type=int)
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
    cfg = load_config(args.root)
    try:
        return int(args.func(cfg, args))
    except KeyboardInterrupt:
        _echo("interrupted")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
