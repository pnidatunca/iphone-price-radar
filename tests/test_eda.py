"""The exploratory analysis of the model's data (plan 11.1) and the runner of its notebook."""

from __future__ import annotations

import io
import json
import shutil
from pathlib import Path

import pytest

pd = pytest.importorskip("pandas", reason="the model dependency group is not installed")
pytest.importorskip("matplotlib", reason="the report dependency group is not installed")
import numpy as np  # noqa: E402
from test_model import market  # noqa: E402

from price_radar.analysis import eda, notebook  # noqa: E402
from price_radar.analysis.run import IDENTIFYING  # noqa: E402
from price_radar.model import dataset  # noqa: E402

NOTEBOOK = Path(__file__).parents[1] / "notebooks" / "eda.ipynb"


@pytest.fixture(scope="module")
def daily() -> pd.DataFrame:
    return market(days=40)


@pytest.fixture(scope="module")
def pairs(daily) -> pd.DataFrame:
    return dataset.offer_price_pairs(daily)


def tables(daily: pd.DataFrame, pairs: pd.DataFrame) -> dict[str, pd.DataFrame]:
    return {
        "overview": eda.overview(daily, pairs),
        "missing": eda.missing(daily),
        "supply": eda.supply(daily, pairs),
        "pair_weights": eda.pair_weights(pairs),
        "density": eda.density(pairs),
        "price_shape": eda.price_shape(pairs),
        "price_index": eda.price_index(daily),
        "depreciation": eda.depreciation(pairs),
        "depreciation_fit": eda.depreciation_fit(pairs),
        "conditions": eda.relative_prices(pairs, "condition_raw", "Mükemmel", order=eda.CONDITION_ORDER),
        "sims": eda.relative_prices(pairs, "sim_type", "physical", within=("segment_id",)),
        "storage_steps": eda.storage_steps(pairs),
        "associations": eda.associations(pairs),
        "colour_proxy": eda.colour_proxy(pairs),
        "variance_shares": eda.variance_shares(pairs),
        "price_changes": eda.price_changes(pairs),
        "change_bins": eda.change_bins(pairs),
        "new_pairs_by_week": eda.new_pairs_by_week(pairs),
    }


def test_no_table_names_a_seller_or_an_offer(daily, pairs):
    for name, table in tables(daily, pairs).items():
        shown = {str(c) for c in table.columns} | {str(n) for n in table.index.names if n}
        assert not IDENTIFYING & shown, name
        assert "getmobil:" not in table.to_string(), name
    with pytest.raises(eda.EdaError, match="seller_id"):
        eda.checked("a table", pd.DataFrame({"seller_id": ["1"], "pairs": [3]}))


def test_every_offer_day_belongs_to_one_pair(daily, pairs):
    weights = eda.pair_weights(pairs)
    assert weights["pairs"].sum() == len(pairs)
    assert weights["offer_days"].sum() == len(daily)
    assert weights["share_of_offer_days_pct"].sum() == pytest.approx(100, abs=0.2)


def test_supply_counts_new_pairs_from_the_second_day(daily, pairs):
    supply = eda.supply(daily, pairs)
    assert len(supply) == 40
    assert np.isnan(supply["new_pairs"].iloc[0])
    assert supply["new_pairs"].iloc[1:].sum() == (pairs["first_seen"] > pairs["first_seen"].min()).sum()
    assert supply["offers"].max() == 48  # 4 devices x 3 conditions x 4 sellers


def test_the_day_effects_follow_the_market_while_segments_come_and_go():
    days = pd.date_range("2026-10-12", periods=20)
    rows = []
    for number, level in enumerate((5.0, 6.0, 7.0)):
        for i, day in enumerate(days):
            if number == 2 and i < 10:  # a segment that arrives on day 10
                continue
            rows.append({"segment": f"s{number}", "day": day, "value": level + 0.01 * i})
    frame = pd.DataFrame(rows)
    effects = eda.day_effects(frame["value"], frame["segment"], frame["day"])
    assert np.allclose(effects - effects.iloc[0], 0.01 * np.arange(20), atol=1e-6)


def test_the_price_index_takes_the_rate_out_of_the_dollar_prices(daily):
    index = eda.price_index(daily)
    assert index.iloc[0].tolist() == [100.0, 100.0, 100.0]
    change = eda.monthly_change(index)
    # The synthetic lira rate rises 0.03 a day from 49; dollar prices are set once in six days and do not follow it.
    assert change["rate"] == pytest.approx(100 * (np.exp(30 * np.log(1 + 0.03 / 49)) - 1), abs=0.2)
    assert change["dollar"] < change["lira"]


def test_the_log_price_is_less_skewed(pairs):
    shape = eda.price_shape(pairs)
    assert abs(shape.loc["log of the dollar price", "skewness"]) < abs(shape.loc["price in dollars", "skewness"])


def test_depreciation_recovers_the_market_s_rate(pairs):
    fit = eda.depreciation_fit(pairs)
    # The synthetic market loses exp(-0.25) a year: -22.1%.
    assert fit.loc["all series", "change_per_year_pct"] == pytest.approx(-22.1, abs=2)
    curve = eda.depreciation(pairs)
    assert set(curve["family"]) <= set(eda.FAMILIES)
    assert (curve["pairs"] >= eda.MIN_PAIRS).all()
    assert (curve["q25"] <= curve["median"]).all() and (curve["median"] <= curve["q75"]).all()


def test_conditions_are_compared_on_the_same_device_and_week(pairs):
    conditions = eda.relative_prices(pairs, "condition_raw", "Mükemmel", order=eda.CONDITION_ORDER)
    assert list(conditions.index) == ["Premium+", "Mükemmel", "İyi"]
    assert conditions.loc["Mükemmel", "vs_reference_pct"] == 0
    assert conditions.loc["Premium+", "vs_reference_pct"] == pytest.approx(4, abs=1.5)  # the market's +4%
    assert conditions.loc["İyi", "vs_reference_pct"] == pytest.approx(-8, abs=1.5)  # and -8%
    assert conditions["share_of_pairs_pct"].sum() == pytest.approx(100, abs=0.2)


def test_a_comparison_with_too_few_pairs_is_left_out(pairs):
    conditions = eda.relative_prices(pairs, "condition_raw", "Mükemmel", min_pairs=10_000)
    assert conditions["vs_reference_pct"].dropna().index.tolist() == ["Mükemmel"]


def test_the_storage_step_follows_the_launch_price(pairs):
    steps = eda.storage_steps(pairs)
    assert steps.index.tolist() == ["128 GB → 256 GB"]
    assert steps.loc["128 GB → 256 GB", "launch_pct"] == pytest.approx(100 * (899 / 799 - 1), abs=0.1)
    assert steps.loc["128 GB → 256 GB", "refurbished_pct"] == pytest.approx(12.5, abs=2)
    assert eda.storage_name(1024) == "1 TB"


def test_cramers_v_and_theils_u():
    rng = np.random.default_rng(3)
    a = pd.Series(rng.integers(0, 4, 2000).astype(str))
    noise = pd.Series(rng.integers(0, 4, 2000).astype(str))
    assert eda.cramers_v(a, a) == pytest.approx(1)
    assert eda.cramers_v(a, noise) < 0.05
    colour = a.map({"0": "Mavi", "1": "Siyah", "2": "Yıldız Işığı", "3": "Gece Yarısı"})
    assert eda.uncertainty(colour, a) == pytest.approx(1)
    assert eda.uncertainty(noise, a) < 0.01
    assert np.isnan(eda.cramers_v(a, pd.Series(["x"] * 2000)))


def test_the_colour_proxy_counts_names_on_one_generation(pairs):
    named = pairs.assign(color=np.where(pairs["generation"] == 13, "Gece Yarısı", "Siyah"))
    proxy = eda.colour_proxy(named)
    assert proxy.loc["Colour names", "value"] == "2"
    assert proxy.loc["What the colour tells of the generation (Theil's U)", "value"] != "0.00"


def test_each_fixed_effect_explains_more_and_the_sellers_are_only_counted(pairs):
    shares = eda.variance_shares(pairs)
    assert shares["r2_pct"].is_monotonic_increasing
    assert shares["r2_pct"].iloc[-1] <= 100
    assert shares.loc["+ seller", "added"] == "4 sellers"
    single = eda.residual(pairs["log_price"], [pairs["device_id"]])
    expected = pairs["log_price"] - pairs.groupby("device_id")["log_price"].transform("mean")
    assert np.allclose(single, expected)


def test_price_changes_and_new_pairs_by_week(pairs):
    found = eda.changes(pairs)
    clean = eda.kept(pairs)
    assert len(found) == len(clean) - clean["offer_key"].nunique()
    assert eda.change_bins(pairs)["changes"].sum() == len(found)
    summary = eda.price_changes(pairs)
    assert summary.loc["Price changes", "value"] == f"{len(found):,}"
    weeks = eda.new_pairs_by_week(pairs)
    assert weeks.index.min() > clean["first_seen"].min()  # the first week is left out
    assert (weeks["days"] <= 7).all() and weeks["days"].iloc[-1] == 5  # 40 days from a Monday end on a Friday
    assert (weeks["new_offers"] + weeks["repriced"]).sum() == (clean["first_seen"] >= weeks.index.min()).sum()


def test_density_and_missing(daily, pairs):
    table = eda.density(pairs)
    assert table["pairs"].sum() == len(eda.kept(pairs))
    assert table.loc["2-4", "thin"]
    missing = eda.missing(daily)
    assert not IDENTIFYING & set(missing.index)
    assert (missing["missing_rows"] == 0).all()


def test_every_chart_draws(daily, pairs):
    found = tables(daily, pairs)
    figures = [
        eda.chart_supply(found["supply"]),
        eda.chart_price_index(found["price_index"]),
        eda.chart_price_shape(pairs),
        eda.chart_pair_weights(found["pair_weights"]),
        eda.chart_depreciation(found["depreciation"]),
        eda.chart_relative(found["conditions"], "Condition", "Mükemmel"),
        eda.chart_relative(found["sims"], "SIM", "physical", basis="device and condition"),
        eda.chart_storage(found["storage_steps"]),
        eda.chart_associations(found["associations"]),
        eda.chart_variance(found["variance_shares"]),
        eda.chart_price_changes(found["change_bins"]),
        eda.chart_new_pairs(found["new_pairs_by_week"]),
    ]
    for figure in figures:
        buffer = io.BytesIO()
        figure.savefig(buffer, format="png", dpi=50)
        assert buffer.getvalue()[1:4] == b"PNG"


def test_the_data_path_comes_from_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv(eda.DATA_VARIABLE, str(tmp_path / "x.parquet"))
    assert eda.data_path() == tmp_path / "x.parquet"
    monkeypatch.delenv(eda.DATA_VARIABLE)
    assert eda.data_path() == eda.DEFAULT_DATA


# -- the notebook -------------------------------------------------------------------------------------------------


def cell(*outputs: dict) -> dict:
    return {"cell_type": "code", "source": "", "metadata": {}, "outputs": list(outputs), "execution_count": 1}


def test_the_check_refuses_errors_stderr_identifying_columns_and_offer_keys():
    page = {
        "cells": [
            cell({"output_type": "error", "ename": "KeyError", "evalue": "x", "traceback": []}),
            cell({"output_type": "stream", "name": "stderr", "text": "a warning"}),
            cell({"output_type": "execute_result", "data": {"text/html": "<th>seller_id</th>"}, "metadata": {}}),
            cell({"output_type": "stream", "name": "stdout", "text": "getmobil:123-456"}),
            cell({"output_type": "display_data", "data": {"text/plain": ["4 sellers", " 12 offers"]}, "metadata": {}}),
            {"cell_type": "markdown", "source": "seller_id", "metadata": {}},
        ]
    }
    assert notebook.problems(page) == [
        "cell 1 raised KeyError",
        "cell 2 wrote to stderr",
        "cell 3 shows seller_id",
        "cell 4 shows an offer key",
    ]


def test_the_committed_notebook_passes_the_check():
    page = json.loads(NOTEBOOK.read_text(encoding="utf-8"))
    assert notebook.problems(page) == []
    assert notebook.main([str(NOTEBOOK), "--check"]) == 0


def test_the_runner_needs_the_extract(tmp_path, capsys):
    pytest.importorskip("nbformat", reason="the notebook dependency group is not installed")
    assert notebook.main([str(NOTEBOOK), "--data", str(tmp_path / "none.parquet")]) == 2
    assert "extract was not found" in capsys.readouterr().out
    assert notebook.main([str(tmp_path / "none.ipynb"), "--check"]) == 2


def test_the_notebook_runs_on_synthetic_offers(daily, tmp_path, capsys):
    pytest.importorskip("nbclient", reason="the notebook dependency group is not installed")
    pytest.importorskip("ipykernel", reason="the notebook dependency group is not installed")
    data = tmp_path / "offer_daily.parquet"
    daily.to_parquet(data)
    copy = tmp_path / "notebooks" / "eda.ipynb"
    copy.parent.mkdir()
    shutil.copy(NOTEBOOK, copy)
    out = tmp_path / "run.ipynb"
    assert notebook.main([str(copy), "--data", str(data), "--out", str(out)]) == 0
    assert "outputs pass the check" in capsys.readouterr().out
    run = json.loads(out.read_text(encoding="utf-8"))
    outputs = [o for c in run["cells"] if c["cell_type"] == "code" for o in c["outputs"]]
    assert sum("image/png" in o.get("data", {}) for o in outputs) == 12
    assert not any("execution" in c["metadata"] for c in run["cells"])  # no timings
    assert str(data) not in out.read_text(encoding="utf-8")
