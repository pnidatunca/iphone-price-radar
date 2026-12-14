"""The dbt models on a real PostgreSQL with synthetic offers.

These tests wipe the raw, ref, ops and dbt schemas of the database RADAR_TEST_DATABASE_URL names, so they run only
when it is set and points to a local server: the service container of the CI job, or a scratch database. They load
six days in two batches, as two nightly runs would (with a fallback run adding an offer to a day already built),
check the figures, then rebuild everything at once and require the same marts.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlsplit

import psycopg
import pytest
from psycopg.types.json import Jsonb

from price_radar.analysis import charts
from price_radar.analysis import run as analysis
from price_radar.archive import retention
from price_radar.archive.parquet_export import IsoWeek
from price_radar.archive.retention import WeekCheck
from price_radar.storage import fx_rates, snapshots
from price_radar.transform import runner

TEST_URL = os.environ.get("RADAR_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not TEST_URL, reason="RADAR_TEST_DATABASE_URL is not set")

D1, D2, D3, D4, D5, D6 = (date(2026, 10, 17) + timedelta(days=n) for n in range(6))  # Saturday 17.10 to Thursday 22.10
# Bulletins announced on Friday 16.10 and Monday to Wednesday: Saturday to Monday use Friday's rate.
BULLETINS = {date(2026, 10, 16): "40", date(2026, 10, 19): "41", date(2026, 10, 20): "42", date(2026, 10, 21): "43"}
VARS = {"index_base_start": D3.isoformat(), "index_base_end": D4.isoformat(), "index_min_offers": 1}
READER = "radar_reader"
MARTS = {
    "daily_segment_prices": ("snapshot_date", "segment_id"),
    "daily_market": ("snapshot_date",),
    "daily_condition_premiums": ("snapshot_date", "condition_raw", "seller_group"),
    "daily_seller_positions": ("snapshot_date", "seller_key"),
    "offer_lifecycle": ("offer_key",),
    "price_index": ("snapshot_date",),
}
STAMPS = {"computed_at", "updated_at"}


def payload(seller: int, **seller_fields):
    return {"variant": {"title": "Yenilenmiş iPhone"}, "seller": {"vendor_id": seller, **seller_fields}}


def offer(day, key, price, *, model="iPhone 13", storage=128, condition="Mükemmel", data=None, listed=True):
    seller = int(key.rsplit(":", 1)[1])
    return {
        "snapshot_date": day,
        "offer_key": key,
        "platform": "getmobil",
        "run_id": f"run-{day:%m%d}",
        "fetched_at": datetime(day.year, day.month, day.day, 2, 0, tzinfo=UTC),
        "model": model,
        "storage_gb": storage,
        "color": "Mavi",
        "condition_raw": condition,
        "sim_type": "physical",
        "battery_raw": None,
        "warranty_raw": None,
        "sku": None,
        "condition_flags": [],
        "seller_id": seller,
        "is_buybox": seller == 1,
        "price_tl": Decimal(price),
        # rows of parser getmobil-1 had no list price; the payload kept the struck-through price
        "list_price_tl": Decimal(price) if listed else None,
        "promo_pct": Decimal("0.00") if listed else None,
        "stock_qty": 2,
        "in_stock": True,
        "product_url": "https://getmobil.com/satin-al/cep-telefonu/apple/iphone-13/x-100/",
        "offer_url": f"https://getmobil.com/satin-al/cep-telefonu/apple/iphone-13/x-100/?merchantId={seller}",
        "payload": Jsonb(data) if data is not None else None,
        "payload_hash": f"{key}:{price}".encode().hex()[:64].ljust(64, "0"),
        "parser_version": "getmobil-1" if not listed else "getmobil-2",
    }


A, B, C, D, F, G = (f"getmobil:{key}" for key in ("100:1", "100:2", "200:2", "300:3", "300:4", "300:1"))
FIRST_BATCH = [
    # A: Getmobil itself, one price, its payload stored once; no list price on the first two days
    offer(D1, A, "30000", data=payload(1, is_getmobil=True, score=9.1, strikethrough_price=33000), listed=False),
    offer(D2, A, "30000", listed=False),
    offer(D3, A, "30000"),
    offer(D4, A, "30000"),
    # B: another seller of the same variant cutting its price, missing on D4
    offer(D1, B, "31000", data=payload(2, is_getmobil=False, score=8.0)),
    offer(D2, B, "30500", data=payload(2, is_getmobil=False, score=8.0)),
    offer(D3, B, "30500"),
    offer(D1, C, "35000", storage=256, data=payload(2, is_getmobil=False)),
    *(offer(day, C, "35000", storage=256) for day in (D2, D3, D4)),
    offer(D1, D, "26000", condition="İyi", data=payload(3, is_getmobil=False)),
    *(offer(day, D, "26000", condition="İyi") for day in (D2, D3, D4)),
]
SECOND_BATCH = [
    # the fallback run of D4 found one more offer, loaded after D4 was built
    offer(D4, F, "25000", condition="İyi", data=payload(4, is_getmobil=False)) | {"run_id": "run-1020-fallback"},
    offer(D5, A, "30000"),
    offer(D6, A, "30000"),
    offer(D5, B, "29000", data=payload(2, is_getmobil=False, score=8.2)),
    offer(D6, B, "29000"),
    *(offer(day, C, "35000", storage=256) for day in (D5, D6)),
    *(offer(day, D, "26000", condition="İyi") for day in (D5, D6)),
    *(offer(day, F, "25000", condition="İyi") for day in (D5, D6)),
    # Getmobil itself also sells the İyi variant from D5: 27000 against its own 30000 Mükemmel offer
    offer(D5, G, "27000", condition="İyi", data=payload(1, is_getmobil=True)),
    offer(D6, G, "27000", condition="İyi"),
    # a model ref.devices lacks: a warning, not a failure
    offer(D6, "getmobil:900:5", "99999", model="iPhone 99", data=payload(5, is_getmobil=False)),
]


def run_row(run_id: str, day: date) -> dict:
    started = datetime(day.year, day.month, day.day, 2, 0, tzinfo=UTC)
    values = dict.fromkeys(snapshots.RUN_COLUMNS, 0)
    values |= {
        "run_id": run_id,
        "workflow": "test",
        "source": "getmobil",
        "snapshot_date": day,
        "started_at": started,
        "finished_at": started + timedelta(minutes=40),
        "stop_reason": "completed",
        "runtime_seconds": Decimal("2400"),
        "summary": Jsonb({}),
    }
    return values


def insert(conn: psycopg.Connection, table: str, rows: list[dict]) -> None:
    columns = list(rows[0])
    with conn.cursor() as cur:
        cur.executemany(
            f"insert into {table} ({', '.join(columns)}) values ({', '.join(['%s'] * len(columns))})",
            [tuple(row[c] for c in columns) for row in rows],
        )


def load(conn: psycopg.Connection, rows: list[dict]) -> None:
    runs = {(row["run_id"], row["snapshot_date"]) for row in rows}
    insert(conn, "ops.pipeline_runs", [run_row(run_id, day) for run_id, day in sorted(runs)])
    insert(conn, "raw.offer_snapshots", rows)


def build(select: str | None = None, **extra_vars):
    report = runner.build(
        runner.connection_variables(TEST_URL), select=select, extra=["--vars", json.dumps(VARS | extra_vars)]
    )
    assert not report.failed, runner.report_lines(report)
    return report


def table(conn, name, key):
    rows = conn.execute(f"select * from marts.{name} order by {', '.join(key)}").fetchall()
    columns = [c.name for c in conn.execute(f"select * from marts.{name} limit 0").description]
    return [{c: v for c, v in zip(columns, row, strict=True) if c not in STAMPS} for row in rows]


@pytest.fixture(scope="module")
def db():
    assert urlsplit(TEST_URL).hostname in {"localhost", "127.0.0.1"}, "the dbt tests wipe their database"
    with psycopg.connect(TEST_URL, autocommit=True) as conn:
        for schema in ("marts", "core", "staging", "raw", "ref", "ops", "ml"):
            conn.execute(f"drop schema if exists {schema} cascade")
        conn.execute(snapshots.DDL)
        conn.execute(fx_rates.DDL)
        insert(
            conn,
            "ref.fx_rates",
            [
                {
                    "currency": "USD",
                    "announced_on": day,
                    "valid_from": day + timedelta(days=1),
                    "unit": 1,
                    "forex_selling": Decimal(rate),
                    "source_url": f"https://www.tcmb.gov.tr/kurlar/{day:%Y%m}/{day:%d%m%Y}.xml",
                    "fetched_at": datetime(2026, 10, 22, tzinfo=UTC),
                    "parser_version": "tcmb-1",
                }
                for day, rate in BULLETINS.items()
            ],
        )
        if conn.execute("select 1 from pg_roles where rolname = %s", (READER,)).fetchone() is None:
            conn.execute(f"create role {READER} nologin")
        load(conn, FIRST_BATCH)
        first = build()
        load(conn, SECOND_BATCH)
        second = build()
        incremental = {name: table(conn, name, key) for name, key in MARTS.items()}
        yield conn, first, second, incremental


def test_the_first_build_is_clean_and_the_unknown_model_only_warns(db):
    _, first, second, _ = db
    assert not first.warned
    warned = [node.name for node in second.problems]
    assert warned and all(node.status == "warn" for node in second.problems)
    assert any(name.startswith("relationships_stg_offer_snapshots_device_id") for name in warned)


def test_staging_carries_the_payload_and_rebuilds_old_list_prices(db):
    conn, *_ = db
    rows = conn.execute(
        "select snapshot_date, payload_date, seller_is_platform, seller_score, list_price_tl, promo_pct,"
        " list_price_from_payload from staging.stg_offer_snapshots where offer_key = %s order by snapshot_date",
        (A,),
    ).fetchall()
    assert [row[1] for row in rows] == [D1] * 6  # the payload of D1 serves every later day
    assert {(row[2], row[3]) for row in rows} == {(True, Decimal("9.1"))}
    assert rows[0][4:] == (Decimal("33000"), Decimal("9.09"), True)  # struck-through price of the payload
    assert rows[2][4:] == (Decimal("30000.00"), Decimal("0.00"), False)
    scores = conn.execute(
        "select snapshot_date, seller_score from staging.stg_offer_snapshots where offer_key = %s order by 1", (B,)
    ).fetchall()
    assert [s for _, s in scores] == [Decimal("8.0")] * 3 + [Decimal("8.2")] * 2


def test_each_day_takes_the_rate_announced_before_it(db):
    conn, *_ = db
    rates = conn.execute(
        "select snapshot_date, min(usd_try), bool_and(fx_confirmed), min(price_usd) filter (where offer_key = %s)"
        " from core.fct_offer_daily group by 1 order by 1",
        (A,),
    ).fetchall()
    assert [(day, rate, confirmed) for day, rate, confirmed, _ in rates] == [
        (D1, 40, True),
        (D2, 40, True),
        (D3, 40, True),  # Monday: Friday's bulletin
        (D4, 41, True),
        (D5, 42, True),
        (D6, 43, False),  # no later bulletin yet
    ]
    assert rates[3][3] == Decimal("731.71")  # 30000 / 41


def test_the_lifecycle_merges_new_days_and_late_offers(db):
    conn, *_ = db
    rows = {
        row[0]: row[1:]
        for row in conn.execute(
            "select offer_key, first_seen, last_seen, days_seen, first_price_tl, last_price_tl, min_price_tl,"
            " max_price_tl, price_change_count, price_cut_count from marts.offer_lifecycle"
        ).fetchall()
    }
    # B: 31000 -> 30500 in the first build, -> 29000 after its missing day in the second
    assert rows[B] == (D1, D6, 5, 31000, 29000, 29000, 31000, 2, 2)
    assert rows[A] == (D1, D6, 6, 30000, 30000, 30000, 30000, 0, 0)
    assert rows[F][:3] == (D4, D6, 3)  # the fallback run's offer of a day built before


def test_segment_prices_include_what_a_later_run_added(db):
    conn, *_ = db
    row = conn.execute(
        "select offer_count, median_price_tl, seller_count from marts.daily_segment_prices"
        " where snapshot_date = %s and segment_id = 'iPhone 13 128 GB · İyi'",
        (D4,),
    ).fetchone()
    assert row == (2, Decimal("25500.00"), 2)
    market = conn.execute("select offer_count from marts.daily_market where snapshot_date = %s", (D4,)).fetchone()
    assert market == (4,)


def test_conditions_are_compared_within_a_seller(db):
    conn, *_ = db
    rows = conn.execute(
        "select snapshot_date, seller_group, pairs, median_difference_pct from marts.daily_condition_premiums"
        " where condition_raw = 'İyi' order by 1, 2"
    ).fetchall()
    # only Getmobil (seller 1) sells both conditions of the iPhone 13 128 GB, from D5 on; other sellers' İyi
    # offers have no Mükemmel offer of their own to compare with
    assert rows == [(day, group, 1, Decimal("-10.00")) for day in (D5, D6) for group in ("all", "platform")]


def test_sellers_are_placed_against_the_segment_median(db):
    conn, *_ = db
    rows = {
        (row[0], row[1]): row[2:]
        for row in conn.execute(
            "select snapshot_date, seller_key, segment_count, compared_segment_count, median_position_pct,"
            " below_median_count, above_median_count, cheapest_count from marts.daily_seller_positions"
        ).fetchall()
    }
    # From D5 the İyi segment has three sellers: 25000 (seller 4), 26000 (seller 3) and Getmobil's 27000. The
    # Mükemmel segments have one or two, too few to compare.
    for day in (D5, D6):
        assert rows[day, "getmobil:1"] == (2, 1, Decimal("3.85"), 0, 1, 0)
        assert rows[day, "getmobil:3"] == (1, 1, Decimal("0.00"), 0, 0, 0)
        assert rows[day, "getmobil:4"] == (1, 1, Decimal("-3.85"), 1, 0, 1)
        assert rows[day, "getmobil:2"] == (2, 0, None, 0, 0, 0)
    assert rows[D4, "getmobil:4"] == (1, 0, None, 0, 0, 0)  # two İyi sellers on D4


def test_the_analyses_run_on_the_marts(db, tmp_path):
    values = VARS | {"analysis_days": 2, "analysis_min_offers": 1, "analysis_min_compared": 1}
    compiled = analysis.compile_analyses(runner.connection_variables(TEST_URL), values)
    assert [a.name for a in compiled] == analysis.ORDER
    results = analysis.run_analyses(TEST_URL, compiled)
    tables = {t.name: [dict(zip(t.columns, row, strict=True)) for row in t.rows] for t in results}

    # The report charts read the tables as they are written: every chart is drawn from the real columns.
    analysis.write(results, tmp_path, analysis.markdown(results))
    written, skipped = charts.draw(tmp_path, tmp_path / "charts", charts.Settings(min_pairs=1))
    assert (len(written), skipped) == (2 * len(charts.CHARTS), [])

    (overview,) = tables["overview"]
    assert (overview["start_day"], overview["end_day"], overview["days"], overview["window_start"]) == (D1, D6, 6, D5)

    conditions = {row["condition"]: row for row in tables["a2_conditions"]}
    # D5 and D6: the İyi median 26000 against the Mükemmel median 29500 mixes sellers; Getmobil's own İyi offer is 10%
    # below its own Mükemmel offer
    assert conditions["İyi"]["segment_median_pct"] == Decimal("-11.9")
    assert (conditions["İyi"]["within_seller_pct"], conditions["İyi"]["within_seller_platform_pct"]) == (-10, -10)
    assert conditions["İyi"]["within_seller_others_pct"] is None

    platform, others = tables["a3_seller_positions"]
    assert (platform["sellers"], platform["mean_position_pct"], platform["cheapest_pct"]) == (
        "platform",
        Decimal("3.9"),
        0,
    )
    assert (others["active_sellers"], others["compared_segment_days"], others["mean_position_pct"]) == (
        4,
        4,
        Decimal("-1.9"),
    )
    assert (others["cheapest_pct"], others["mapped_sellers"], others["within_5_pct"]) == (50, 2, 2)
    assert len(tables["a3_seller_map"]) == 3
    assert {row["position_band"] for row in tables["a3_seller_map"]} == {"within"}  # all within 5% of the median

    # Flows 3 days away from the ends only: new offers from D4 (F, G and the unknown model, one a day), ended offers on
    # D2 to D4 (none: B was missing on D4 but returned)
    weeks = [
        (row["week_start"], row["days"], row["new_days"], row["new_offers_a_day"], row["ended_days"])
        for row in tables["a6_supply_weekly"]
    ]
    assert weeks == [(date(2026, 10, 12), 2, 0, None, 1), (date(2026, 10, 19), 4, 3, 1, 2)]
    assert {row["ended_offers_a_day"] for row in tables["a6_supply_weekly"]} == {0}
    (generation,) = tables["a1_age_curve"]
    assert (generation["generation"], generation["segments"]) == (13, 2)
    assert all(row["change_per_year_pct"] is None for row in tables["a1_fit"])  # one age: no slope
    step, median = tables["a1_storage_steps"]
    assert (step["from_gb"], step["to_gb"], step["apple_step_usd"]) == (128, 256, 100)
    assert median["model"] == "median of 1 steps"


def test_the_index_is_the_fixed_basket_formula_when_every_segment_is_priced(db):
    conn, *_ = db
    basket = conn.execute(
        "select segment_id, weight, ref_price_tl from marts.price_index_basket where basket_start = %s", (D3,)
    ).fetchall()
    assert {segment for segment, *_ in basket} == {
        "iPhone 13 128 GB · Mükemmel",
        "iPhone 13 256 GB · Mükemmel",
        "iPhone 13 128 GB · İyi",
    }
    medians = dict(
        ((day, segment), price)
        for day, segment, price in conn.execute(
            "select snapshot_date, segment_id, median_price_tl from marts.daily_segment_prices"
        ).fetchall()
    )
    index = conn.execute("select snapshot_date, index_tl, segments_priced from marts.price_index order by 1").fetchall()
    assert [day for day, *_ in index] == [D3, D4, D5, D6]
    for day, value, priced in index:
        expected = 100 * sum(weight * medians[day, segment] / base for segment, weight, base in basket)
        assert priced == 3 and abs(value - expected) < Decimal("0.01"), (day, value, expected)


def test_the_reader_role_sees_the_marts_only(db):
    conn, *_ = db
    allowed = conn.execute(
        "select has_table_privilege(%s, 'marts.daily_segment_prices', 'select'),"
        " has_table_privilege(%s, 'raw.offer_snapshots', 'select')",
        (READER, READER),
    ).fetchone()
    assert allowed == (True, False)


def test_the_views_show_what_the_model_wrote_and_the_reader_can_read_them(db):
    conn, *_ = db
    # The build created the model's tables (the transform does, before dbt), so the views exist over empty tables.
    assert conn.execute("select count(*) from marts.deal_radar").fetchone()[0] == 0
    (day, deal), (_, other) = conn.execute(
        "select snapshot_date, offer_key from core.fct_offer_daily"
        " where snapshot_date = (select max(snapshot_date) from core.fct_offer_daily) order by offer_key limit 2"
    ).fetchall()
    scores = [
        (day - timedelta(days=1), deal, True),  # an older day's deal is not today's
        (day, deal, True),
        (day, other, False),
    ]
    with conn.cursor() as cur:
        cur.executemany(
            "insert into ml.offer_scores (snapshot_date, offer_key, platform, model_version, price_tl,"
            " expected_price_tl, low_95_tl, deal_score, is_deal, thin_segment, outlier, explanation)"
            " values (%s, %s, 'getmobil', 'v1', 40000, 50000, 45000, 0.2, %s, false, false, %s)",
            [(d, key, flag, Jsonb({"base_usd": 1000, "effects": []}) if flag else None) for d, key, flag in scores],
        )
    radar = conn.execute(
        "select snapshot_date, model, deal_score, offer_url, explanation from marts.deal_radar"
    ).fetchall()
    assert len(radar) == 1 and radar[0][0] == day and radar[0][1] and radar[0][2] == Decimal("0.2")
    assert radar[0][3].startswith("https://") and radar[0][4]["base_usd"] == 1000

    conn.execute(
        "insert into ml.valuations (snapshot_date, device_id, condition_raw, model, storage_gb, generation, series,"
        " offers_30d, model_version, usd_try, expected_price_tl, explanation) values"
        " (%(old)s, 'iPhone 13|128', 'Mükemmel', 'iPhone 13', 128, 13, 'standart', 4, 'v1', 49, 30000, '{}'),"
        " (%(day)s, 'iPhone 13|128', 'Mükemmel', 'iPhone 13', 128, 13, 'standart', 5, 'v1', 49, 29000, '{}')",
        {"old": day - timedelta(days=1), "day": day},
    )
    assert conn.execute("select snapshot_date, offers_30d from marts.valuations").fetchall() == [(day, 5)]

    metrics = {"mape_pct": 6.9, "coverage_95_pct": 94.2, "deals": 16}
    conn.execute(
        "insert into ml.model_versions (version, model, trained_at, train_start, train_end, test_start, test_end,"
        " train_pairs, test_pairs, metrics, champion_metrics, decision, reason, path, file_sha256, size_bytes,"
        " champion) values ('v1', 'M2-ns', now(), %s, %s, %s, %s, 100, 20, %s, %s, 'promoted', 'first model',"
        " 'models/m2-ns/v1.json', 'abc', 10, true)",
        (D1, D2, D3, D4, Jsonb(metrics), Jsonb({"mape_pct": 7.0})),
    )
    versions = conn.execute("select version, mape_pct, coverage_95_pct, champion_mape_pct from marts.model_versions")
    assert versions.fetchall() == [("v1", Decimal("6.9"), Decimal("94.2"), Decimal("7.0"))]
    columns = [c.name for c in conn.execute("select * from marts.model_versions limit 0").description]
    assert not {"path", "file_sha256", "mlflow_run_id", "run_id"} & set(columns)

    conn.execute(
        "insert into ops.model_monitoring (snapshot_date, model_version, offers_scored, deals, thin_deals, new_pairs)"
        " values (%s, 'v1', 1800, 16, 2, 250)",
        (day,),
    )
    conn.execute(
        "insert into ops.drift_reports (week_end, column_name, psi, status, method, largest_change, reference_share,"
        " current_share, week_start, reference_start, current_rows, reference_rows)"
        " values (%s, 'price_usd', 0.04, 'stable', 'deciles', %s, 0.1, 0.134, %s, %s, 1556, 6389)",
        (day, "1,532–1,835: 10.0% → 13.4%", day - timedelta(days=6), day - timedelta(days=34)),
    )
    assert conn.execute("select deals from marts.model_monitoring").fetchone() == (16,)
    assert conn.execute("select status from marts.drift_reports").fetchone() == ("stable",)

    # A hand-labelled week (plan 11.8): 3 real deals, 1 not, 2 unsure (one gone), 1 not labelled yet.
    marks = [
        ("deal", None),
        ("deal", None),
        ("deal", None),
        ("not_deal", "stale_expected"),
        ("unsure", "gone"),
        ("unsure", None),
        (None, None),
    ]
    with conn.cursor() as cur:
        cur.executemany(
            "insert into ml.deal_labels (list_end, list_start, rank, offer_key, snapshot_date, model_version, model,"
            " storage_gb, condition_raw, price_tl, expected_price_tl, deal_score, thin_segment, days_flagged,"
            " offer_url, label, reason, note)"
            " values (%s, %s, %s, %s, %s, 'v1', 'iPhone Air', 256, 'Mükemmel', 40000, 50000, 0.2, false, 1,"
            " 'https://getmobil.com/x', %s, %s, 'a note')",
            [
                (day, day - timedelta(days=6), rank, f"getmobil:{rank}:1", day, label, reason)
                for rank, (label, reason) in enumerate(marks, start=1)
            ],
        )
    precision = conn.execute(
        "select listed, labeled, real_deals, not_deals, unsure, listings_gone, deal_precision, stale_expected,"
        " model_versions from marts.deal_precision"
    ).fetchall()
    assert precision == [(7, 6, 3, 1, 2, 1, Decimal("0.750"), 1, "v1")]
    columns = [c.name for c in conn.execute("select * from marts.deal_precision limit 0").description]
    assert not {"offer_key", "offer_url", "note", "model"} & set(columns)

    views = ("deal_radar", "valuations", "model_versions", "model_monitoring", "drift_reports", "deal_precision")
    for view in views:
        readable = conn.execute("select has_table_privilege(%s, %s, 'select')", (READER, f"marts.{view}")).fetchone()
        assert readable == (True,), view
    hidden = conn.execute(
        "select has_table_privilege(%s, 'ml.offer_scores', 'select'), has_table_privilege(%s, 'ml.model_versions',"
        " 'select'), has_table_privilege(%s, 'ml.deal_labels', 'select')",
        (READER, READER, READER),
    ).fetchone()
    assert hidden == (False, False, False)


def test_a_full_rebuild_gives_the_marts_the_incremental_runs_built(db):
    conn, _, _, incremental = db
    for schema in ("marts", "core"):
        conn.execute(f"drop schema {schema} cascade")
    build()
    for name, key in MARTS.items():
        assert table(conn, name, key) == incremental[name], name


def test_a_new_basket_takes_over_on_its_first_day_and_carries_the_index_on(db):
    conn, *_ = db
    # Monthly renewal from D5: its basket is chosen from the month before it, which holds D1 to D4.
    build("price_index_basket+", index_renewal_start=D5.isoformat())
    try:
        baskets: dict[date, dict[str, tuple[Decimal, Decimal]]] = {}
        for start, segment, weight, price in conn.execute(
            "select basket_start, segment_id, weight, ref_price_tl from marts.price_index_basket"
        ).fetchall():
            baskets.setdefault(start, {})[segment] = (weight, price)
        assert set(baskets) == {D3, D5}
        # weights: the offers of D1 to D4 (7, 4 and 5 of 16) instead of those of the base period D3 to D4 (3, 2, 3)
        assert {segment: weight for segment, (weight, _) in baskets[D5].items()} == {
            "iPhone 13 128 GB · Mükemmel": Decimal("0.4375"),
            "iPhone 13 256 GB · Mükemmel": Decimal("0.25"),
            "iPhone 13 128 GB · İyi": Decimal("0.3125"),
        }
        medians = dict(
            ((day, segment), price)
            for day, segment, price in conn.execute(
                "select snapshot_date, segment_id, median_price_tl from marts.daily_segment_prices"
            ).fetchall()
        )

        def level(start: date, day: date) -> Decimal:
            return sum(weight * medians[day, segment] / price for segment, (weight, price) in baskets[start].items())

        index = dict(conn.execute("select snapshot_date, index_tl from marts.price_index").fetchall())
        assert set(index) == {D3, D4, D5, D6}
        for day in (D3, D4):  # the base basket, as before
            assert abs(index[day] - 100 * level(D3, day)) < Decimal("0.01"), day
        for day in (D5, D6):  # the new basket, linked on D5 to D4 measured with it
            expected = index[D4] * level(D5, day) / level(D5, D4)
            assert abs(index[day] - expected) < Decimal("0.01"), (day, index[day], expected)
        # carrying on with the base basket would have given another figure
        assert abs(index[D5] - index[D4] * level(D3, D5) / level(D3, D4)) > Decimal("0.01")
    finally:
        build("price_index_basket+")  # the module's single basket again
    assert conn.execute("select count(distinct basket_start) from marts.price_index_basket").fetchone() == (1,)


def test_after_a_retention_cut_staging_carries_payloads_from_the_anchors(db):
    conn, *_ = db
    # The retention step's cut at Monday D3, as price_radar.archive.retention deletes it (its archive checks are tested
    # in tests/test_retention.py): A keeps its payload row of D1, B the one of D2, C and D those of D1.
    cuts = retention.Database(conn)
    starts = {"detail_days": D3, "rejected_days": D3, "score_days": D3, "ops_days": D1}
    rules = {rule.table: rule for rule in retention.RULES}
    for name in ("raw.offer_snapshots", "core.fct_offer_daily"):
        cuts.delete(cuts.cut(rules[name], 90, starts), starts)
    anchors = conn.execute("select offer_key, snapshot_date from raw.offer_snapshots where snapshot_date < %s", (D3,))
    assert sorted(anchors.fetchall()) == [(A, D1), (B, D2), (C, D1), (D, D1)]
    cuts.record(
        [WeekCheck("raw.offer_snapshots", "getmobil", IsoWeek.of(D1), 7, None)], {"raw.offer_snapshots": D3}, "t"
    )
    build()  # its tests pass: the fact holds no day before D3, so it still matches raw day by day
    rows = conn.execute(
        "select snapshot_date, payload_date, seller_is_platform, seller_score from staging.stg_offer_snapshots"
        " where offer_key = %s order by 1",
        (A,),
    ).fetchall()
    assert rows == [(day, D1, True, Decimal("9.1")) for day in (D3, D4, D5, D6)]
    assert conn.execute("select min(snapshot_date) from staging.stg_offer_snapshots").fetchone() == (D3,)
    assert conn.execute("select min(snapshot_date) from core.fct_offer_daily").fetchone() == (D3,)
    assert conn.execute("select min(first_seen) from core.dim_seller").fetchone() == (D3,)
