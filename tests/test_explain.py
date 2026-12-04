"""SHAP explanations of M2-ns (plan 11.9)."""

from __future__ import annotations

import pytest

pd = pytest.importorskip("pandas", reason="the model dependency group is not installed")
pytest.importorskip("matplotlib", reason="the report dependency group is not installed")
import numpy as np  # noqa: E402
from test_model import market  # noqa: E402

from price_radar.model import dataset, explain  # noqa: E402
from price_radar.model.models import NUMERIC, Boosted  # noqa: E402

FEATURES = (*NUMERIC, "series", "condition_raw", "sim_type")  # the colour is left out


@pytest.fixture(scope="module")
def pairs() -> pd.DataFrame:
    return dataset.offer_price_pairs(market(days=28))


@pytest.fixture(scope="module")
def model(pairs) -> Boosted:
    return Boosted().fit(pairs, pairs["first_seen"].max())


def test_the_values_add_up_to_the_prediction(pairs, model):
    contrib = explain.contributions(model, pairs)

    assert list(contrib.columns) == [*FEATURES, explain.BASE]
    assert np.allclose(contrib.sum(axis=1), model.predict(pairs))
    assert contrib[explain.BASE].nunique() == 1  # one base value: the model's mean prediction


def test_the_base_price_times_the_effects_is_the_expected_price(pairs, model):
    rows = pairs.head(5)
    expected = np.exp(model.predict(rows))

    for item, price in zip(explain.explanations(model, rows), expected, strict=True):
        product = item["base_usd"] * np.prod([1 + e["pct"] / 100 for e in item["effects"]])
        assert product == pytest.approx(price, rel=0.005)  # effects are rounded to 0.1%
        sizes = [abs(e["pct"]) for e in item["effects"]]
        assert sizes == sorted(sizes, reverse=True)
        assert {e["feature"] for e in item["effects"]} == set(FEATURES)


def test_the_effects_follow_the_market(pairs, model):
    """The synthetic market prices Premium+ 4% above Mükemmel and İyi 8% below, and more storage higher."""
    result = explain.summary(model, pairs)
    by = result.values.set_index(["feature", "value"])["mean_pct"]

    assert by["condition_raw", "Premium+"] > by["condition_raw", "Mükemmel"] > by["condition_raw", "İyi"]
    assert by["storage_gb", 256] > 0 > by["storage_gb", 128]
    assert list(result.features["mean_abs_pct"]) == sorted(result.features["mean_abs_pct"], reverse=True)
    assert set(result.features["feature"]) == set(FEATURES)
    assert set(result.groups["group"]) == set(explain.GROUPS)
    assert set(result.metrics()) == {f"shap_{f}" for f in FEATURES}
    assert result.pairs == len(pairs) and result.base_usd > 0


def test_labels_and_reasons():
    assert explain.label("storage_gb", 256) == "256 GB"
    assert explain.label("series", "standart") == "standard series"
    assert explain.label("series", "Pro Max") == "Pro Max series"
    assert explain.label("sim_type", "esim") == "eSIM only"
    assert explain.label("us_launch_price_usd", 1199.0) == "US launch price $1,199"
    assert explain.label("color", np.nan) == "colour unknown"
    item = {
        "effects": [
            {"label": "Pro Max series", "pct": 22.4},
            {"label": "256 GB", "pct": 8.0},
            {"label": "condition İyi", "pct": -6.2},
            {"label": "colour Mavi", "pct": 0.3},
        ]
    }
    assert explain.reasons(item) == "Pro Max series +22%, 256 GB +8%, condition İyi -6%"


def test_the_report_and_the_chart_show_means_only(pairs, model):
    result = explain.summary(model, pairs)
    text = explain.markdown(result)

    assert text.startswith("### What drives the expected price (SHAP)")
    assert "| age |" in text and "**By condition**" in text and "Premium+" in text
    assert "seller" not in text.lower() and "getmobil:" not in text
    assert explain.chart(result).startswith(b"\x89PNG")


def test_the_command_explains_the_last_week(pairs):
    week = explain.last_week(pairs)
    end = pairs["last_seen"].max()

    assert not week["outlier"].any()
    assert week["first_seen"].min() > end - pd.Timedelta(days=7) and week["first_seen"].max() <= end
    assert len(week) == int(((pairs["first_seen"] > end - pd.Timedelta(days=7)) & ~pairs["outlier"]).sum())


def test_the_command_needs_the_database_and_the_token(monkeypatch, capsys):
    monkeypatch.setattr("price_radar.config.database_url", lambda: None)

    assert explain.main([]) == 2
    assert "NEON_DATABASE_URL" in capsys.readouterr().out
