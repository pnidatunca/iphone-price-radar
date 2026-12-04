"""The weekly drift report (plan 12.4, K18)."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime

import pytest

pd = pytest.importorskip("pandas", reason="the model dependency group is not installed")
import numpy as np  # noqa: E402
from helpers import fresh_database  # noqa: E402
from test_model import market  # noqa: E402

from price_radar.model import dataset, drift, production  # noqa: E402

TEST_URL = os.environ.get("RADAR_TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not TEST_URL, reason="RADAR_TEST_DATABASE_URL is not set")


@pytest.fixture(scope="module")
def pairs() -> pd.DataFrame:
    return dataset.offer_price_pairs(market(days=35))


def doubled_launch_price(rows: pd.DataFrame) -> np.ndarray:
    return rows["us_launch_price_usd"].to_numpy(dtype="float64") * 2.0


def test_the_psi_of_a_known_shift():
    result = drift.column_drift("x", pd.Series(["a"] * 50 + ["b"] * 50), pd.Series(["a"] * 90 + ["b"] * 10))

    assert result.psi == pytest.approx(0.4 * np.log(1.8) + 0.4 * np.log(5))
    assert (result.method, result.status, result.largest) == ("values", "drift", "b")
    assert (result.reference_share, result.current_share) == (0.5, 0.1)


def test_the_same_distribution_is_stable_and_a_shifted_one_drifts():
    rng = np.random.default_rng(3)
    reference = pd.Series(rng.normal(0, 1, 5000))
    same = drift.column_drift("x", reference, pd.Series(rng.normal(0, 1, 2000)))
    shifted = drift.column_drift("x", reference, pd.Series(rng.normal(1, 1, 2000)))

    assert same.method == "deciles" and same.status == "stable"
    assert shifted.status == "drift" and shifted.largest.startswith("≥")  # the top decile grew most


def test_a_value_new_this_week_raises_the_psi_without_making_it_infinite():
    result = drift.column_drift("series", pd.Series(["Pro"] * 100), pd.Series(["Pro"] * 90 + ["Air"] * 10))

    assert np.isfinite(result.psi) and result.status == "drift"
    assert (result.largest, result.reference_share, result.current_share) == ("Air", 0.0, 0.1)


def test_a_numeric_column_with_few_values_is_compared_value_by_value():
    result = drift.column_drift("storage_gb", pd.Series([128, 256] * 50), pd.Series([128, 256] * 50))

    assert result.method == "values" and result.psi == pytest.approx(0.0)


def test_ageing_alone_is_not_drift():
    """Ten models, one with half the offers, listed every day: their age grows by the days that pass, the mix stays."""
    released = np.repeat([0.3, 1.2, 1.6, 2.5, 3.1, 4.4, 5.6, 6.2, 7.5, 8.4], [15] * 4 + [165] + [15] * 5)
    reference = pd.Series([age + day / 365.25 for day in range(28) for age in released])
    current = pd.Series([age + day / 365.25 for day in range(28, 35) for age in released])

    deciles = drift.column_drift("other", reference, current)
    result = drift.column_drift("age_years", reference, current)
    assert deciles.status == "drift"  # why age is not cut at deciles
    assert result.method == "whole years" and result.status == "stable"
    assert result.largest.endswith("years")


def test_the_last_week_is_compared_with_the_four_before(pairs):
    sizes = []

    def predict(rows):
        sizes.append(len(rows))
        return doubled_launch_price(rows)

    result = drift.report(pairs, predict, model_version="v1", min_rows=10)

    clean = pairs[~pairs["outlier"]]
    end = pairs["last_seen"].max()
    start = end - pd.Timedelta(days=6)
    assert (result.week_end, result.week_start) == (end.date(), start.date())
    assert (result.week_start - result.reference_start).days == 28
    in_week = (clean["first_seen"] >= start) & (clean["first_seen"] <= end)
    before = (clean["first_seen"] >= start - pd.Timedelta(days=28)) & (clean["first_seen"] < start)
    assert (result.current_rows, result.reference_rows) == (int(in_week.sum()), int(before.sum()))
    assert sorted(sizes) == sorted([result.current_rows, result.reference_rows])
    assert [c.column for c in result.columns] == list(drift.COLUMNS)
    assert set(drift.mlflow_metrics(result)) == {f"psi_{c}" for c in drift.COLUMNS} | {"psi_max"}


def test_without_a_champion_or_with_too_few_pairs(pairs):
    no_champion = drift.report(pairs, None, min_rows=10)
    assert drift.PREDICTION not in [c.column for c in no_champion.columns]
    assert any("no champion" in note for note in no_champion.notes)

    too_few = drift.report(pairs, doubled_launch_price, min_rows=10**6)
    assert too_few.columns == [] and "too few pairs" in drift.headline(too_few)


def test_the_report_and_the_message_show_shares_only(pairs):
    result = drift.report(pairs, doubled_launch_price, model_version="v1", min_rows=10)
    result.columns.append(drift.ColumnDrift("series", 0.31, "values", "Air", 0.0, 0.12))

    text = drift.markdown(result)
    assert "| series | 0.310 | drift | Air: 0.0% → 12.0% |" in text
    assert "seller" not in text.lower()
    message = drift.message(result)
    assert message.startswith("[WARN]") and "drift in" in message and "- series: Air: 0.0% → 12.0%" in message
    assert "seller" not in message.lower()


@needs_db
def test_the_report_in_the_database(pairs):
    with fresh_database(TEST_URL, "radar_drift_test") as conn:
        result = drift.report(pairs, doubled_launch_price, model_version="v1", min_rows=10)
        assert drift.training_run(conn, result.week_end) is None  # no ml.model_versions yet

        drift.write(conn, result, "run-1")
        drift.write(conn, result, "run-2")  # the week's rows are replaced, not doubled
        rows = conn.execute(
            "select column_name, psi, run_id from ops.drift_reports where week_end = %s", (result.week_end,)
        ).fetchall()
        assert sorted(r[0] for r in rows) == sorted(drift.COLUMNS) and {r[2] for r in rows} == {"run-2"}

        conn.execute(production.VERSIONS_DDL)
        conn.execute(
            "insert into ml.model_versions (version, model, trained_at, train_start, train_end, test_start, test_end,"
            " train_pairs, test_pairs, metrics, decision, reason, path, file_sha256, size_bytes, mlflow_run_id)"
            " values ('v1', 'M2-ns', %s, %s, %s, %s, %s, 1, 1, %s, 'first', '', 'p', 's', 1, 'mlflow-1')",
            (
                datetime(2026, 11, 16, tzinfo=UTC),
                result.reference_start,
                result.week_start,
                result.week_start,
                result.week_end,
                json.dumps({}),
            ),
        )
        assert drift.training_run(conn, result.week_end) == "mlflow-1"
