"""The production model's week (training, comparison, promotion) and the nightly scoring (plan 11.7, 12.1-12.4)."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime

import pytest

pd = pytest.importorskip("pandas", reason="the model dependency group is not installed")
import numpy as np  # noqa: E402
from helpers import fresh_database  # noqa: E402
from test_model import market  # noqa: E402

from price_radar.model import dataset, production, score  # noqa: E402
from price_radar.model.backtest import IntervalSettings  # noqa: E402

RULE = IntervalSettings()
NOW = datetime(2026, 11, 9, 7, 37, tzinfo=UTC)
TEST_URL = os.environ.get("RADAR_TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not TEST_URL, reason="RADAR_TEST_DATABASE_URL is not set")


@pytest.fixture(scope="module")
def daily() -> pd.DataFrame:
    return market(days=28)


@pytest.fixture(scope="module")
def pairs(daily) -> pd.DataFrame:
    return dataset.offer_price_pairs(daily)


@pytest.fixture(scope="module")
def trained(pairs):
    return production.train(pairs, RULE, now=NOW)


class MemoryStore:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    def ensure_private(self):
        pass

    def put(self, path, body):
        self.files[path] = body

    def get(self, path):
        return self.files[path]


class MemoryVersions:
    """ml.model_versions as a list."""

    def __init__(self) -> None:
        self.rows: list[dict] = []

    def champion(self):
        found = [r for r in self.rows if r["champion"]]
        return (found[0]["version"], found[0]["path"], found[0]["file_sha256"]) if found else None

    def record(self, row, promote):
        if promote:
            for r in self.rows:
                r["champion"] = False
        self.rows.append({**row, "champion": promote})


class RecordingTracker:
    def __init__(self) -> None:
        self.calls = []

    def record(self, bundle, body, params, metrics, promote, files):
        self.calls.append((bundle.version, params, metrics, promote, files))
        return f"run-{len(self.calls)}"


def test_a_bundle_survives_its_json_file(trained):
    bundle, test = trained
    again = production.Bundle.from_json(bundle.to_json())
    assert again.version == bundle.version and set(again.intervals) == {0.80, 0.95}
    pd.testing.assert_frame_equal(again.predict(test), bundle.predict(test))
    assert b"seller_id" not in bundle.to_json()  # M2-ns knows no seller (K16)
    with pytest.raises(production.ProductionError, match="format"):
        production.Bundle.from_json(json.dumps({"format": 9}).encode())


def test_the_challenger_trains_before_the_test_week_and_is_scored_on_its_new_pairs(trained):
    bundle, test = trained
    assert bundle.train_end < bundle.test_start <= test["first_seen"].min().date()
    assert (bundle.test_end - bundle.test_start).days == 6
    metrics = production.evaluate(bundle, test, RULE)
    assert metrics["pairs"] == len(test) and metrics["mape_pct"] < 10
    assert {"coverage_80_pct", "coverage_95_pct", "width_95_pct", "deals", "bias_pct"} <= set(metrics)


def test_the_promotion_rule():
    covered = {"mape_pct": 6.0, "coverage_95_pct": 95.0}
    first = production.decide(covered, None, 0.02)
    assert (first.promote, first.kind) == (True, "first")
    better = production.decide(covered, {"mape_pct": 6.2}, 0.02)  # 6.0 <= 6.2 * 0.98 = 6.076
    assert (better.promote, better.kind) == (True, "promoted")
    close = production.decide(covered, {"mape_pct": 6.1}, 0.02)
    assert (close.promote, close.kind) == (False, "kept") and "not 2% better" in close.reason
    uncovered = production.decide({"mape_pct": 5.0, "coverage_95_pct": 89.0}, {"mape_pct": 6.2}, 0.02)
    assert not uncovered.promote and "outside 92-97%" in uncovered.reason


def test_a_champion_whose_interval_left_its_band_gives_way_to_an_as_accurate_challenger():
    # 7.12.2026: the challenger was not 2% better, but the champion's 95% interval covered 91.8% of the new pairs.
    challenger = {"mape_pct": 6.94, "coverage_95_pct": 94.2}
    champion = {"mape_pct": 6.99, "coverage_95_pct": 91.8}
    decision = production.decide(challenger, champion, 0.02)
    assert (decision.promote, decision.kind) == (True, "promoted")
    assert "the champion's 91.8% is outside 92-97%" in decision.reason
    # Not when the challenger is less accurate, not when its own interval is out, not when the champion's is in.
    assert not production.decide({**challenger, "mape_pct": 7.1}, champion, 0.02).promote
    assert not production.decide({**challenger, "coverage_95_pct": 97.5}, champion, 0.02).promote
    assert not production.decide(challenger, {**champion, "coverage_95_pct": 93.0}, 0.02).promote
    assert not production.decide(challenger, {"mape_pct": 6.99}, 0.02).promote  # no coverage recorded


def test_the_first_model_becomes_champion_and_an_equal_one_does_not_replace_it(pairs):
    store, versions, tracker = MemoryStore(), MemoryVersions(), RecordingTracker()
    first = production.week(pairs, versions, store, tracker, rule=RULE, min_improvement=0.02, now=NOW, run_id="r1")
    assert first.decision.kind == "first" and versions.champion()[0] == first.bundle.version
    row = versions.rows[0]
    assert row["file_sha256"] == hashlib.sha256(store.files[row["path"]]).hexdigest()
    assert row["mlflow_run_id"] == "run-1" and json.loads(row["metrics"])["pairs"] == first.metrics["pairs"]
    assert tracker.calls[0][3] is True and "m2_mape_pct" in tracker.calls[0][2]
    assert "shap_age_years" in tracker.calls[0][2] and first.explanation.pairs == first.metrics["pairs"]
    files = tracker.calls[0][4]
    assert files["shap/importance.png"][1:4] == b"PNG" and b"seller" not in files["shap/summary.md"].lower()
    # a week later on the same data: the same model, not 2% better
    later = datetime(2026, 11, 9, 8, 0, tzinfo=UTC)
    second = production.week(pairs, versions, store, tracker, rule=RULE, min_improvement=0.02, now=later)
    assert second.decision.kind == "kept" and second.champion_version == first.bundle.version
    assert versions.champion()[0] == first.bundle.version and len(versions.rows) == 2
    assert second.champion_metrics["mape_pct"] == pytest.approx(second.metrics["mape_pct"])
    page = production.markdown(second)
    assert "Decision: kept" in page and "seller_id" not in page and "offer_key" not in page
    assert "What drives the challenger's prices (SHAP)" in page


def test_a_champion_file_that_is_not_the_recorded_one_is_refused(pairs):
    store, versions = MemoryStore(), MemoryVersions()
    production.week(pairs, versions, store, production.NoTracker(), rule=RULE, min_improvement=0.02, now=NOW)
    _, path, _ = versions.champion()
    store.files[path] = store.files[path] + b" "
    with pytest.raises(production.ProductionError, match="not the one recorded"):
        production.load_champion(versions, store)


def test_the_nightly_scoring_prices_every_offer_of_the_day(daily, trained):
    bundle, _ = trained
    day = daily["snapshot_date"].max()
    scored = score.score_day(daily, day, bundle, RULE)
    today = daily[daily["snapshot_date"] == day]
    assert len(scored.scores) == len(today) and set(scored.scores["model_version"]) == {bundle.version}
    s = scored.scores
    assert (s["low_95_tl"] <= s["low_80_tl"]).all() and (s["low_80_tl"] <= s["high_80_tl"]).all()
    assert np.allclose(s["deal_score"], (s["expected_price_tl"] - s["price_tl"]) / s["expected_price_tl"], atol=1e-4)
    deals = s["is_deal"]
    assert ((s.loc[deals, "price_tl"] < s.loc[deals, "low_95_tl"]) & (s.loc[deals, "deal_score"] >= 0.08)).all()
    assert scored.fresh["pairs"] >= 0
    with pytest.raises(score.ScoreError, match="no in-stock offers"):
        score.score_day(daily, day + pd.Timedelta(days=5), bundle, RULE)


def test_a_cut_price_is_a_deal_and_the_message_names_no_seller(daily, trained):
    bundle, _ = trained
    day = daily["snapshot_date"].max()
    cut = daily.copy()
    target = cut.index[cut["snapshot_date"] == day][0]
    cut.loc[target, "price_tl"] *= 0.7
    scored = score.score_day(cut, day, bundle, RULE)
    key = cut.loc[target, "offer_key"]
    assert scored.scores.set_index("offer_key").loc[key, "is_deal"]
    s = scored.scores
    assert s.loc[~s["is_deal"], "explanation"].isna().all()  # deals only
    item = json.loads(s.set_index("offer_key").loc[key, "explanation"])
    assert item["base_tl"] > 0 and len(item["effects"]) == 7 and "seller" not in json.dumps(item).lower()
    text = score.message(scored)
    assert "Top deals:" in text and "below" in text
    assert key not in text and "seller" not in text.lower()


def test_every_device_and_condition_on_sale_is_valued_as_a_typical_offer(daily, trained):
    bundle, _ = trained
    day = daily["snapshot_date"].max()
    scored = score.score_day(daily, day, bundle, RULE)
    grid = scored.valuations
    assert list(grid.columns) == list(score.VALUATION_COLUMNS)
    on_sale = daily.groupby(["device_id", "condition_raw"]).ngroups
    assert len(grid) == on_sale == 12  # 4 devices x 3 conditions
    assert not grid.duplicated(["device_id", "condition_raw"]).any()
    assert set(grid["snapshot_date"]) == {day.date()} and set(grid["model_version"]) == {bundle.version}
    assert (grid["low_80_tl"] <= grid["expected_price_tl"]).all()
    assert (grid["expected_price_tl"] <= grid["high_80_tl"]).all()
    assert (grid["offers_30d"] == 4).all()  # four sellers in each segment
    assert set(grid["color"]) == {"Mavi"} and set(grid["sim_type"]) == {"physical"}
    item = json.loads(grid["explanation"].iloc[0])
    assert item["base_tl"] > 0 and len(item["effects"]) == 7
    # The same phone in a better condition is valued higher; Premium+ above Mükemmel above İyi.
    iphone = grid[grid["device_id"] == "iPhone 13|128"].set_index("condition_raw")["expected_price_tl"]
    assert iphone["Premium+"] > iphone["Mükemmel"] > iphone["İyi"]
    assert "12 devices and conditions valued" in score.markdown(scored)


def test_the_most_common_value_breaks_a_tie_in_sort_order():
    assert score.most_common(pd.Series(["Siyah", "Mavi", "Siyah", "Mavi", None])) == "Mavi"
    assert score.most_common(pd.Series(["esim", "physical", "physical"])) == "physical"
    assert score.most_common(pd.Series([None, None], dtype="string")) is None


def test_the_fresh_error_and_a_jump_in_deals_are_problems(daily, trained):
    bundle, _ = trained
    scored = score.score_day(daily, daily["snapshot_date"].max(), bundle, RULE)
    scored.fresh = {"pairs": 20.0, "mape_pct": 12.0}
    days = pd.date_range(end=pd.Timestamp(scored.day) - pd.Timedelta(days=1), periods=14).date
    history = pd.DataFrame({"snapshot_date": days, "mape_pct": 11.0, "new_pairs": 20, "deals": 2})
    problems = score.checks(scored, history, champion_mape=7.0)
    assert len(problems) == 1 and "above 1.5× the champion's test MAPE (7.0%)" in problems[0]
    assert score.checks(scored, history, champion_mape=9.0) == []
    many = scored.scores.copy()
    many.loc[many.index[:15], "is_deal"] = True
    scored.scores = many
    assert any("deals today against a median of 2" in p for p in score.checks(scored, history, champion_mape=9.0))


@needs_db
def test_versions_and_scores_in_the_database(pairs, daily):
    with fresh_database(TEST_URL, "radar_production_test") as conn:
        store = MemoryStore()
        versions = production.Versions(conn)
        assert versions.champion() is None
        first = production.week(pairs, versions, store, production.NoTracker(), rule=RULE, min_improvement=0.0, now=NOW)
        later = datetime(2026, 11, 9, 8, 0, tzinfo=UTC)
        production.week(pairs, versions, store, production.NoTracker(), rule=RULE, min_improvement=-1.0, now=later)
        champions = conn.execute("select version from ml.model_versions where champion").fetchall()
        assert len(champions) == 1 and champions[0][0] != first.bundle.version  # promoted: the flag moved
        bundle = production.load_champion(versions, store)
        scored = score.score_day(daily, daily["snapshot_date"].max(), bundle, RULE)
        score.write(conn, scored)
        score.write(conn, scored)  # the day's rows are replaced, not doubled
        assert conn.execute("select count(*) from ml.offer_scores").fetchone()[0] == len(scored.scores)
        explained = conn.execute("select count(explanation) from ml.offer_scores").fetchone()[0]
        assert explained == int(scored.scores["is_deal"].sum())
        assert conn.execute("select count(*) from ops.model_monitoring").fetchone()[0] == 1
        assert conn.execute("select count(*) from ml.valuations").fetchone()[0] == len(scored.valuations)
        valued = conn.execute("select explanation from ml.valuations limit 1").fetchone()[0]
        assert valued["base_tl"] > 0
        metrics = conn.execute("select metrics from ml.model_versions where champion").fetchone()[0]
        assert score.champion_mape(conn) == pytest.approx(metrics["mape_pct"])
        assert len(score.history(conn)) == 1
