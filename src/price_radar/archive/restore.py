"""Restore the weekly Parquet archive into a scratch PostgreSQL, and compare the marts rebuilt there with production's
(plan 8.3, docs/reprocessing.md).

    python -m price_radar.archive.restore load --target URL [--from 2026-W42] [--to 2026-W48] [--no-recent]
                                               [--summary FILE] [--annotate]
    python -m price_radar.archive.restore compare --target URL [--summary FILE] [--annotate]

``load``: every archived file of the chosen weeks (all of them by default), as production's ops.archive_runs records
it, is downloaded from the private DagsHub storage, checked against its record (SHA-256 of the file, row count) and
copied into raw.offer_snapshots, raw.rejected_offers and ops.pipeline_runs of the target, which must hold no offer
yet. Unless ``--no-recent``, the rows that production's raw tables hold after the last archived week follow, so the
target holds the whole history, and ref.fx_rates is copied as a whole. dbt then builds every model on the target:

    NEON_DATABASE_URL=<target> uv run python -m price_radar.transform.runner build

``compare``: every mart of the target against production's, row by row on its key, leaving out the computed_at and
updated_at stamps. Only settled days are compared: those both databases hold, before the last ``lookback_days``
(dbt/dbt_project.yml), which the nightly run still computes again (a later run may add offers, and a day's dollar
prices are final only once its TCMB rate is). It prints counts and column names only, never a value: the marts hold
seller keys. It exits 1 when a mart differs.

Both commands only read production, and refuse a target that is the production database. Messages name tables,
weeks and counts only; neither URL is printed.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import math
import sys
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pyarrow as pa
import pyarrow.parquet as pq
import yaml
from psycopg.conninfo import conninfo_to_dict

from price_radar.archive.parquet_export import (
    JSON_COLUMNS,
    OFFER_SNAPSHOTS,
    PIPELINE_RUNS,
    REJECTED_OFFERS,
    TOKEN_NAME,
    ArchivedFile,
    ArchiveError,
    ArchiveTable,
    DagsHubStore,
    IsoWeek,
    Store,
    describe,
    quiet_clients,
    secret_parts,
)
from price_radar.archive.parquet_export import Database as ArchiveDatabase
from price_radar.config import REPO_ROOT, database_url, load_settings, secret
from price_radar.storage import fx_rates, snapshots

log = logging.getLogger(__name__)

LOAD_ORDER = (PIPELINE_RUNS, OFFER_SNAPSHOTS, REJECTED_OFFERS)  # a run before the rows that refer to it
# Each mart and its key (dbt/models/marts/_marts.yml); the stamps say when a row was computed, not what it holds.
MARTS = {
    "marts.daily_segment_prices": ("snapshot_date", "platform", "segment_id"),
    "marts.daily_market": ("snapshot_date", "platform"),
    "marts.daily_condition_premiums": ("snapshot_date", "platform", "condition_raw", "seller_group"),
    "marts.daily_seller_positions": ("snapshot_date", "platform", "seller_key"),
    "marts.offer_lifecycle": ("offer_key",),
    "marts.price_index": ("snapshot_date", "platform"),
    "marts.price_index_basket": ("platform", "basket_start", "segment_id"),
}
STAMPS = {"computed_at", "updated_at"}
DBT_PROJECT = REPO_ROOT / "dbt" / "dbt_project.yml"


def lookback_days() -> int:
    """The days each nightly run computes again (dbt var lookback_days)."""
    with DBT_PROJECT.open(encoding="utf-8") as f:
        return int(yaml.safe_load(f)["vars"]["lookback_days"])


@dataclass
class Loaded:
    weeks: set[IsoWeek] = field(default_factory=set)
    archived: Counter[str] = field(default_factory=Counter)  # rows per table from the archive
    recent: Counter[str] = field(default_factory=Counter)  # rows per table from production's raw tables
    recent_after: date | None = None
    fx_rows: int = 0


def same_database(first: str, second: str) -> bool:
    def where(url: str) -> tuple[Any, ...]:
        parts = conninfo_to_dict(url)
        return parts.get("host"), str(parts.get("port") or 5432), parts.get("dbname")

    return where(first) == where(second)


def chosen(
    latest: dict[tuple[str, str, IsoWeek], ArchivedFile], first: IsoWeek | None, last: IsoWeek | None
) -> list[ArchivedFile]:
    """The latest file of every table, platform and week in the range, in load order."""
    files = [f for f in latest.values() if (first is None or f.week >= first) and (last is None or f.week <= last)]
    order = {table.name: n for n, table in enumerate(LOAD_ORDER)}
    return sorted(files, key=lambda f: (f.week, order[f.table], f.platform))


def archived_rows(store: Store, file: ArchivedFile) -> list[dict[str, Any]]:
    """The rows of one archived file, after checking it against its record."""
    body = store.get(file.path)
    if hashlib.sha256(body).hexdigest() != file.file_sha256:
        raise ArchiveError(f"{file.path}: the stored file is not the one recorded ({len(body)} bytes)")
    rows = pq.read_table(pa.BufferReader(body)).to_pylist()
    if len(rows) != file.rows:
        raise ArchiveError(f"{file.path}: {len(rows)} rows read, {file.rows} recorded")
    return rows


def copy_rows(conn: psycopg.Connection, table: str, columns: Sequence[str], rows: Iterable[Sequence[Any]]) -> int:
    count = 0
    with conn.cursor() as cur, cur.copy(f"copy {table} ({', '.join(columns)}) from stdin") as copy:
        for row in rows:
            copy.write_row(row)
            count += 1
    return count


def _columns(table: ArchiveTable) -> list[str]:
    return [f.name for f in table.schema]


def _select(table: ArchiveTable, where: str) -> str:
    columns = ", ".join(f"{name}::text" if name in JSON_COLUMNS else name for name in _columns(table))
    return f"select {columns} from {table.name} where {where} order by {table.order_by}"


def load(
    production: psycopg.Connection,
    target: psycopg.Connection,
    store: Store,
    *,
    first: IsoWeek | None = None,
    last: IsoWeek | None = None,
    recent: bool = True,
) -> Loaded:
    """Copy the archive (and, with ``recent``, production's newer raw rows and its rates) into the target."""
    with target.transaction():
        target.execute(snapshots.DDL)
        target.execute(fx_rates.DDL)
        if target.execute("select exists (select 1 from raw.offer_snapshots)").fetchone()[0]:
            raise ArchiveError("the target already holds offers; restore into an empty database")
        loaded = Loaded()
        files = chosen(ArchiveDatabase(production).latest(), first, last)
        if not files:
            raise ArchiveError("no archived week in the range")
        for file in files:
            columns = _columns(next(t for t in LOAD_ORDER if t.name == file.table))
            rows = archived_rows(store, file)
            loaded.archived[file.table] += copy_rows(
                target, file.table, columns, ([r[c] for c in columns] for r in rows)
            )
            loaded.weeks.add(file.week)
        if recent:
            loaded.recent_after = max(loaded.weeks).sunday
            for table in LOAD_ORDER:
                rows = production.execute(_select(table, "snapshot_date > %s"), (loaded.recent_after,)).fetchall()
                loaded.recent[table.name] += copy_rows(target, table.name, _columns(table), rows)
            cursor = production.execute("select * from ref.fx_rates order by currency, announced_on")
            columns = [c.name for c in cursor.description]
            loaded.fx_rows = copy_rows(target, "ref.fx_rates", columns, cursor.fetchall())
    return loaded


def load_markdown(loaded: Loaded) -> str:
    weeks = sorted(loaded.weeks)
    lines = [
        "### Restore: load",
        "",
        f"{len(weeks)} archived weeks ({weeks[0]} to {weeks[-1]}) checked and loaded.",
        "",
        "| Table | From the archive | Newer rows from production |",
        "|---|---:|---:|",
    ]
    for table in LOAD_ORDER:
        lines.append(f"| {table.name} | {loaded.archived[table.name]:,} | {loaded.recent[table.name]:,} |")
    if loaded.recent_after:
        lines += ["", f"Newer rows: after {loaded.recent_after:%d.%m.%Y}. ref.fx_rates: {loaded.fx_rows:,} rows."]
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class Difference:
    table: str
    production_rows: int
    target_rows: int
    only_production: int
    only_target: int
    differing: int
    columns: Counter[str]  # how often each column differs

    @property
    def same(self) -> bool:
        return not (self.only_production or self.only_target or self.differing)


def _rows(conn: psycopg.Connection, table: str, key: Sequence[str]) -> tuple[list[str], dict[tuple, tuple]]:
    cursor = conn.execute(f"select * from {table}")
    names = [c.name for c in cursor.description]
    keep = [n for n, name in enumerate(names) if name not in STAMPS]
    positions = [names.index(column) for column in key]
    rows = {tuple(row[p] for p in positions): tuple(row[n] for n in keep) for row in cursor.fetchall()}
    return [names[n] for n in keep], rows


def _equal(first: Any, second: Any) -> bool:
    if isinstance(first, float) and isinstance(second, float):
        return math.isclose(first, second, rel_tol=1e-9, abs_tol=1e-12)
    return first == second


def compare_table(
    production: psycopg.Connection, target: psycopg.Connection, table: str, *, settle_days: int = 3
) -> Difference:
    key = MARTS[table]
    names, ours = _rows(production, table, key)
    target_names, theirs = _rows(target, table, key)
    if names != target_names:
        raise ArchiveError(f"{table}: the columns differ between production and the target")
    if "snapshot_date" in key:  # settled days: both hold them and no nightly run computes them again
        day = key.index("snapshot_date")
        common = {k[day] for k in ours} & {k[day] for k in theirs}
        settled = {d for d in common if d < max(common) - timedelta(days=settle_days)} if common else set()
        ours = {k: v for k, v in ours.items() if k[day] in settled}
        theirs = {k: v for k, v in theirs.items() if k[day] in settled}
    columns: Counter[str] = Counter()
    differing = 0
    for k in ours.keys() & theirs.keys():
        changed = [name for name, a, b in zip(names, ours[k], theirs[k], strict=True) if not _equal(a, b)]
        if changed:
            differing += 1
            columns.update(changed)
    return Difference(
        table,
        len(ours),
        len(theirs),
        len(ours.keys() - theirs.keys()),
        len(theirs.keys() - ours.keys()),
        differing,
        columns,
    )


def compare_markdown(differences: list[Difference]) -> str:
    lines = [
        "### Restore: marts rebuilt from the archive against production",
        "",
        "| Mart | Production rows | Rebuilt rows | Only in production | Only rebuilt | Differing | Differing columns |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for d in differences:
        columns = ", ".join(f"{name} ({n})" for name, n in d.columns.most_common(5)) or "–"
        lines.append(
            f"| {d.table} | {d.production_rows:,} | {d.target_rows:,} | {d.only_production:,} | {d.only_target:,}"
            f" | {d.differing:,} | {columns} |"
        )
    same = all(d.same for d in differences)
    lines += ["", "Every mart is the same." if same else "Some marts differ (counts and columns only, no values)."]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m price_radar.archive.restore")
    commands = parser.add_subparsers(dest="command", required=True)
    load_cmd = commands.add_parser("load", help="load the archive into an empty target database")
    load_cmd.add_argument("--from", dest="first", type=IsoWeek.parse, help="first ISO week, e.g. 2026-W42")
    load_cmd.add_argument("--to", dest="last", type=IsoWeek.parse, help="last ISO week")
    load_cmd.add_argument("--no-recent", action="store_true", help="the archive only: no newer raw rows, no rates")
    compare_cmd = commands.add_parser("compare", help="compare the target's marts with production's")
    for command in (load_cmd, compare_cmd):
        command.add_argument("--target", required=True, help="connection string of the scratch database")
        command.add_argument("--summary", type=Path, help="append a Markdown summary to this file (the job summary)")
        command.add_argument("--annotate", action="store_true", help="print GitHub Actions annotations")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")
    quiet_clients()
    settings = load_settings().archive
    url, token = database_url(), secret(TOKEN_NAME)
    if not url or (args.command == "load" and (settings is None or not token)):
        print(f"restore needs NEON_DATABASE_URL, and for load settings.archive and {TOKEN_NAME} (environment or .env)")
        return 2
    title = f"Restore {args.command}"
    try:
        if same_database(url, args.target):
            raise ArchiveError("the target is the production database")
        with (
            psycopg.connect(url, connect_timeout=30, autocommit=True) as production,
            psycopg.connect(args.target, connect_timeout=30, autocommit=True) as target,
        ):
            if args.command == "load":
                store = DagsHubStore(settings, token)
                loaded = load(production, target, store, first=args.first, last=args.last, recent=not args.no_recent)
                summary, failed = load_markdown(loaded), False
                notice = f"{len(loaded.weeks)} weeks, {sum(loaded.archived.values()):,} archived rows loaded"
            else:
                settle = lookback_days()
                differences = [compare_table(production, target, t, settle_days=settle) for t in MARTS]
                summary, failed = compare_markdown(differences), not all(d.same for d in differences)
                notice = "; ".join(
                    f"{d.table}: {'same' if d.same else 'differs'} ({d.production_rows:,} rows)" for d in differences
                )
    except Exception as error:  # reported the same way, without secrets
        text = describe(error, [*secret_parts(token, url), *secret_parts(None, args.target)])
        print(f"{title} failed: {text}")
        if args.annotate:
            print(f"::error title={title}::{text}")
        return 1
    print(summary)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as f:
            f.write(summary)
    if args.annotate:
        print(f"::{'warning' if failed else 'notice'} title={title}::{notice}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
