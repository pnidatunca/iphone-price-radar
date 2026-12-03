"""The retention step (plan 8.3, decision K6): detail rows past their retention are deleted, but only rows that the
weekly Parquet archive holds.

    python -m price_radar.archive.retention [--delete | --dry-run] [--run-id ID] [--summary FILE] [--annotate]
                                            [--notify always|changes|problems|never]

How long each table keeps its rows is set in config/settings.yaml (``retention``): raw.offer_snapshots and
core.fct_offer_daily keep ``detail_days``, raw.rejected_offers ``rejected_days``, ml.offer_scores ``score_days`` and
ops.pipeline_runs ``ops_days``. Rows go in whole ISO weeks: a table keeps the week of the day that lies ``days`` before
today (Turkey time) and everything after it, so it holds between ``days`` and ``days`` + 6 days. The marts and
ops.archive_runs are permanent.

Nothing is deleted unless every check passes:

- Every week of an archived table (raw.offer_snapshots, raw.rejected_offers, ops.pipeline_runs) that loses rows has a
  file in ops.archive_runs, the file is in the DagsHub storage with its recorded size, and the rows the database holds
  for the week are exactly the ones archived (the archive's SHA-256 over the rows). A week that an earlier run already
  cut is checked against the archive record that run verified.
- core.fct_offer_daily and ml.offer_scores are not archived: the first is rebuilt from raw, the second is recomputed by
  the model. Before detail rows go, every mart must have processed the days that go.

All deletions of a run are one transaction, and every week that loses rows is recorded in ops.retention_runs.

raw.offer_snapshots stores an offer's payload only on the day it changed, and later days take it from there
(stg_offer_snapshots). So an offer that is still listed after the cut, and whose first kept row has no payload of its
own, keeps the latest row with a payload before the cut: its anchor. Staging carries the payload from the anchor but
leaves rows before the cut out (it reads the cut from ops.retention_runs). A pipeline run stays as long as a kept row
refers to it.

Until ``retention.delete`` is true (or without ``--delete``), the step only reports what it would delete and the
result of the checks. Messages and the job summary hold tables, weeks and counts only (K12, K19).
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import psycopg

from price_radar.archive.parquet_export import (
    OFFER_SNAPSHOTS,
    PIPELINE_RUNS,
    REJECTED_OFFERS,
    TOKEN_NAME,
    ArchivedFile,
    ArchiveTable,
    DagsHubStore,
    IsoWeek,
    Store,
    describe,
    quiet_clients,
    rows_sha256,
    secret_parts,
)
from price_radar.archive.parquet_export import Database as ArchiveDatabase
from price_radar.config import RetentionSettings, database_url, load_settings, secret
from price_radar.ingest.crawl import TURKEY
from price_radar.notify import telegram

log = logging.getLogger(__name__)

RETENTION_DDL = """
create schema if not exists ops;
create table if not exists ops.retention_runs (
    table_name     text not null,
    platform       text not null,
    iso_week       text not null,
    kept_from      date not null,
    rows_deleted   integer not null,
    content_sha256 text,
    run_id         text,
    deleted_at     timestamptz not null default now()
);
"""
VERIFIED = (
    "select table_name, platform, iso_week, content_sha256 from ops.retention_runs where content_sha256 is not null"
)

# An offer's anchor: the latest row with a payload before the detail cut, kept when the offer is still listed after
# the cut and its first kept row has no payload of its own.
ANCHORS = """
anchors as materialized (
    select a.offer_key, a.snapshot_date
    from (
        select distinct on (offer_key) offer_key, snapshot_date
        from raw.offer_snapshots
        where snapshot_date < %(detail_days)s and payload is not null
        order by offer_key, snapshot_date desc
    ) a
    where (
        select k.payload is null
        from raw.offer_snapshots k
        where k.offer_key = a.offer_key and k.snapshot_date >= %(detail_days)s
        order by k.snapshot_date
        limit 1
    )
)
"""
ANCHOR = "exists (select 1 from anchors a where a.offer_key = {0}.offer_key and a.snapshot_date = {0}.snapshot_date)"

# The marts that summarise the detail, and their latest day: each must reach the cut before detail rows go.
SUMMARIES = {
    "marts.daily_segment_prices": "snapshot_date",
    "marts.daily_market": "snapshot_date",
    "marts.daily_condition_premiums": "snapshot_date",
    "marts.daily_seller_positions": "snapshot_date",
    "marts.offer_lifecycle": "last_seen",
}


class RetentionError(RuntimeError):
    """A failure whose message is safe to show: tables, weeks and counts only."""


@dataclass(frozen=True)
class Rule:
    table: str
    setting: str  # the field of RetentionSettings that gives its days
    partition: str | None  # the column that names the platform (None: the table has none)
    archive: ArchiveTable | None  # its layout in the archive; None: not archived
    detail: bool = False  # summarised by the marts

    def doomed(self) -> tuple[str, str]:
        """The rows (alias t) the run's cuts delete, as a WITH list and a condition. The query parameters name each
        setting's first kept day, e.g. %(detail_days)s, so a table's condition can take the other cuts into account."""
        condition = f"t.snapshot_date < %({self.setting})s"
        if self.table == OFFER_SNAPSHOTS.name:
            return f"with {ANCHORS}", f"{condition} and not {ANCHOR.format('t')}"
        if self.table == PIPELINE_RUNS.name:
            # a run stays while a row that survives the run's cuts refers to it
            kept_offer = f"s.run_id = t.run_id and (s.snapshot_date >= %(detail_days)s or {ANCHOR.format('s')})"
            kept_rejection = "j.run_id = t.run_id and j.snapshot_date >= %(rejected_days)s"
            return (
                f"with {ANCHORS}",
                f"{condition} and not exists (select 1 from raw.offer_snapshots s where {kept_offer})"
                f" and not exists (select 1 from raw.rejected_offers j where {kept_rejection})",
            )
        return "", condition

    def platform(self) -> str:
        return f"t.{self.partition}" if self.partition else "''"


# In deletion order: rows that refer to a pipeline run go before it.
RULES = (
    Rule(REJECTED_OFFERS.name, "rejected_days", "platform", REJECTED_OFFERS),
    Rule(OFFER_SNAPSHOTS.name, "detail_days", "platform", OFFER_SNAPSHOTS, detail=True),
    Rule("core.fct_offer_daily", "detail_days", "platform", None, detail=True),
    Rule("ml.offer_scores", "score_days", None, None),
    Rule(PIPELINE_RUNS.name, "ops_days", "source", PIPELINE_RUNS),
)


def kept_from(today: date, days: int) -> date:
    """The first day a table keeps: the Monday of the week of the day ``days`` before today."""
    return IsoWeek.of(today - timedelta(days=days)).monday


@dataclass(frozen=True)
class Cut:
    """What a run deletes from one table, by platform and week."""

    rule: Rule
    days: int
    kept_from: date
    weeks: dict[tuple[str, IsoWeek], int]

    @property
    def rows(self) -> int:
        return sum(self.weeks.values())


@dataclass(frozen=True)
class WeekCheck:
    table: str
    platform: str
    week: IsoWeek
    rows: int
    content_sha256: str | None  # the archived week the rows were checked against; None: the table is not archived
    problem: str | None = None


@dataclass(frozen=True)
class Report:
    today: date
    cuts: list[Cut]
    checks: list[WeekCheck]
    problems: list[str]
    deleted: bool

    @property
    def rows(self) -> int:
        return sum(cut.rows for cut in self.cuts)


class Database:
    def __init__(self, conn: psycopg.Connection) -> None:
        self.conn = conn

    def exists(self, table: str) -> bool:
        return self.conn.execute("select to_regclass(%s)", (table,)).fetchone()[0] is not None

    def cut(self, rule: Rule, days: int, starts: dict[str, date]) -> Cut:
        with_list, condition = rule.doomed()
        rows = self.conn.execute(
            f"{with_list} select {rule.platform()}, t.snapshot_date, count(*) from {rule.table} t"
            f" where {condition} group by 1, 2",
            starts,
        ).fetchall()
        return Cut(rule, days, starts[rule.setting], _by_week(rows))

    def delete(self, cut: Cut, starts: dict[str, date]) -> dict[tuple[str, IsoWeek], int]:
        with_list, condition = cut.rule.doomed()
        rows = self.conn.execute(
            f"{with_list} delete from {cut.rule.table} t where {condition} returning {cut.rule.platform()},"
            " t.snapshot_date",
            starts,
        ).fetchall()
        return _by_week([(platform, day, 1) for platform, day in rows])

    def verified(self) -> set[tuple[str, str, str, str]]:
        """The archived weeks an earlier run checked before it cut them."""
        if not self.exists("ops.retention_runs"):
            return set()
        return set(self.conn.execute(VERIFIED).fetchall())

    def latest_day(self, table: str, column: str) -> date | None:
        return self.conn.execute(f"select max({column}) from {table}").fetchone()[0]

    def record(self, checks: Iterable[WeekCheck], kept: dict[str, date], run_id: str | None) -> None:
        self.conn.execute(RETENTION_DDL)
        with self.conn.cursor() as cur:
            cur.executemany(
                "insert into ops.retention_runs (table_name, platform, iso_week, kept_from, rows_deleted,"
                " content_sha256, run_id) values (%s, %s, %s, %s, %s, %s, %s)",
                [(c.table, c.platform, str(c.week), kept[c.table], c.rows, c.content_sha256, run_id) for c in checks],
            )


def _by_week(rows: Iterable[tuple[str, date, int]]) -> dict[tuple[str, IsoWeek], int]:
    weeks: dict[tuple[str, IsoWeek], int] = {}
    for platform, day, count in rows:
        key = (platform, IsoWeek.of(day))
        weeks[key] = weeks.get(key, 0) + count
    return weeks


def check_week(
    cut: Cut,
    platform: str,
    week: IsoWeek,
    rows: int,
    *,
    archive_db: ArchiveDatabase,
    store: Store,
    latest: dict[tuple[str, str, IsoWeek], ArchivedFile],
    verified: set[tuple[str, str, str, str]],
) -> WeekCheck:
    """Whether the archive holds the rows a cut deletes from one platform's week."""
    table = cut.rule.table
    if cut.rule.archive is None:
        return WeekCheck(table, platform, week, rows, None)
    known = latest.get((table, platform, week))
    if known is None:
        return WeekCheck(table, platform, week, rows, None, "the week is not archived")
    check = WeekCheck(table, platform, week, rows, known.content_sha256)
    if store.size(known.path) != known.size_bytes:
        return replace(check, problem="the archived file is missing or not its recorded size")
    if (table, platform, str(week), known.content_sha256) in verified:
        return check  # cut before: the archive held the whole week then
    if rows_sha256(archive_db.rows(cut.rule.archive, platform, week)) != known.content_sha256:
        problem = f"the rows differ from the archived ones; archive the week again (--week {week})"
        return replace(check, problem=problem)
    return check


def summaries_problems(db: Database, cuts: list[Cut]) -> list[str]:
    """The marts that have not processed every detail day that goes."""
    cuts = [cut for cut in cuts if cut.rule.detail and cut.rows]
    if not cuts:
        return []
    start = max(cut.kept_from for cut in cuts)
    problems = []
    for table, column in SUMMARIES.items():
        latest = db.latest_day(table, column) if db.exists(table) else None
        if latest is None or latest < start:
            problems.append(f"{table} has not processed the days before {start:%d.%m.%Y}")
    return problems


def retain(
    conn: psycopg.Connection,
    store: Store,
    settings: RetentionSettings,
    *,
    today: date,
    delete: bool,
    run_id: str | None = None,
) -> Report:
    """Plan the cut of every table, check it, and delete it if ``delete`` is set and every check passed. Runs in one
    repeatable-read transaction, so the rows deleted are the rows checked."""
    db = Database(conn)
    archive_db = ArchiveDatabase(conn)
    with conn.transaction():
        conn.execute("set transaction isolation level repeatable read")
        days = {rule.setting: getattr(settings, rule.setting) for rule in RULES}
        starts = {setting: kept_from(today, n) for setting, n in days.items()}
        cuts = [db.cut(rule, days[rule.setting], starts) for rule in RULES if db.exists(rule.table)]
        latest = archive_db.latest()
        verified = db.verified()
        checks = [
            check_week(cut, platform, week, rows, archive_db=archive_db, store=store, latest=latest, verified=verified)
            for cut in cuts
            for (platform, week), rows in sorted(cut.weeks.items(), key=lambda item: (item[0][1], item[0][0]))
        ]
        problems = [f"{c.table} {c.platform} {c.week}: {c.problem}" for c in checks if c.problem]
        problems += summaries_problems(db, cuts)
        report = Report(today, cuts, checks, problems, deleted=False)
        if not delete or problems or not report.rows:
            return report
        for cut in cuts:
            if cut.rows and db.delete(cut, starts) != cut.weeks:
                raise RetentionError(f"{cut.rule.table}: the rows deleted differ from the rows checked; rolled back")
        db.record(checks, {cut.rule.table: cut.kept_from for cut in cuts}, run_id)
    return Report(today, cuts, checks, problems, deleted=True)


def _done(report: Report) -> str:
    return f"{report.rows:,} rows {'deleted' if report.deleted else 'would be deleted'}"


def markdown(report: Report) -> str:
    title = "### Retention" if report.deleted else "### Retention (report only, nothing deleted)"
    lines = [title, ""]
    lines += ["| Table | Keeps | Kept from | Rows that go | Weeks |", "|---|---:|---|---:|---:|"]
    for cut in report.cuts:
        lines.append(
            f"| {cut.rule.table} | {cut.days} days | {cut.kept_from:%d.%m.%Y} | {cut.rows:,} | {len(cut.weeks)} |"
        )
    if report.checks:
        lines += ["", "| Table | Platform | Week | Rows | Archive check |", "|---|---|---|---:|---|"]
        for c in report.checks:
            result = c.problem or ("matches the archive" if c.content_sha256 else "not archived (derived)")
            lines.append(f"| {c.table} | {c.platform or '–'} | {c.week} | {c.rows:,} | {result} |")
    lines.append("")
    if report.problems:
        lines.append(f"Nothing deleted: {len(report.problems)} check(s) failed.")
    else:
        lines.append(f"{_done(report)}; every check passed.")
    return "\n".join(lines) + "\n"


def _cut_line(cut: Cut) -> str:
    weeks = f"{len(cut.weeks)} week{'' if len(cut.weeks) == 1 else 's'}"
    return f"- {cut.rule.table}: {cut.rows:,} rows in {weeks} before {cut.kept_from:%d.%m.%Y}"


def message(report: Report) -> str:
    if report.problems:
        lines = ["[ALERT] iPhone Price Radar, retention", "Nothing deleted:"]
        lines += [f"- {problem}" for problem in report.problems[:10]]
        return "\n".join(lines)
    status = "retention" if report.deleted else "retention (report only)"
    lines = [f"[OK] iPhone Price Radar, {status}", f"{_done(report)}, checks passed"]
    lines += [_cut_line(cut) for cut in report.cuts if cut.rows]
    return "\n".join(lines)


def annotations(report: Report) -> list[str]:
    title = "Retention" if report.deleted else "Retention (report only)"
    if report.problems:
        return [f"::error title={title}::{problem}" for problem in report.problems[:10]]
    text = "; ".join(_cut_line(cut)[2:] for cut in report.cuts if cut.rows) or "nothing to delete"
    return [f"::notice title={title}::{_done(report)}, checks passed: {text}"]


def should_notify(mode: str, report: Report) -> bool:
    return (
        mode == "always"
        or (mode in {"changes", "problems"} and bool(report.problems))
        or (mode == "changes" and report.deleted)
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m price_radar.archive.retention")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--delete", action="store_true", help="delete even if settings retention.delete is false")
    mode.add_argument("--dry-run", action="store_true", help="only report, even if retention.delete is true")
    parser.add_argument("--run-id", help="recorded with each deleted week in ops.retention_runs")
    parser.add_argument("--summary", type=Path, help="append a Markdown summary to this file (the job summary)")
    parser.add_argument("--annotate", action="store_true", help="print GitHub Actions annotations")
    parser.add_argument(
        "--notify",
        choices=["always", "changes", "problems", "never"],
        default="problems",
        help="send a Telegram message always, when rows were deleted or a check failed, only on failure, or never",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")
    quiet_clients()
    settings = load_settings()
    url, token = database_url(), secret(TOKEN_NAME)
    if settings.archive is None or not url or not token:
        print(f"retention needs settings.archive, NEON_DATABASE_URL and {TOKEN_NAME} (environment or .env)")
        return 2
    delete = (settings.retention.delete or args.delete) and not args.dry_run
    try:
        store = DagsHubStore(settings.archive, token)
        with psycopg.connect(url, connect_timeout=30, autocommit=True) as conn:
            report = retain(
                conn,
                store,
                settings.retention,
                today=datetime.now(UTC).astimezone(TURKEY).date(),
                delete=delete,
                run_id=args.run_id,
            )
    except Exception as error:  # every failure is reported the same way, without secrets
        text = describe(error, secret_parts(token, url))
        print(f"retention failed: {text}")
        if args.annotate:
            print(f"::error title=Retention::{text}")
        if args.notify != "never":
            telegram.send(f"[ALERT] iPhone Price Radar, retention\n{text}")
        return 1
    summary = markdown(report)
    print(summary)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as f:
            f.write(summary)
    if args.annotate:
        print("\n".join(annotations(report)))
    if should_notify(args.notify, report):
        sent = telegram.send(message(report))
        log.info("Telegram message %s", "sent" if sent else "not sent")
    return 1 if report.problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
