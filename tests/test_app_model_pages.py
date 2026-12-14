"""The Deal Radar, Valuation and Model Health pages of the Streamlit app with synthetic marts (plan 13)."""

import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

pytest.importorskip("streamlit", reason="the app dependency group is not installed")
from streamlit.testing.v1 import AppTest  # noqa: E402

APP = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP))
import common  # noqa: E402
import deals  # noqa: E402
import health  # noqa: E402
import valuation  # noqa: E402

DAY = date(2026, 12, 7)
EXPLANATION = {
    "base_usd": 1130.0,
    "base_tl": 48000,
    "effects": [
        {"feature": "age_years", "label": "1.2 years old", "pct": 35.0},
        {"feature": "series", "label": "Pro Max series", "pct": 12.0},
        {"feature": "condition_raw", "label": "condition İyi", "pct": -8.0},
    ],
}


def deal_frames():
    rows = pd.DataFrame(
        [
            # model, generation, storage, condition, price, expected, low 95, high 95, thin
            ("iPhone 16 Pro Max", 16, 256, "İyi", 60000.0, 80000.0, 66000.0, 92000.0, False),
            ("iPhone 13", 13, 128, "Mükemmel", 20000.0, 22500.0, 20500.0, 25000.0, True),
            ("iPhone 15", 15, 1024, "Premium+", 40000.0, 50000.0, 43000.0, 56000.0, False),
        ],
        columns=[
            "model",
            "generation",
            "storage_gb",
            "condition_raw",
            "price_tl",
            "expected_price_tl",
            "low_95_tl",
            "high_95_tl",
            "thin_segment",
        ],
    )
    rows["deal_score"] = (rows["expected_price_tl"] - rows["price_tl"]) / rows["expected_price_tl"]
    rows["snapshot_date"], rows["series"], rows["model_version"] = DAY, "Pro Max", "20261203-092828"
    rows["explanation"] = [EXPLANATION, None, EXPLANATION]
    rows["offer_url"] = [f"https://getmobil.com/satin-al/x-{n}/?merchantId={n}" for n in range(3)]
    rows["fetched_at"] = datetime(2026, 12, 7, 9, 30, tzinfo=UTC)
    day = pd.DataFrame({"snapshot_date": [DAY], "offers_scored": [1850], "deals": [3], "thin_deals": [1]})
    return {"deals": rows, "day": day}


def valuation_frames():
    grid = pd.DataFrame(
        [
            ("iPhone 13|128", "Mükemmel", "iPhone 13", 128, 13, 30000.0, 27000.0, 33000.0, 40),
            ("iPhone 13|128", "İyi", "iPhone 13", 128, 13, 27500.0, 25000.0, 30000.0, 12),
            ("iPhone 13|256", "Mükemmel", "iPhone 13", 256, 13, 33000.0, 30000.0, 36000.0, 3),
            ("iPhone 16 Pro|256", "Premium+", "iPhone 16 Pro", 256, 16, 70000.0, 64000.0, 76000.0, 25),
        ],
        columns=[
            "device_id",
            "condition_raw",
            "model",
            "storage_gb",
            "generation",
            "expected_price_tl",
            "low_80_tl",
            "high_80_tl",
            "offers_30d",
        ],
    )
    grid["snapshot_date"], grid["series"], grid["color"], grid["sim_type"] = DAY, "standart", "Mavi", "physical"
    grid["model_version"], grid["usd_try"], grid["explanation"] = "20261203-092828", 42.5, [EXPLANATION] * 4
    coverage = pd.DataFrame(
        {"snapshot_date": [DAY - timedelta(days=1), DAY], "new_pairs": [100, 300], "coverage_80_pct": [70.0, 78.0]}
    )
    return {"grid": grid, "coverage": coverage}


def health_frames():
    versions = pd.DataFrame(
        {
            "version": ["20261203-092828", "20261207-205841"],
            "trained_at": [datetime(2026, 12, 3, 9, 28, tzinfo=UTC), datetime(2026, 12, 7, 20, 58, tzinfo=UTC)],
            "train_start": [date(2026, 10, 12)] * 2,
            "train_end": [date(2026, 11, 26), date(2026, 11, 30)],
            "test_start": [date(2026, 11, 27), date(2026, 12, 1)],
            "test_end": [date(2026, 12, 3), date(2026, 12, 7)],
            "train_pairs": [11641, 12576],
            "test_pairs": [1540, 1556],
            "mape_pct": [6.4, 6.94],
            "bias_pct": [0.7, 1.4],
            "coverage_80_pct": [70.1, 74.5],
            "coverage_95_pct": [92.3, 94.2],
            "champion_mape_pct": [None, 6.99],
            "champion_coverage_95_pct": [None, 91.8],
            "decision": ["promoted", "kept"],
            "reason": ["the first model", "not 2% better"],
            "champion": [True, False],
            "promoted_at": [datetime(2026, 12, 3, 9, 30, tzinfo=UTC), None],
        }
    )
    days = [DAY - timedelta(days=n) for n in range(9, -1, -1)]
    monitoring = pd.DataFrame(
        {
            "snapshot_date": days,
            "model_version": "20261203-092828",
            "offers_scored": 1850,
            "deals": [16, 12, 14, 20, 18, 15, 17, 19, 21, 16],
            "thin_deals": 2,
            "new_pairs": 250,
            "mape_pct": [7.2, 6.8, 7.0, 7.1, 6.9, 7.3, 7.0, 6.6, 7.4, 7.0],
            "bias_pct": 1.5,
            "coverage_80_pct": 72.0,
            "coverage_95_pct": 93.0,
        }
    )
    drift = pd.DataFrame(
        {
            "week_end": [DAY] * 2,
            "week_start": [DAY - timedelta(days=6)] * 2,
            "column_name": ["price_usd", "storage_gb"],
            "psi": [0.039, 0.002],
            "status": ["stable", "stable"],
            "largest_change": ["1,532–1,835: 10.0% → 13.4%", "2048: 0.5% → 0.3%"],
            "current_rows": [1556] * 2,
            "reference_rows": [6389] * 2,
        }
    )
    return {"versions": versions, "monitoring": monitoring, "drift": drift}


def precision_frame():
    return pd.DataFrame(
        {
            "list_end": [DAY],
            "list_start": [DAY - timedelta(days=6)],
            "listed": [20],
            "labeled": [20],
            "real_deals": [13],
            "not_deals": [5],
            "unsure": [2],
            "listings_gone": [1],
            "deal_precision": [0.722],
            "parse_errors": [0],
            "defects": [2],
            "low_battery": [0],
            "stale_expected": [3],
            "other_reasons": [0],
            "model_versions": ["20261207-081658"],
        }
    )


def page(module_name: str) -> AppTest:
    return AppTest.from_string(f"import {module_name}\n{module_name}.render()", default_timeout=60)


# -- shared -------------------------------------------------------------------------------------------------------


def test_models_go_from_the_oldest_generation_and_conditions_in_label_order():
    frame = deal_frames()["deals"]
    assert common.models_in_order(frame) == ["iPhone 13", "iPhone 15", "iPhone 16 Pro Max"]
    assert common.conditions_in_order(pd.Series(["İyi", "Yeni", "Premium+", "Mükemmel"])) == [
        "Premium+",
        "Mükemmel",
        "İyi",
        "Yeni",
    ]
    assert common.storage_name(1024) == "1 TB" and common.storage_name(256) == "256 GB"
    assert common.effects(EXPLANATION, top=2)["label"].tolist() == ["1.2 years old", "Pro Max series"]
    assert common.effects(None).empty


# -- deal radar ---------------------------------------------------------------------------------------------------


def test_deals_are_ordered_by_discount_and_filtered():
    rows = deals.ordered(deal_frames()["deals"])
    assert rows["model"].tolist() == ["iPhone 16 Pro Max", "iPhone 15", "iPhone 13"]
    assert deals.filtered(rows, min_discount=0.15)["model"].tolist() == ["iPhone 16 Pro Max", "iPhone 15"]
    assert deals.filtered(rows, hide_thin=True)["model"].tolist() == ["iPhone 16 Pro Max", "iPhone 15"]
    assert deals.filtered(rows, storages=[1024], conditions=["Premium+"])["model"].tolist() == ["iPhone 15"]
    assert deals.filtered(rows, models=["iPhone 13"])["model"].tolist() == ["iPhone 13"]


def test_the_deal_table_shows_no_seller_and_reads_in_turkey_time():
    shown = deals.table(deals.ordered(deal_frames()["deals"]))
    assert "seller" not in " ".join(shown.columns).lower()
    assert shown.loc[0, "Storage"] == "256 GB" and shown.loc[1, "Storage"] == "1 TB"
    assert shown.loc[2, "Note"] == deals.FEW_OFFERS and shown.loc[0, "Note"] == ""
    assert shown.loc[0, "Read at"] == pd.Timestamp("2026-12-07 12:30")  # 09:30 UTC
    assert shown.loc[0, "95% range (TL)"] == "66,000 – 92,000"


def test_the_deal_radar_page(monkeypatch):
    monkeypatch.setattr(deals, "load_deals", deal_frames)
    app = page("deals").run()
    assert not app.exception
    assert [m.label for m in app.metric] == ["Deals", "Offers scored", "Median discount"]
    assert app.metric[0].value == "3"
    assert len(app.dataframe) == 1 and len(app.dataframe[0].value) == 3
    assert "Scoring of 07.12.2026" in " ".join(c.value for c in app.caption)
    assert len(app.get("vega_lite_chart")) == 1  # the explanation of the first deal
    app.slider[0].set_value(15).run()
    assert len(app.dataframe[0].value) == 2


def test_the_deal_radar_without_deals_or_data(monkeypatch):
    def empty():
        frames = deal_frames()
        return {"deals": frames["deals"].iloc[:0], "day": frames["day"]}

    monkeypatch.setattr(deals, "load_deals", empty)
    app = page("deals").run()
    assert not app.exception and "No offer is priced low enough" in app.info[0].value

    def unavailable():
        raise common.DataUnavailable("RADAR_READER_URL is not set")

    monkeypatch.setattr(deals, "load_deals", unavailable)
    app = page("deals").run()
    assert "cannot be read right now (RADAR_READER_URL is not set)" in app.error[0].value


# -- valuation ----------------------------------------------------------------------------------------------------


def test_the_measured_coverage_weighs_the_days_by_their_new_prices():
    share, pairs = valuation.measured_coverage(valuation_frames()["coverage"])
    assert pairs == 400 and share == pytest.approx((70 * 100 + 78 * 300) / 400)
    assert valuation.measured_coverage(valuation_frames()["coverage"].iloc[:0]) is None


def test_the_valuation_page(monkeypatch):
    monkeypatch.setattr(valuation, "load_valuations", valuation_frames)
    app = page("valuation").run()
    assert not app.exception and not app.metric  # nothing until a model is chosen
    app.selectbox[0].select("iPhone 13").run()
    assert [s.options for s in app.selectbox[1:]] == [["128 GB", "256 GB"], ["Mükemmel", "İyi"]]
    assert [m.value for m in app.metric] == ["30,000 TL", "27,000 – 33,000 TL", "40"]
    captions = " ".join(c.value for c in app.caption)
    assert "colour Mavi, physical SIM" in captions and "76% of 400 newly listed prices" in captions
    app.selectbox[1].select("256 GB").run()
    assert app.metric[0].value == "33,000 TL" and "Few offers" in app.warning[0].value
    assert len(app.get("vega_lite_chart")) == 1


# -- model health -------------------------------------------------------------------------------------------------


def test_the_champion_the_fresh_error_and_the_trainings():
    frames = health_frames()
    assert health.champion(frames["versions"])["version"] == "20261203-092828"
    assert health.fresh_error(frames["monitoring"]) == pytest.approx(sum([7.1, 6.9, 7.3, 7.0, 6.6, 7.4, 7.0]) / 7)
    shown = health.trainings(frames["versions"])
    assert shown.loc[0, "Decision"] == "kept" and shown.loc[0, "Test week"] == "01.12–07.12"
    assert health.drift_table(frames["drift"])["Column"].tolist() == ["price (USD)", "storage"]


def test_the_model_health_page(monkeypatch):
    monkeypatch.setattr(health, "load_health", health_frames)
    monkeypatch.setattr(health, "load_precision", lambda: precision_frame().iloc[:0])
    app = page("health").run()
    assert not app.exception
    assert [m.label for m in app.metric] == ["Model in production", "Test MAPE", "MAPE, last 7 days", "Deals today"]
    assert app.metric[0].value == "20261203-092828" and app.metric[3].value == "16"
    assert len(app.get("vega_lite_chart")) == 2 and len(app.dataframe) == 2
    assert "No hand-checked week yet" in app.info[0].value


def test_the_precision_of_the_hand_checked_weeks():
    shown = health.precision_table(precision_frame())
    assert shown.loc[0, "Week"] == f"{DAY - timedelta(days=6):%d.%m}–{DAY:%d.%m.%Y}"
    assert (shown.loc[0, "Checked"], shown.loc[0, "Real deals"], shown.loc[0, "Precision"]) == (20, 13, "72%")
    assert shown.loc[0, "Why not a deal"] == "expected price above the market 3, defect or missing part 2"
    undecided = health.precision_table(
        precision_frame().assign(deal_precision=float("nan"), defects=0, stale_expected=0)
    )
    assert (undecided.loc[0, "Precision"], undecided.loc[0, "Why not a deal"]) == ("–", "–")


def test_the_model_health_page_with_a_checked_week_and_without_the_view(monkeypatch):
    monkeypatch.setattr(health, "load_health", health_frames)
    monkeypatch.setattr(health, "load_precision", precision_frame)
    app = page("health").run()
    assert not app.exception and len(app.dataframe) == 3

    def missing():
        raise health.DataUnavailable("UndefinedTable")

    monkeypatch.setattr(health, "load_precision", missing)  # before the transform has built the view
    app = page("health").run()
    assert not app.exception and len(app.dataframe) == 2 and "No hand-checked week yet" in app.info[0].value


def test_the_model_health_page_before_any_model(monkeypatch):
    def none():
        frames = health_frames()
        return {name: frame.iloc[:0] for name, frame in frames.items()}

    monkeypatch.setattr(health, "load_health", none)
    app = page("health").run()
    assert not app.exception and "No model in production yet" in app.info[0].value


def test_the_app_lists_the_four_pages(monkeypatch):
    import market
    from test_app import frames

    monkeypatch.setattr(market, "load_marts", frames)
    app = AppTest.from_file(str(APP / "streamlit_app.py"), default_timeout=60).run()
    assert not app.exception
    source = (APP / "streamlit_app.py").read_text(encoding="utf-8")
    for title in ("Market", "Deal radar", "Valuation", "Model health"):
        assert f'title="{title}"' in source
