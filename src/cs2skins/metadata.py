"""Item metadata ingest: ByMykel CSGO-API into the metadata layer.

Three files define every possible contract:

  skins_not_grouped.json  one record per skin x wear x variant, with the float
                          range, rarity and market_hash_name. It carries NO
                          collection field, so membership comes from the other
                          two files.
  collections.json        each collection's `contains` list, which mixes weapon
                          skins with agents, stickers, patches and music kits.
  crates.json             each case's `contains_rare` list, which is the knife
                          and glove pool for the 5-Covert route.

Facts about this data that the parser depends on, verified 2026-11-08:

  * The GitHub Pages host returns 404 for these paths. The raw repo path works.
  * (skin_id, variant, wear) is unique across all 21,407 skin records, but only
    once StatTrak is detected anywhere in the name rather than as a prefix:
    StatTrak knives read "* StatTrak(tm) Bayonet | Fade (Factory New)", with
    the star first. Treating it as a prefix collapses 2,010 StatTrak knife rows
    onto their normal twins.
  * Doppler and Gamma Doppler phases have distinct skin_ids but share one
    market_hash_name (122 names affected). market_hash_name is therefore a
    pricing key, not an identity, and those names are flagged phase_ambiguous.
  * Roughly 1,256 of 2,711 collection `contains` entries are not weapon skins.
    They are dropped and counted, never silently ignored.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import duckdb

from .config import Config
from .db import scalar
from .http import HttpClient, HttpError, archive_payload, build_client, read_payload, utcnow
from .rarity import (
    NON_SKIN_RARITIES,
    RARE_POOL_RARITIES,
    WEAR_SHORT,
    rarity_rank,
    reachable_wears,
)

STATTRAK_MARK = "StatTrak™"
SOUVENIR_PREFIX = "Souvenir "
STAR = "★"
WEAR_SUFFIX_RE = re.compile(r"\s*\(([^()]+)\)$")


@dataclass
class IngestReport:
    """What an ingest actually did, including everything it chose to drop."""

    source: str
    rows_in: int = 0
    rows_loaded: int = 0
    dropped: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def drop(self, reason: str, n: int = 1) -> None:
        self.dropped[reason] = self.dropped.get(reason, 0) + n

    def summary(self) -> str:
        parts = [f"{self.source}: {self.rows_loaded}/{self.rows_in} loaded"]
        if self.dropped:
            detail = ", ".join(f"{k}={v}" for k, v in sorted(self.dropped.items()))
            parts.append(f"dropped ({detail})")
        return "; ".join(parts)


# ---- name parsing ---------------------------------------------------------

def parse_variant(market_hash_name: str) -> str:
    """normal, stattrak or souvenir, from the market_hash_name.

    StatTrak is matched anywhere in the name, not as a prefix: knives and gloves
    put the star before it.
    """
    if STATTRAK_MARK in market_hash_name:
        return "stattrak"
    if market_hash_name.startswith(SOUVENIR_PREFIX):
        return "souvenir"
    return "normal"


def base_skin_name(market_hash_name: str) -> str:
    """Strip the variant prefix and the wear suffix, keeping the star.

    "StatTrak(tm) AK-47 | Redline (Field-Tested)" -> "AK-47 | Redline"
    "* StatTrak(tm) Bayonet | Fade (Factory New)" -> "* Bayonet | Fade"
    """
    name = WEAR_SUFFIX_RE.sub("", market_hash_name)
    name = name.replace(f"{STATTRAK_MARK} ", "")
    if name.startswith(SOUVENIR_PREFIX):
        name = name[len(SOUVENIR_PREFIX) :]
    return name.strip()


def make_item_id(skin_id: str, variant: str, wear: str | None) -> str:
    """Deterministic item key at the tradeable grain."""
    return f"{skin_id}|{variant}|{WEAR_SHORT.get(wear or '', 'NA')}"


# ---- fetching -------------------------------------------------------------

def fetch_metadata_file(
    cfg: Config, con: duckdb.DuckDBPyConnection, which: str, client: HttpClient
) -> tuple[Any, int]:
    """Download one metadata file, archive it, and record the ingest.

    Bases are tried in order so a host that starts 404-ing can be worked around
    by reordering config, not by editing code.
    """
    from .ingest import record_ingest  # local import avoids a cycle

    meta = cfg.settings["metadata"]
    filename = meta["files"][which]
    source = f"bymykel_{which}"
    errors: list[str] = []

    for base in meta["bases"]:
        url = f"{base.rstrip('/')}/{filename}"
        try:
            resp = client.get_json(url)
        except (HttpError, RuntimeError) as exc:
            errors.append(f"{url}: {exc}")
            continue
        path = archive_payload(cfg.raw_dir, source, resp.requested_at, resp.content)
        ingest_id = record_ingest(
            con,
            source=source,
            url=url,
            requested_at=resp.requested_at,
            http_status=resp.status,
            payload_path=path,
            payload_bytes=len(resp.content),
            row_count=len(resp.json_data) if isinstance(resp.json_data, list) else None,
            ok=True,
        )
        return resp.json_data, ingest_id

    record_ingest(
        con,
        source=source,
        url=f"{meta['bases'][0]}/{filename}",
        requested_at=utcnow(),
        http_status=None,
        payload_path=None,
        payload_bytes=None,
        row_count=None,
        ok=False,
        error="; ".join(errors)[:2000],
    )
    raise HttpError(f"every base failed for {filename}: {'; '.join(errors)}")


def load_metadata_payloads(
    cfg: Config, con: duckdb.DuckDBPyConnection, *, offline: bool = False
) -> dict[str, tuple[Any, int | None]]:
    """Get the three payloads, from the network or from the newest archive."""
    out: dict[str, tuple[Any, int | None]] = {}
    client = None if offline else build_client(cfg, "bymykel")
    for which in ("skins", "collections", "crates"):
        if offline:
            source = f"bymykel_{which}"
            archives = sorted((cfg.raw_dir / source).rglob("*.json.gz"))
            if not archives:
                raise FileNotFoundError(
                    f"offline mode: no archived payload for {source} under {cfg.raw_dir}"
                )
            out[which] = (read_payload(archives[-1]), None)
        else:
            out[which] = fetch_metadata_file(cfg, con, which, client)
    return out


# ---- parsing --------------------------------------------------------------

def parse_skins(
    records: list[dict[str, Any]], report: IngestReport
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split the flat skin records into base skins and tradeable items."""
    report.rows_in = len(records)

    skins: dict[str, dict[str, Any]] = {}
    items: dict[str, dict[str, Any]] = {}
    name_counts: dict[str, int] = {}

    for rec in records:
        skin_id = rec["skin_id"]
        mhn = rec["market_hash_name"]
        variant = parse_variant(mhn)
        wear = (rec.get("wear") or {}).get("name")
        category = (rec.get("category") or {}).get("name")
        rarity = (rec.get("rarity") or {}).get("name")
        min_float = rec.get("min_float")
        max_float = rec.get("max_float")

        skin = skins.get(skin_id)
        if skin is None:
            skin = skins[skin_id] = {
                "skin_id": skin_id,
                "name": base_skin_name(mhn),
                "weapon": (rec.get("weapon") or {}).get("name"),
                "weapon_id": str((rec.get("weapon") or {}).get("weapon_id") or ""),
                "category": category,
                "pattern": (rec.get("pattern") or {}).get("name"),
                "paint_index": rec.get("paint_index"),
                "rarity": rarity,
                "rarity_rank": rarity_rank(rarity or ""),
                "min_float": min_float,
                "max_float": max_float,
                "stattrak_capable": False,
                "souvenir_capable": False,
                "phase": rec.get("phase"),
                "is_knife": category == "Knives",
                "is_glove": category == "Gloves",
                "is_vanilla": rec.get("pattern") is None,
            }
        else:
            # Float range is a property of the skin, so disagreement across the
            # skin's wear rows is a data problem worth surfacing.
            for key, value in (("min_float", min_float), ("max_float", max_float)):
                if value is not None and skin[key] is not None and skin[key] != value:
                    report.warnings.append(
                        f"{skin_id}: conflicting {key} ({skin[key]} vs {value})"
                    )
                elif skin[key] is None:
                    skin[key] = value

        if variant == "stattrak":
            skin["stattrak_capable"] = True
        if variant == "souvenir":
            skin["souvenir_capable"] = True

        item_id = make_item_id(skin_id, variant, wear)
        if item_id in items:
            report.drop("duplicate item grain")
            continue
        items[item_id] = {
            "item_id": item_id,
            "skin_id": skin_id,
            "variant": variant,
            "wear": wear,
            "wear_short": WEAR_SHORT.get(wear or ""),
            "market_hash_name": mhn,
            "min_float": min_float,
            "max_float": max_float,
            "phase": rec.get("phase"),
            "phase_ambiguous": False,
            "rarity": rarity,
            "rarity_rank": rarity_rank(rarity or ""),
        }
        name_counts[mhn] = name_counts.get(mhn, 0) + 1

    # One market_hash_name covering several items means the venue price cannot
    # be attributed to a single variant. Almost always a Doppler phase.
    for item in items.values():
        if name_counts[item["market_hash_name"]] > 1:
            item["phase_ambiguous"] = True

    ambiguous = sum(1 for n in name_counts.values() if n > 1)
    if ambiguous:
        report.warnings.append(
            f"{ambiguous} market_hash_names map to more than one item "
            "(Doppler phases); flagged phase_ambiguous"
        )

    report.rows_loaded = len(items)
    return list(skins.values()), list(items.values())


def parse_collections(
    records: list[dict[str, Any]], known_skins: set[str], report: IngestReport
) -> tuple[list[dict], list[dict], list[dict]]:
    """Collections, their crate links, and weapon-skin membership."""
    collections: list[dict] = []
    links: list[dict] = []
    membership: dict[tuple[str, str], dict] = {}

    for rec in records:
        collection_id = rec["id"]
        collections.append(
            {
                "collection_id": collection_id,
                "name": rec["name"],
                "release_date": rec.get("release_date"),
            }
        )
        for crate in rec.get("crates") or []:
            links.append({"collection_id": collection_id, "crate_id": crate["id"]})

        for item in rec.get("contains") or []:
            report.rows_in += 1
            skin_id = item["id"]
            rarity = (item.get("rarity") or {}).get("name") or ""
            if skin_id not in known_skins:
                # Agents, stickers, patches, graffiti, music kits.
                report.drop("not a weapon skin (absent from skins file)")
                continue
            rank = rarity_rank(rarity)
            if rank is None:
                report.drop(
                    f"off-ladder rarity ({rarity})"
                    if rarity in NON_SKIN_RARITIES
                    else f"unknown rarity ({rarity})"
                )
                continue
            key = (collection_id, skin_id)
            if key in membership:
                report.drop("duplicate collection membership")
                continue
            membership[key] = {
                "collection_id": collection_id,
                "skin_id": skin_id,
                "rarity": rarity,
                "rarity_rank": rank,
            }

    report.rows_loaded = len(membership)
    return collections, links, list(membership.values())


def parse_crates(
    records: list[dict[str, Any]], known_skins: set[str], report: IngestReport
) -> tuple[list[dict], list[dict]]:
    """Crates and their rare (knife/glove) pools."""
    crates: list[dict] = []
    pools: dict[tuple[str, str], dict] = {}

    for rec in records:
        crate_id = rec["id"]
        rare = [
            item
            for item in (rec.get("contains_rare") or [])
            if item["id"] in known_skins
            and (item.get("rarity") or {}).get("name") in RARE_POOL_RARITIES
        ]
        crates.append(
            {
                "crate_id": crate_id,
                "name": rec["name"],
                "crate_type": rec.get("type"),
                "first_sale_date": rec.get("first_sale_date"),
                "market_hash_name": rec.get("market_hash_name"),
                "has_rare_pool": bool(rare),
            }
        )
        report.rows_in += len(rec.get("contains_rare") or [])
        for item in rare:
            key = (crate_id, item["id"])
            if key in pools:
                report.drop("duplicate rare-pool entry")
                continue
            pools[key] = {
                "crate_id": crate_id,
                "skin_id": item["id"],
                "rarity": (item.get("rarity") or {}).get("name"),
            }

    report.rows_loaded = len(pools)
    return crates, list(pools.values())


# ---- loading --------------------------------------------------------------

def _replace_table(
    con: duckdb.DuckDBPyConnection,
    table: str,
    rows: list[dict[str, Any]],
    ingest_id: int | None,
) -> int:
    """Full-refresh a metadata table from a list of dicts.

    Metadata is a snapshot of Valve's current item definitions, so a full
    replace is the honest operation: a skin whose float range changed must not
    keep its old row. The raw payloads keep every past snapshot.
    """
    import pandas as pd

    con.execute(f'DELETE FROM "{table}"')
    if not rows:
        return 0
    frame = pd.DataFrame(rows)
    columns = [
        row[0]
        for row in con.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'main' AND table_name = ? ORDER BY ordinal_position",
            [table],
        ).fetchall()
    ]
    if "ingest_id" in columns:
        frame["ingest_id"] = ingest_id
    for column in columns:
        if column not in frame.columns:
            frame[column] = None
    frame = frame[columns]
    con.register("_staging", frame)
    con.execute(f'INSERT INTO "{table}" SELECT * FROM _staging')
    con.unregister("_staging")
    return len(frame)


def ingest_metadata(
    cfg: Config, con: duckdb.DuckDBPyConnection, *, offline: bool = False
) -> list[IngestReport]:
    """Full metadata refresh: fetch, parse, load. Returns one report per file."""
    payloads = load_metadata_payloads(cfg, con, offline=offline)

    skins_payload, skins_ingest = payloads["skins"]
    skin_report = IngestReport("skins")
    skins, items = parse_skins(skins_payload, skin_report)
    known_skins = {s["skin_id"] for s in skins}

    collections_payload, collections_ingest = payloads["collections"]
    collection_report = IngestReport("collections")
    collections, links, membership = parse_collections(
        collections_payload, known_skins, collection_report
    )

    crates_payload, crates_ingest = payloads["crates"]
    crate_report = IngestReport("crates")
    crates, pools = parse_crates(crates_payload, known_skins, crate_report)

    _replace_table(con, "skins", skins, skins_ingest)
    _replace_table(con, "items", items, skins_ingest)
    _replace_table(con, "collections", collections, collections_ingest)
    _replace_table(con, "collection_crates", links, None)
    _replace_table(con, "collection_skins", membership, None)
    _replace_table(con, "crates", crates, crates_ingest)
    _replace_table(con, "crate_rare_pool", pools, None)

    # A collection whose weapon skins all failed to resolve would silently
    # vanish from the contract universe, so say so.
    orphans = scalar(
        con,
        "SELECT COUNT(*) FROM collections c WHERE NOT EXISTS ("
        "  SELECT 1 FROM collection_skins cs WHERE cs.collection_id = c.collection_id)"
)
    if orphans:
        collection_report.warnings.append(
            f"{orphans} collections have no weapon skins on the rarity ladder "
            "(sticker, patch, agent or music-kit collections)"
        )

    return [skin_report, collection_report, crate_report]


def wear_rows_for(min_float: float | None, max_float: float | None) -> list[str]:
    """Wear tiers a float range can reach. Used to audit the items table."""
    if min_float is None or max_float is None:
        return []
    return reachable_wears(float(min_float), float(max_float))
