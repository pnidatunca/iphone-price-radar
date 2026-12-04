"""The training set, the models, the intervals and the rolling backtest of the price model (plan 11.2-11.7)."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

pd = pytest.importorskip("pandas", reason="the model dependency group is not installed")
import numpy as np  # noqa: E402

from price_radar.model import backtest, dataset, models  # noqa: E402

START = date(2026, 10, 12)
IPHONE_13 = {
    "device_id": "iPhone 13|128",
    "model": "iPhone 13",
    "storage_gb": 128,
    "generation": 13,
    "series": "standart",
    "release_date": date(2021, 9, 24),
    "us_launch_price_usd": 799.0,
}


def offer_day(day: int, offer: str, price_tl: float, *, condition: str = "Mükemmel", usd_try: float = 50.0, **device):
    device = {**IPHONE_13, **device}
    sim_type = device.pop("sim_type", "physical")
    snapshot = START + timedelta(days=day)
    return {
        "snapshot_date": snapshot,
        "offer_key": f"getmobil:{offer}",
        **device,
        "device_age_days": (snapshot - device["release_date"]).days,
        "color": "Mavi",
        "sim_type": sim_type,
        "condition_raw": condition,
        "condition_level": 3 if condition == "İyi" else 4,
        "segment_id": f"{device['device_id']} · {condition}",
        "seller_id": offer.split(":")[-1],
        "seller_is_platform": False,
        "price_tl": price_tl,
        "usd_try": usd_try,
    }


def frame(rows: list[dict]) -> pd.DataFrame:
    return dataset.coerce(pd.DataFrame(rows))


DEVICES = [
    {**IPHONE_13},
    {**IPHONE_13, "device_id": "iPhone 13|256", "storage_gb": 256, "us_launch_price_usd": 899.0},
    {
        "device_id": "iPhone 14 Pro|128",
        "model": "iPhone 14 Pro",
        "storage_gb": 128,
        "generation": 14,
        "series": "Pro",
        "release_date": date(2022, 9, 16),
        "us_launch_price_usd": 999.0,
    },
    {
        "device_id": "iPhone 15 Pro Max|256",
        "model": "iPhone 15 Pro Max",
        "storage_gb": 256,
        "generation": 15,
        "series": "Pro Max",
        "release_date": date(2023, 9, 22),
        "us_launch_price_usd": 1199.0,
    },
]
CONDITIONS = {"Mükemmel": 1.0, "İyi": 0.92, "Premium+": 1.04}


def market(days: int = 28, seed: int = 1) -> pd.DataFrame:
    """Four sellers per device and condition, each offer away now and then, repriced every six days."""
    rng = np.random.default_rng(seed)
    rows = []
    for device in DEVICES:
        for condition, factor in CONDITIONS.items():
            for seller in range(1, 5):
                offer = f"{device['device_id']}:{condition}:{seller}"
                prices: dict[int, float] = {}
                for day in range(days):
                    if (day + seller) % 5 == 0:
                        continue
                    block = day // 6
                    if block not in prices:
                        repriced = START + timedelta(days=6 * block)
                        age = (repriced - device["release_date"]).days / 365.25
                        usd = device["us_launch_price_usd"] * 2.6 * np.exp(-0.25 * age) * factor
                        usd *= (1 + 0.01 * seller) * (1 + 0.03 * rng.standard_normal())
                        prices[block] = round(usd * (49.0 + 0.18 * block), -1)
                    usd_try = 49.0 + 0.03 * day
                    rows.append(offer_day(day, offer, prices[block], condition=condition, usd_try=usd_try, **device))
    return frame(rows)


# -- training set -------------------------------------------------------------------------------------------------


def test_a_pair_counts_once_however_long_it_is_on_sale():
    rows = [offer_day(day, "1:7", 40_000) for day in range(3)]
    rows += [offer_day(3, "1:7", 42_000, usd_try=51.0), offer_day(4, "1:7", 40_000, usd_try=51.0)]
    pairs = dataset.offer_price_pairs(frame(rows)).set_index("price_tl")

    assert len(pairs) == 2
    first = pairs.loc[40_000]
    assert (first["first_seen"].date(), first["last_seen"].date(), first["days_seen"]) == (
        START,
        START + timedelta(4),
        4,
    )
    assert first["price_usd"] == pytest.approx(800.0)  # the rate of the day it was first seen
    assert pairs.loc[42_000, "price_usd"] == pytest.approx(42_000 / 51)
    assert first["age_years"] == pytest.approx((START - IPHONE_13["release_date"]).days / 365.25)
    assert first["log_price"] == pytest.approx(np.log(800.0))


def test_an_offer_far_from_its_segment_or_its_launch_price_is_an_outlier():
    rows = [offer_day(0, f"1:{seller}", price) for seller, price in ((1, 40_000), (2, 41_000), (3, 100_000))]
    rows += [offer_day(0, f"2:{seller}", price, condition="İyi") for seller, price in ((1, 40_000), (2, 100_000))]
    rows += [
        offer_day(0, "3:1", 3_000, device_id="y", model="y"),
        offer_day(0, "4:1", 250_000, device_id="x", model="x"),
    ]
    daily = frame(rows)
    flagged = set(daily.loc[dataset.outliers(daily), "offer_key"])

    # 100,000 is 2.4 times the median of three offers; with two offers the median rule does not apply; 3,000 TL is
    # 0.08 of the launch price and 250,000 TL 6.3 times it.
    assert flagged == {"getmobil:1:3", "getmobil:3:1", "getmobil:4:1"}


def test_a_segment_is_thin_with_fewer_than_five_offers_in_the_last_seven_days():
    rows = [offer_day(0, f"1:{seller}", 40_000 + seller) for seller in range(1, 5)]
    rows += [offer_day(6, "1:9", 39_000), offer_day(7, "1:10", 39_500)]
    pairs = dataset.offer_price_pairs(frame(rows)).set_index("offer_key")

    assert pairs.loc["getmobil:1:1", "segment_offers"] == 4  # day 0: four offers
    assert pairs.loc["getmobil:1:9", "segment_offers"] == 5  # day 6: the four of day 0 and itself
    assert pairs.loc["getmobil:1:10", "segment_offers"] == 2  # day 7: day 0 is out of the window
    assert pairs["thin"].to_dict() == {
        "getmobil:1:1": True,
        "getmobil:1:2": True,
        "getmobil:1:3": True,
        "getmobil:1:4": True,
        "getmobil:1:9": False,
        "getmobil:1:10": True,
    }


def test_the_offers_need_every_column():
    with pytest.raises(dataset.DatasetError, match="seller_id"):
        dataset.coerce(pd.DataFrame([offer_day(0, "1:7", 40_000)]).drop(columns="seller_id"))


def test_the_extract_reads_in_stock_offers_of_the_period_and_no_url():
    sql, params = dataset.extract_sql(date(2026, 10, 20), None)

    assert "core.fct_offer_daily" in sql and "in_stock" in sql and "snapshot_date >= %(start)s" in sql
    assert "%(end)s" not in sql and params == {"platform": "getmobil", "start": date(2026, 10, 20)}
    assert "url" not in sql


def test_the_extract_prints_no_connection_details(monkeypatch, capsys, tmp_path):
    import psycopg

    def refuse(*args, **kwargs):
        raise psycopg.OperationalError('connection to server at "ep-secret.example" failed')

    monkeypatch.setattr("price_radar.config.database_url", lambda: "postgresql://u:p@ep-secret.example/db")
    monkeypatch.setattr(dataset, "extract", refuse)

    assert dataset.main(["extract", "--out", str(tmp_path / "x.parquet")]) == 1
    err = capsys.readouterr().err
    assert "OperationalError" in err and "secret" not in err


def test_the_extract_needs_the_database_url(monkeypatch, capsys):
    monkeypatch.setattr("price_radar.config.database_url", lambda: None)

    assert dataset.main(["extract"]) == 2
    assert "NEON_DATABASE_URL" in capsys.readouterr().err


# -- folds ----------------------------------------------------------------------------------------------------------


def test_a_fold_tests_the_pairs_first_seen_in_its_week_and_trains_on_those_before():
    pairs = dataset.offer_price_pairs(market())
    folds = backtest.make_folds(pairs, 3)

    assert [f.number for f in folds] == [1, 2]  # the third test week has 7 days before it, fewer than 10
    latest = folds[0]
    assert (latest.test_start.date(), latest.test_end.date()) == (START + timedelta(21), START + timedelta(27))
    assert latest.train["first_seen"].max() < latest.test_start
    assert latest.new["first_seen"].between(latest.test_start, latest.test_end).all()
    # Pairs first seen before the week and still on sale in it are scored with "on sale" only (K15).
    carried = latest.on_sale[latest.on_sale["first_seen"] < latest.test_start]
    assert len(carried) > 0 and carried.index.isin(latest.train.index).all()
    assert not latest.new.index.isin(latest.train.index).any()


def test_outliers_are_neither_trained_on_nor_tested():
    pairs = dataset.offer_price_pairs(market())
    pairs.loc[pairs.index[-1], "outlier"] = True
    pairs.loc[pairs.index[0], "outlier"] = True
    for fold in backtest.make_folds(pairs, 2):
        for part in (fold.train, fold.new, fold.on_sale):
            assert not part["outlier"].any()


def test_the_training_window_is_83_days():
    pairs = dataset.offer_price_pairs(market(days=100))
    latest = backtest.make_folds(pairs, 1)[0]
    window_start = latest.test_start - pd.Timedelta(days=83)

    assert latest.train["first_seen"].min() >= window_start
    assert (pairs["first_seen"] < window_start).any()


# -- models ---------------------------------------------------------------------------------------------------------


def priced(rows: list[tuple[str, str, str, int, float]]) -> pd.DataFrame:
    """Pairs with only what M0 reads: (segment, device, model, days before the cutoff, dollar price)."""
    cutoff = pd.Timestamp(START)
    return pd.DataFrame(
        {
            "segment_id": [r[0] for r in rows],
            "device_id": [r[1] for r in rows],
            "model": [r[2] for r in rows],
            "first_seen": [cutoff - pd.Timedelta(days=r[3]) for r in rows],
            "log_price": [np.log(r[4]) for r in rows],
        }
    )


def test_m0_prices_a_pair_by_its_segment_of_the_last_30_days_then_falls_back():
    train = priced(
        [
            ("13|128 · M", "13|128", "13", 40, 1000.0),
            ("13|128 · M", "13|128", "13", 5, 800.0),
            ("13|128 · M", "13|128", "13", 3, 820.0),
            ("13|128 · İ", "13|128", "13", 45, 700.0),
            ("13|256 · M", "13|256", "13", 2, 900.0),
            ("14|128 · M", "14|128", "14", 2, 1100.0),
        ]
    )
    test = priced(
        [
            ("13|128 · M", "13|128", "13", 0, 1.0),
            ("13|128 · İ", "13|128", "13", 0, 1.0),
            ("13|128 · P", "13|128", "13", 0, 1.0),
            ("13|512 · M", "13|512", "13", 0, 1.0),
            ("16|128 · M", "16|128", "16", 0, 1.0),
        ]
    )
    m0 = models.SegmentMedian().fit(train, pd.Timestamp(START))
    predicted = np.exp(m0.predict(test))

    assert predicted[:2] == pytest.approx(
        [np.sqrt(800 * 820), 700.0]
    )  # the last 30 days; else the segment's earlier pairs
    assert predicted[2] == pytest.approx(np.exp(np.median(np.log([1000, 800, 820, 700]))))  # the device
    assert predicted[3] == pytest.approx(np.exp(np.median(np.log([1000, 800, 820, 700, 900]))))  # the model
    assert predicted[4] == pytest.approx(np.exp(np.median(train["log_price"])))  # all pairs
    assert list(m0.levels_used) == ["segment", "segment, earlier", "device", "model", "all pairs"]


TRUE = {"intercept": 3.0, "age_years": -0.25, "log_launch_price": 0.9, "log2_storage": -0.05, "pro": 0.1}
TRUE_CONDITIONS = {"İyi": -0.08, "Premium+": 0.04}
TRUE_ESIM = -0.06


def hedonic_pairs(n: int, seed: int) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    pairs = pd.DataFrame(
        {
            "age_years": rng.uniform(0.5, 8, n),
            "us_launch_price_usd": rng.choice([429.0, 699.0, 799.0, 999.0, 1199.0], n),
            "storage_gb": rng.choice([64, 128, 256, 512], n),
            "series": rng.choice(["standart", "Pro", "Pro Max", "mini"], n),
            "condition_raw": rng.choice(["Mükemmel", "İyi", "Premium+"], n),
            "sim_type": rng.choice(["physical", "esim"], n, p=[0.9, 0.1]),
        }
    )
    pairs["log_price"] = (
        TRUE["intercept"]
        + TRUE["age_years"] * pairs["age_years"]
        + TRUE["log_launch_price"] * np.log(pairs["us_launch_price_usd"])
        + TRUE["log2_storage"] * np.log2(pairs["storage_gb"])
        + TRUE["pro"] * pairs["series"].isin(["Pro", "Pro Max"])
        + pairs["condition_raw"].map(TRUE_CONDITIONS).fillna(0.0)
        + TRUE_ESIM * (pairs["sim_type"] == "esim")
    )
    return pairs


def test_m1_recovers_the_coefficients_of_a_log_linear_market():
    m1 = models.LogLinear().fit(hedonic_pairs(500, seed=3))
    coefficients = m1.coefficients().set_index("term")

    for term, value in {
        **TRUE,
        **{f"condition: {k}": v for k, v in TRUE_CONDITIONS.items()},
        "esim": TRUE_ESIM,
    }.items():
        assert coefficients.loc[term, "coefficient"] == pytest.approx(value, abs=1e-3), term
    assert coefficients.loc["age_years", "effect_pct"] == pytest.approx(100 * np.expm1(-0.25), abs=0.1)
    assert np.isnan(coefficients.loc["log_launch_price", "effect_pct"])  # an elasticity, not a multiplier


def test_m1_prices_an_unseen_condition_as_the_reference():
    m1 = models.LogLinear().fit(hedonic_pairs(300, seed=4))
    rows = hedonic_pairs(2, seed=5).assign(condition_raw=["Mükemmel", "Outlet"])
    rows["age_years"] = rows["age_years"].iloc[0]
    rows["us_launch_price_usd"] = rows["us_launch_price_usd"].iloc[0]
    rows["storage_gb"] = rows["storage_gb"].iloc[0]
    rows["series"] = rows["series"].iloc[0]
    rows["sim_type"] = "physical"

    first, second = m1.predict(rows)
    assert first == pytest.approx(second)


# -- backtest -------------------------------------------------------------------------------------------------------


def test_errors_are_percentages_of_the_price_and_lira():
    result = backtest.errors(pd.Series([100.0, 200.0]), np.array([110.0, 180.0]), pd.Series([10.0, 10.0]))

    assert result == pytest.approx({"pairs": 2, "mape_pct": 10.0, "mdape_pct": 10.0, "mae_tl": 150.0, "bias_pct": 0.0})


def test_the_backtest_scores_each_model_on_new_pairs_and_on_all_on_sale():
    result = backtest.backtest(dataset.offer_price_pairs(market()))

    assert set(result.folds["fold"]) == {1, 2}
    assert set(zip(result.pooled["model"], result.pooled["rows"], strict=True)) == {
        (model, rows) for model in ("M0", "M1", "M2-ns", "M2") for rows in ("new", "on sale")
    }
    assert set(result.breakdown["breakdown"]) == {"series", "condition", "segment"}
    assert result.fallback.groupby("fold")["share_pct"].sum().round(6).eq(100).all()
    assert "age_years" in set(result.coefficients["term"])
    # The synthetic market is log-linear in age with little noise, so every model prices it closely.
    assert (result.pooled["mape_pct"] < 10).all()
    # M2-ns's intervals for 80% and 95%, on both test sets, and the deal rule on the 95% one
    assert set(zip(result.intervals["coverage_target_pct"], result.intervals["rows"], strict=True)) == {
        (80, "new"),
        (80, "on sale"),
        (95, "new"),
        (95, "on sale"),
    }
    assert result.intervals["coverage_pct"].between(0, 100).all() and (result.intervals["width_pct"] > 0).all()
    assert set(result.deals["rows"]) == {"new", "on sale"} and (result.deals["deals"] <= result.deals["pairs"]).all()


def test_the_backtest_needs_ten_days_before_a_test_week():
    with pytest.raises(backtest.BacktestError, match="too little data"):
        backtest.backtest(dataset.offer_price_pairs(market(days=14)))


def test_no_output_names_a_seller_or_an_offer():
    with pytest.raises(backtest.BacktestError, match="seller_id"):
        backtest.check_columns("breakdown", pd.DataFrame(columns=["group", "seller_id"]))


def test_main_writes_the_tables_and_the_page(tmp_path: Path, capsys):
    data = tmp_path / "offer_daily.parquet"
    market().to_parquet(data, index=False)
    summary = tmp_path / "summary.md"

    assert backtest.main([str(data), "--out", str(tmp_path / "out"), "--summary", str(summary)]) == 0
    written = sorted(p.name for p in (tmp_path / "out").iterdir())
    assert written == [
        "backtest.md",
        "breakdown.csv",
        "deals.csv",
        "folds.csv",
        "intervals.csv",
        "m0_fallback.csv",
        "m1_coefficients.csv",
        "pooled.csv",
    ]
    for path in (tmp_path / "out").glob("*.csv"):
        header = path.read_text(encoding="utf-8").splitlines()[0].split(",")
        assert not set(header) & {"seller_id", "offer_key", "seller_key"}
    assert summary.read_text(encoding="utf-8").startswith("# Price model backtest")
    assert "wrote the backtest of 2 folds" in capsys.readouterr().out


def test_main_without_the_extract(tmp_path: Path, capsys):
    assert backtest.main([str(tmp_path / "missing.parquet")]) == 2
    assert "extract the offers first" in capsys.readouterr().err


# -- M2, M2-ns and the intervals (plan 11.4-11.7) -------------------------------------------------------------------


def boosted_pairs(n: int, seed: int, noise: float = 0.0) -> pd.DataFrame:
    """The log-linear market of M1's test with the columns M2 reads, sellers and some noise."""
    rng = np.random.default_rng(seed)
    pairs = hedonic_pairs(n, seed)
    pairs["generation"] = rng.choice([11, 13, 15], n)
    pairs["color"] = rng.choice(["Mavi", "Siyah"], n)
    pairs["seller_id"] = rng.choice(["1", "2", "3"], n).astype(object)
    pairs["log_price"] += noise * rng.standard_normal(n)
    return pairs


def test_m2_ns_keeps_its_monotonic_constraints():
    m2 = models.Boosted().fit(boosted_pairs(1500, seed=5, noise=0.05))
    base = boosted_pairs(1, seed=6).iloc[[0] * 9].reset_index(drop=True)
    for column, values, sign in (
        ("age_years", np.linspace(0.5, 8, 9), -1),
        ("storage_gb", [64, 64, 128, 128, 256, 256, 512, 512, 512], 1),
        ("us_launch_price_usd", np.linspace(429, 1199, 9), 1),
    ):
        grid = base.copy()
        grid[column] = values
        steps = np.diff(m2.predict(grid))
        assert (sign * steps >= -1e-12).all(), column
    older = base.copy()
    older["age_years"] = np.linspace(0.5, 8, 9)
    assert m2.predict(older)[-1] < m2.predict(older)[0] - 0.5  # about -0.25 a year in the synthetic market


def test_m2_learns_the_seller_and_m2_ns_does_not():
    # 30 phones, each offered many times by every seller, as on Getmobil: only the seller tells their offers apart
    rng = np.random.default_rng(8)
    pairs = boosted_pairs(30, seed=7).sample(1500, replace=True, random_state=8).reset_index(drop=True)
    pairs["seller_id"] = rng.choice(["1", "2", "3"], len(pairs)).astype(object)
    pairs["log_price"] += 0.02 * rng.standard_normal(len(pairs))
    pairs.loc[pairs["seller_id"] == "3", "log_price"] -= 0.15  # seller 3 sells 14% cheaper
    m2, m2_ns = models.Boosted(seller=True, name="M2").fit(pairs), models.Boosted().fit(pairs)
    same_phone = pairs.iloc[[0, 0, 0]].copy()
    same_phone["seller_id"] = ["1", "3", "99"]  # 99 was never seen: priced as missing
    with_seller, without = m2.predict(same_phone), m2_ns.predict(same_phone)
    assert with_seller[1] < with_seller[0] - 0.1
    assert np.isfinite(with_seller[2])
    assert np.ptp(without) == 0
    unseen = pairs.iloc[[0]].copy()
    unseen["color"] = "Pembe"
    assert np.isfinite(m2_ns.predict(unseen)).all()


def test_the_colour_is_left_out_and_older_files_with_it_still_load():
    pairs = boosted_pairs(400, seed=9, noise=0.05)
    model = models.Boosted().fit(pairs)
    assert "color" not in model.matrix(pairs).columns and "color" not in model.categories
    again = models.Boosted.from_dict(model.to_dict())
    assert again.drop == ("color",) and np.allclose(again.predict(pairs), model.predict(pairs))
    old = models.MODELS["M2-ns-colour"]().fit(pairs)
    assert "color" in old.matrix(pairs).columns
    data = old.to_dict()
    del data["drop"]  # a file written before 4.12.2026
    loaded = models.Boosted.from_dict(data)
    assert loaded.drop == () and np.allclose(loaded.predict(pairs), old.predict(pairs))


def test_the_conformal_interval_holds_its_coverage_on_new_pairs():
    pairs = boosted_pairs(4000, seed=11, noise=0.08)
    train, calibration, test = pairs.iloc[:2000], pairs.iloc[2000:3000], pairs.iloc[3000:]
    for coverage, low, high in ((0.80, 0.75, 0.85), (0.95, 0.92, 0.98)):
        interval = models.ConformalInterval(coverage, rounds=200).fit(train, calibration)
        lower, upper = interval.predict(test)
        inside = ((lower <= test["log_price"]) & (test["log_price"] <= upper)).mean()
        assert low <= inside <= high, (coverage, inside)
        assert (lower <= upper).all()
    with pytest.raises(ValueError, match="calibration"):
        models.ConformalInterval(0.8).fit(train, calibration.iloc[:0])


def test_calibration_takes_the_last_fifth_of_the_training_days():
    days = pd.date_range("2026-10-12", periods=50, freq="D")
    train = pd.DataFrame({"first_seen": days})
    fit_part, calibration = backtest.split_calibration(train, pd.Timestamp("2026-12-01"), 0.2)
    assert calibration["first_seen"].min() == pd.Timestamp("2026-11-21")  # 10 of the 50 days before 1.12
    assert len(fit_part) + len(calibration) == 50 and fit_part["first_seen"].max() < calibration["first_seen"].min()


def test_a_deal_is_below_the_lower_bound_and_the_minimum_discount():
    fold = backtest.Fold(1, pd.Timestamp("2026-11-01"), pd.Timestamp("2026-11-07"), *(pd.DataFrame(),) * 3)
    test = pd.DataFrame(
        {
            "price_usd": [880.0, 950.0, 700.0, 1000.0],
            "first_seen": pd.to_datetime(["2026-11-01", "2026-11-02", "2026-11-03", "2026-11-03"]),
            "last_seen": pd.to_datetime(["2026-11-07", "2026-11-02", "2026-11-03", "2026-11-07"]),
            "thin": [False, False, True, False],
        }
    )
    expected = np.full(4, 1000.0)
    lower = np.log(np.array([900.0, 960.0, 900.0, 900.0]))
    # 12% below and under the bound: a deal; 5% below though under the bound: not; 30% below: a deal, thin
    row = backtest.deal_row(fold, "M2-ns", "on sale", test, expected, lower, backtest.IntervalSettings())
    assert (row["deals"], row["thin_deals"]) == (2, 1)
    assert row["deals_per_day"] == pytest.approx(8 / 7)  # the first every day, the third on one day
    assert row["median_score_pct"] == pytest.approx(21.0)


def test_recent_pairs_weigh_more_with_a_half_life():
    cutoff = pd.Timestamp("2026-11-30")
    train = pd.DataFrame({"first_seen": pd.to_datetime(["2026-11-30", "2026-11-09", "2026-10-19"])})
    assert models.recency_weights(train, cutoff, 21.0) == pytest.approx([1.0, 0.5, 0.25])
    assert models.recency_weights(train, cutoff, None) is None
    with pytest.raises(ValueError, match="cutoff"):
        models.recency_weights(train, None, 21.0)
    # a market whose prices fell 10% three weeks ago: the weighted model sits closer to today's level
    pairs = boosted_pairs(30, seed=21).sample(1200, replace=True, random_state=21).reset_index(drop=True)
    pairs["first_seen"] = cutoff - pd.to_timedelta(np.random.default_rng(21).integers(1, 60, len(pairs)), unit="D")
    old = pairs["first_seen"] < cutoff - pd.Timedelta(days=21)
    pairs.loc[old, "log_price"] += 0.10
    today = pairs[~old].iloc[:50]
    plain = models.Boosted().fit(pairs, cutoff).predict(today) - today["log_price"]
    recent = models.Boosted(half_life_days=7.0).fit(pairs, cutoff).predict(today) - today["log_price"]
    assert abs(np.median(recent)) < abs(np.median(plain))
