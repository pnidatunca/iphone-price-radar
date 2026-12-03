"""The retention step: the cut of each table, the archive checks before it, and the payload anchors it keeps.

The database tests create databases of their own on the server RADAR_TEST_DATABASE_URL names, so they run only when it
is set and points to a local server (the CI job's service container or a scratch server). They archive 100 days of
synthetic rows with the real archive code into an in-memory store, then cut them and restore them.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from price_radar.archive import parquet_export, restore, retention
from price_radar.archive.parquet_export import OFFER_SNAPSHOTS, ArchiveError, IsoWeek
from price_radar.archive.retention import Cut, Report, WeekCheck, kept_from, retain
from price_radar.config import RetentionSettings, Settings, load_settings
from price_radar.storage import fx_rates, snapshots

TEST_URL = os.environ.get("RADAR_TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not TEST_URL, reason="RADAR_TEST_DATABASE_URL is not set")

FIRST_DAY = date(2026, 10, 12)  # Monday of 2026-W42
TODAY = date(2027, 1, 20)  # Wednesday: 90 days back is Thursday 22.10, so the detail keeps 19.10 on
DAYS = [FIRST_DAY + timedelta(days=n) for n in range((TODAY - FIRST_DAY).days)]  # 12.10.2026 to 19.01.2027
W42 = IsoWeek(2026, 42)
SETTINGS = RetentionSettings()
# X: listed every day, its payload stored on its first day only. Y: a new payload on the first kept day. Z: delisted
# on 16.10. V: listed 12.10 to 14.10, back on 20.10 unchanged (no payload stored).
X, Y, Z, V = (f"getmobil:{n}:{n}" for n in (1, 2, 3, 4))
LISTED = {
    X: DAYS,
    Y: DAYS,
    Z: [day for day in DAYS if day <= date(2026, 10, 16)],
    V: [day for day in DAYS if day <= date(2026, 10, 14) or day >= date(2026, 10, 20)],
}
PAYLOAD_DAYS = {X: {FIRST_DAY}, Y: {FIRST_DAY, date(2026, 10, 19)}, Z: {FIRST_DAY}, V: {FIRST_DAY}}


def test_a_table_keeps_whole_weeks():
    assert kept_from(TODAY, 90) == date(2026, 10, 19)
    assert kept_from(TODAY, 30) == date(2026, 12, 21)
    for n in range(14):
        today = TODAY + timedelta(days=n)
        assert 90 <= (today - kept_from(today, 90)).days <= 96
        assert kept_from(today, 90).weekday() == 0


def test_the_archive_recheck_window_stays_out_of_the_cut():
    values = load_settings().model_dump()
    values["retention"]["rejected_days"] = 20  # three weeks; the archive reads the last two again
    with pytest.raises(ValidationError, match="recheck_weeks"):
        Settings.model_validate(values)
    assert load_settings().retention.delete is False  # until the owner switches it on


def test_messages_name_tables_weeks_and_counts():
    rule = retention.RULES[1]
    cut = Cut(rule, 90, date(2026, 10, 19), {("getmobil", W42): 20})
    check = WeekCheck(rule.table, "getmobil", W42, 20, "f" * 64)
    report = Report(TODAY, [cut], [check], [], deleted=False)
    assert "report only" in retention.markdown(report) and "| raw.offer_snapshots | getmobil | 2026-W42 | 20 |" in (
        retention.markdown(report)
    )
    assert retention.message(report).splitlines()[1:] == [
        "20 rows would be deleted, checks passed",
        "- raw.offer_snapshots: 20 rows in 1 week before 19.10.2026",
    ]
    failed = Report(TODAY, [cut], [check], ["raw.offer_snapshots getmobil 2026-W42: the week is not archived"], False)
    assert retention.message(failed).startswith("[ALERT]")
    assert retention.annotations(failed) == [
        "::error title=Retention (report only)::raw.offer_snapshots getmobil 2026-W42: the week is not archived"
    ]
    assert retention.should_notify("changes", failed) and retention.should_notify("problems", failed)
    assert not retention.should_notify("changes", report) and not retention.should_notify("problems", report)
    assert retention.should_notify("changes", Report(TODAY, [cut], [check], [], deleted=True))


class MemoryStore:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    def ensure_private(self):
        pass

    def put(self, path, body):
        self.files[path] = body

    def get(self, path):
        return self.files[path]

    def size(self, path):
        return len(self.files[path]) if path in self.files else None


def run_id(day: date) -> str:
    return f"run-{day:%Y%m%d}"


def offer(day: date, key: str) -> dict:
    return {
        "snapshot_date": day,
        "offer_key": key,
        "platform": "getmobil",
        "run_id": run_id(day),
        "fetched_at": datetime(day.year, day.month, day.day, 2, 0, tzinfo=UTC),
        "model": "iPhone 13",
        "storage_gb": 128,
        "color": "Mavi",
        "condition_raw": "Mükemmel",
        "sim_type": None,
        "battery_raw": None,
        "warranty_raw": None,
        "sku": None,
        "condition_flags": [],
        "seller_id": int(key.rsplit(":", 1)[1]),
        "is_buybox": True,
        "price_tl": Decimal("25000.00"),
        "list_price_tl": None,
        "promo_pct": None,
        "stock_qty": 1,
        "in_stock": True,
        "product_url": "https://getmobil.com/x/",
        "offer_url": "https://getmobil.com/x/",
        "payload": Jsonb({"seller": {"vendor_id": 1}}) if day in PAYLOAD_DAYS[key] else None,
        "payload_hash": "a" * 64,
        "parser_version": "getmobil-2",
    }


def pipeline_run(day: date) -> dict:
    started = datetime(day.year, day.month, day.day, 2, 0, tzinfo=UTC)
    values = dict.fromkeys(snapshots.RUN_COLUMNS, 0)
    return values | {
        "run_id": run_id(day),
        "workflow": "test",
        "source": "getmobil",
        "snapshot_date": day,
        "started_at": started,
        "finished_at": started + timedelta(minutes=40),
        "stop_reason": "completed",
        "runtime_seconds": Decimal("2400"),
        "summary": Jsonb({}),
    }


def insert(conn: psycopg.Connection, table: str, rows: list[dict]) -> None:
    columns = list(rows[0])
    with conn.cursor() as cur:
        cur.executemany(
            f"insert into {table} ({', '.join(columns)}) values ({', '.join(['%s'] * len(columns))})",
            [tuple(row[c] for c in columns) for row in rows],
        )


def count(conn: psycopg.Connection, table: str, where: str = "true") -> int:
    return conn.execute(f"select count(*) from {table} where {where}").fetchone()[0]


@contextmanager
def fresh_database(name: str) -> Iterator[psycopg.Connection]:
    """An empty database of its own on the test server, so the dbt tests' database (whose tables CI documents) is left
    alone; dropped afterwards."""
    assert urlsplit(TEST_URL).hostname in {"localhost", "127.0.0.1"}, "the retention tests create and drop databases"
    with psycopg.connect(TEST_URL, autocommit=True) as admin:
        admin.execute(f"drop database if exists {name} with (force)")
        admin.execute(f"create database {name}")
        try:
            with psycopg.connect(urlunsplit(urlsplit(TEST_URL)._replace(path=f"/{name}")), autocommit=True) as conn:
                yield conn
        finally:
            admin.execute(f"drop database if exists {name} with (force)")


@pytest.fixture
def world():
    with fresh_database("radar_retention_test") as conn:
        conn.execute(snapshots.DDL)
        insert(conn, "ops.pipeline_runs", [pipeline_run(day) for day in DAYS])
        offers = [offer(day, key) for key, days in LISTED.items() for day in days]
        insert(conn, "raw.offer_snapshots", offers)
        insert(
            conn,
            "raw.rejected_offers",
            [
                {"run_id": run_id(d), "snapshot_date": d, "platform": "getmobil", "offer_key": "x", "reason": "r"}
                for d in DAYS
            ],
        )
        conn.execute("create schema core")
        conn.execute(
            "create table core.fct_offer_daily as select snapshot_date, offer_key, platform from raw.offer_snapshots"
        )
        conn.execute("create schema marts")
        for table, column in retention.SUMMARIES.items():
            conn.execute(f"create table {table} ({column} date)")
            conn.execute(f"insert into {table} values (%s)", (TODAY - timedelta(days=1),))
        store = MemoryStore()
        parquet_export.archive(
            parquet_export.Database(conn), store, now=datetime(2027, 1, 20, 9, 0, tzinfo=UTC), recheck_weeks=2
        )
        yield conn, store


@needs_db
def test_the_report_only_mode_checks_but_deletes_nothing(world):
    conn, store = world
    tables = ("raw.offer_snapshots", "raw.rejected_offers", "core.fct_offer_daily")
    before = {table: count(conn, table) for table in tables}
    report = retain(conn, store, SETTINGS, today=TODAY, delete=False)
    assert not report.problems and not report.deleted
    rows = {cut.rule.table: cut.rows for cut in report.cuts}
    # W42 holds 22 offer rows; the payload rows of X and V stay as their anchors
    assert rows == {
        "raw.rejected_offers": 70,  # 12.10 to 20.12, ten weeks
        "raw.offer_snapshots": 20,
        "core.fct_offer_daily": 22,
        "ops.pipeline_runs": 0,
    }
    assert {table: count(conn, table) for table in before} == before
    assert count(conn, "pg_tables", "schemaname = 'ops' and tablename = 'retention_runs'") == 0
    checks = {(c.table, str(c.week)) for c in report.checks if c.content_sha256}
    assert ("raw.offer_snapshots", "2026-W42") in checks and ("raw.rejected_offers", "2026-W51") in checks


@needs_db
def test_a_cut_deletes_archived_weeks_and_keeps_the_payload_anchors(world):
    conn, store = world
    report = retain(conn, store, SETTINGS, today=TODAY, delete=True, run_id="r1")
    assert report.deleted and not report.problems
    old = conn.execute(
        "select offer_key, snapshot_date from raw.offer_snapshots where snapshot_date < '2026-10-19' order by 1"
    ).fetchall()
    assert old == [(X, FIRST_DAY), (V, FIRST_DAY)]  # Y has a payload on 19.10, Z is gone
    assert count(conn, "core.fct_offer_daily", "snapshot_date < '2026-10-19'") == 0
    assert count(conn, "raw.rejected_offers", "snapshot_date < '2026-12-21'") == 0
    assert count(conn, "raw.rejected_offers") == len(DAYS) - 70
    assert count(conn, "ops.pipeline_runs") == len(DAYS)  # 180 days: none goes
    recorded = conn.execute(
        "select table_name, iso_week, kept_from, rows_deleted, content_sha256 is not null from ops.retention_runs"
        " where table_name <> 'raw.rejected_offers' order by 1"
    ).fetchall()
    assert recorded == [
        ("core.fct_offer_daily", "2026-W42", date(2026, 10, 19), 22, False),
        ("raw.offer_snapshots", "2026-W42", date(2026, 10, 19), 20, True),
    ]
    # the same day again: the anchors are still needed, nothing else is due
    again = retain(conn, store, SETTINGS, today=TODAY, delete=True, run_id="r2")
    assert again.rows == 0 and not again.deleted


@needs_db
def test_a_week_already_cut_is_checked_against_the_archive_its_cut_verified(world):
    conn, store = world
    retain(conn, store, SETTINGS, today=TODAY, delete=True)
    # A week later 19.10-25.10 goes too. X keeps its anchor of 12.10 (it never changed); V's first kept row (26.10)
    # still has no payload, so its anchor stays; W42 lost rows but was verified before its cut.
    later = retain(conn, store, SETTINGS, today=TODAY + timedelta(days=7), delete=True)
    assert later.deleted and not later.problems
    assert {cut.rule.table: cut.rows for cut in later.cuts}["raw.offer_snapshots"] == 7 + 6 + 6  # X, Y, V in W43
    old = conn.execute(
        "select offer_key, snapshot_date from raw.offer_snapshots where snapshot_date < '2026-10-26' order by 1, 2"
    ).fetchall()
    assert old == [(X, FIRST_DAY), (Y, date(2026, 10, 19)), (V, FIRST_DAY)]  # Y's 19.10 payload is now its anchor


@needs_db
def test_rows_that_differ_from_the_archive_stop_every_cut(world):
    conn, store = world
    conn.execute(
        "update raw.offer_snapshots set price_tl = 1 where offer_key = %s and snapshot_date = %s", (Z, FIRST_DAY)
    )
    report = retain(conn, store, SETTINGS, today=TODAY, delete=True)
    assert not report.deleted
    assert report.problems == [
        "raw.offer_snapshots getmobil 2026-W42: the rows differ from the archived ones; archive the week again"
        " (--week 2026-W42)"
    ]
    assert count(conn, "raw.rejected_offers") == len(DAYS)  # the other tables keep everything too
    assert count(conn, "core.fct_offer_daily", "snapshot_date < '2026-10-19'") == 22


@needs_db
def test_a_missing_archive_file_or_record_stops_every_cut(world):
    conn, store = world
    del store.files[OFFER_SNAPSHOTS.path("getmobil", W42)]
    conn.execute("delete from ops.archive_runs where table_name = 'raw.rejected_offers' and iso_week = '2026-W45'")
    report = retain(conn, store, SETTINGS, today=TODAY, delete=True)
    assert not report.deleted
    assert set(report.problems) == {
        "raw.offer_snapshots getmobil 2026-W42: the archived file is missing or not its recorded size",
        "raw.rejected_offers getmobil 2026-W45: the week is not archived",
    }
    assert count(conn, "raw.offer_snapshots", "snapshot_date < '2026-10-19'") == 22


@needs_db
def test_marts_behind_the_cut_stop_the_detail_cut(world):
    conn, store = world
    conn.execute("update marts.offer_lifecycle set last_seen = '2026-10-15'")
    report = retain(conn, store, SETTINGS, today=TODAY, delete=True)
    assert report.problems == ["marts.offer_lifecycle has not processed the days before 19.10.2026"]
    assert not report.deleted


@needs_db
def test_a_pipeline_run_stays_while_a_kept_row_refers_to_it(world):
    conn, store = world
    settings = RetentionSettings(ops_days=60)  # keeps 16.11 on
    report = retain(conn, store, settings, today=TODAY, delete=True)
    assert report.deleted and not report.problems
    # Runs before 16.11 go once neither a kept offer row nor a kept rejection names them: 13.10 to 18.10. The run of
    # 12.10 made the anchors, and the offer rows of 19.10 on are kept.
    assert {cut.rule.table: cut.rows for cut in report.cuts}["ops.pipeline_runs"] == 6
    kept = [day for (day,) in conn.execute("select snapshot_date from ops.pipeline_runs order by 1").fetchall()]
    assert kept[:2] == [FIRST_DAY, date(2026, 10, 19)]


@needs_db
def test_an_archive_week_is_never_rewritten_after_its_cut(world):
    conn, store = world
    retain(conn, store, SETTINGS, today=TODAY, delete=True)
    with pytest.raises(ArchiveError, match="not overwritten with fewer rows"):
        parquet_export.archive(
            parquet_export.Database(conn),
            store,
            now=datetime(2027, 1, 20, 9, 0, tzinfo=UTC),
            recheck_weeks=2,
            week=W42,
        )


# The restore procedure (price_radar.archive.restore): the archive back into an empty database, after a cut.


def test_the_target_must_not_be_the_production_database():
    production = "postgresql://owner:pw@db.example:5432/neondb?sslmode=require"
    assert restore.same_database(production, "postgresql://other:x@db.example/neondb")
    assert not restore.same_database(production, "postgresql://postgres:postgres@localhost:5432/neondb")
    assert not restore.same_database(production, "postgresql://owner:pw@db.example:5432/scratch")


@pytest.fixture
def target(world):
    with fresh_database("radar_restore_test") as conn:
        yield conn


@needs_db
def test_the_archive_restores_the_whole_history_after_a_cut(world, target):
    conn, store = world
    conn.execute(fx_rates.DDL)
    conn.execute(
        "insert into ref.fx_rates (currency, announced_on, valid_from, unit, forex_selling, source_url, fetched_at,"
        " parser_version) values ('USD', '2026-10-09', '2026-10-10', 1, 41.5, 'https://www.tcmb.gov.tr/x.xml', now(),"
        " 'tcmb-1')"
    )
    retain(conn, store, SETTINGS, today=TODAY, delete=True)
    loaded = restore.load(conn, target, store)
    assert min(loaded.weeks) == W42 and max(loaded.weeks) == IsoWeek(2027, 2)
    assert loaded.recent_after == date(2027, 1, 17)
    offers = sum(len(days) for days in LISTED.values())
    assert count(target, "raw.offer_snapshots") == offers  # the cut weeks are back
    assert loaded.recent == {"ops.pipeline_runs": 2, "raw.offer_snapshots": 6, "raw.rejected_offers": 2}
    assert count(target, "ops.pipeline_runs") == count(target, "raw.rejected_offers") == len(DAYS)
    assert count(target, "ref.fx_rates") == 1
    # the restored week is exactly the week archived, payloads included
    archived = parquet_export.Database(conn).latest()[(OFFER_SNAPSHOTS.name, "getmobil", W42)]
    rows = parquet_export.Database(target).rows(OFFER_SNAPSHOTS, "getmobil", W42)
    assert parquet_export.rows_sha256(rows) == archived.content_sha256
    assert count(target, "raw.offer_snapshots", "payload is not null") == 5
    with pytest.raises(ArchiveError, match="already holds offers"):
        restore.load(conn, target, store)


@needs_db
def test_a_file_that_is_not_the_recorded_one_stops_the_restore(world, target):
    conn, store = world
    store.files[OFFER_SNAPSHOTS.path("getmobil", W42)] = b"not parquet"
    with pytest.raises(ArchiveError, match="not the one recorded"):
        restore.load(conn, target, store, recent=False)
    assert target.execute("select to_regclass('raw.offer_snapshots')").fetchone() == (None,)  # one transaction


@needs_db
def test_the_comparison_counts_rows_and_columns_without_values(world, target):
    conn, _ = world
    rows = [(date(2026, 11, n), "getmobil", 100.0 - n) for n in range(1, 11)]
    rebuilt = [rows[0], (date(2026, 11, 2), "getmobil", 1.0), *rows[2:9], (date(2026, 11, 12), "getmobil", 9.0)]
    for db, values in ((conn, rows), (target, rebuilt)):
        db.execute("create schema if not exists marts")
        db.execute("drop table if exists marts.price_index")
        db.execute(
            "create table marts.price_index"
            " (snapshot_date date, platform text, index_tl float, computed_at timestamptz default now())"
        )
        with db.cursor() as cur:
            cur.executemany(
                "insert into marts.price_index (snapshot_date, platform, index_tl) values (%s, %s, %s)", values
            )
    difference = restore.compare_table(conn, target, "marts.price_index", settle_days=3)
    # 10.11 only in production and 12.11 only in the target; of the days both hold (1-9.11), the last three may still
    # be computed again: 1-5.11 are compared
    assert (difference.production_rows, difference.target_rows) == (5, 5)
    assert (difference.only_production, difference.only_target, difference.differing) == (0, 0, 1)
    assert difference.columns == {"index_tl": 1} and not difference.same
    assert "index_tl (1)" in restore.compare_markdown([difference])
    assert restore.lookback_days() == 3
