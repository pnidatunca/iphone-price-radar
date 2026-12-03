"""The rolling backtest of plan 11.6: train on the weeks before, predict the next week, and repeat a week earlier.

    python -m price_radar.model.backtest [DATA] [--folds N] [--out DIR] [--summary FILE]

DATA is the file python -m price_radar.model.dataset extract wrote (default data/model/offer_daily.parquet). Each
fold trains on the pairs first seen in the 83 days before its test week (plan 11.3), at least 10 days of them. Its
test week is scored twice: on the pairs first seen in it ("new", the measure that counts, K15), and on every pair on
sale in it ("on sale"), which includes pairs the model trained on. A large gap between the two means the model
memorises offers. Outliers are left out of training and testing (plan 11.3).

M2-ns also gets its intervals (plan 11.7): conformal intervals for 80% and 95% of new pairs, fitted on the first 80%
of the fold's training days and calibrated on the rest (settings model.calibration_share), with their coverage and
width on the test week by segment density (K30). The deal rule K10 is applied to the test week: a price below the 95%
interval's lower bound and at least deal_min_discount below M2-ns's expected price. Its counts tell how many deals a
day the rule would list.

DIR (default data/model/backtest) gets the errors by fold, pooled over the folds and broken down by series,
condition and segment density, M0's fallback levels, M1's coefficients, the intervals and the deals, as CSV files and
one Markdown page. They hold aggregates only: a table with a column that identifies a seller or an offer is refused
(K22).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from price_radar.analysis.run import IDENTIFYING
from price_radar.model import dataset
from price_radar.model.models import MODELS, ConformalInterval, LogLinear, SegmentMedian

DEFAULT_OUT = Path("data/model/backtest")
FOLDS = 3
TEST_DAYS = 7
TRAIN_DAYS = 83  # the 90-day window less the test week
MIN_TRAIN_DAYS = 10  # more than a week, so most segments are seen (98.7% of new pairs after 13 days, 25-31.10)
NEW, ON_SALE = "new", "on sale"
BREAKDOWNS = {"series": "series", "condition": "condition_raw", "segment": "density"}
DEFAULT_MODELS = ("M0", "M1", "M2-ns", "M2")
# The production model (K16) and its experiments without the seller: their intervals and deals are tested.
INTERVAL_MODELS = ("M2-ns", "M2-ns-recent")


class BacktestError(RuntimeError):
    """Too little data for one fold, or an output that must not be written."""


@dataclass(frozen=True)
class Fold:
    number: int  # 1 is the latest test week
    test_start: pd.Timestamp
    test_end: pd.Timestamp
    train: pd.DataFrame
    new: pd.DataFrame
    on_sale: pd.DataFrame


def make_folds(
    pairs: pd.DataFrame,
    folds: int = FOLDS,
    *,
    test_days: int = TEST_DAYS,
    train_days: int = TRAIN_DAYS,
    min_train_days: int = MIN_TRAIN_DAYS,
) -> list[Fold]:
    """The latest `folds` test weeks that have at least `min_train_days` days before them."""
    clean = pairs[~pairs["outlier"]]
    first_day, last_day = pairs["first_seen"].min(), pairs["last_seen"].max()
    result = []
    for number in range(1, folds + 1):
        test_end = last_day - pd.Timedelta(days=(number - 1) * test_days)
        test_start = test_end - pd.Timedelta(days=test_days - 1)
        if (test_start - first_day).days < min_train_days:
            break
        train_start = max(first_day, test_start - pd.Timedelta(days=train_days))
        seen = clean["first_seen"]
        result.append(
            Fold(
                number=number,
                test_start=test_start,
                test_end=test_end,
                train=clean[(seen >= train_start) & (seen < test_start)],
                new=clean[(seen >= test_start) & (seen <= test_end)],
                on_sale=clean[(seen <= test_end) & (clean["last_seen"] >= test_start)],
            )
        )
    return result


def errors(actual_usd: pd.Series, predicted_usd: np.ndarray, usd_try: pd.Series) -> dict[str, float]:
    """MAPE, the median absolute percentage error, the mean absolute error in lira (plan 11.6) and the bias: the
    median signed percentage error, above zero when the model prices too high."""
    actual = actual_usd.to_numpy(dtype="float64")
    signed = np.asarray(predicted_usd, dtype="float64") - actual
    gap = np.abs(signed)
    ape = gap / actual
    return {
        "pairs": len(actual),
        "mape_pct": 100 * float(ape.mean()),
        "mdape_pct": 100 * float(np.median(ape)),
        "mae_tl": float((gap * usd_try.to_numpy(dtype="float64")).mean()),
        "bias_pct": 100 * float(np.median(signed / actual)),
    }


@dataclass
class Result:
    folds: pd.DataFrame
    pooled: pd.DataFrame
    breakdown: pd.DataFrame
    fallback: pd.DataFrame
    coefficients: pd.DataFrame
    intervals: pd.DataFrame = field(default_factory=pd.DataFrame)
    deals: pd.DataFrame = field(default_factory=pd.DataFrame)

    def tables(self) -> dict[str, pd.DataFrame]:
        return {
            "pooled": self.pooled,
            "folds": self.folds,
            "breakdown": self.breakdown,
            "intervals": self.intervals,
            "deals": self.deals,
            "m0_fallback": self.fallback,
            "m1_coefficients": self.coefficients,
        }


@dataclass(frozen=True)
class IntervalSettings:
    """Plan 11.7 and K10, from settings model: the coverages, the calibration share and the deal rule."""

    coverages: tuple[float, ...] = (0.80, 0.95)
    calibration_share: float = 0.2
    deal_coverage: float = 0.95
    deal_min_discount: float = 0.08


def split_calibration(train: pd.DataFrame, test_start: pd.Timestamp, share: float) -> tuple[pd.DataFrame, pd.DataFrame]:
    """The training pairs of the first (1 - share) of the days before the test week, and the calibration pairs of the
    rest: each pair is in the part it was first seen in, so none is in both (K15)."""
    days = (test_start - train["first_seen"].min()).days
    start = test_start - pd.Timedelta(days=max(1, round(share * days)))
    return train[train["first_seen"] < start], train[train["first_seen"] >= start]


def interval_rows(
    fold: Fold,
    model: str,
    rows: str,
    test: pd.DataFrame,
    expected: np.ndarray,
    coverage: float,
    lower: np.ndarray,
    upper: np.ndarray,
) -> list[dict[str, object]]:
    """Coverage and median width (against the expected price) of one interval on one test set, by segment density."""
    actual = test["log_price"].to_numpy(dtype="float64")
    inside = (lower <= actual) & (actual <= upper)
    width = (np.exp(upper) - np.exp(lower)) / expected
    density = np.where(test["thin"].fillna(True), "thin", "dense")
    records = []
    for group in ("all", "dense", "thin"):
        mask = np.ones(len(test), dtype=bool) if group == "all" else density == group
        if mask.any():
            records.append(
                {
                    "fold": fold.number,
                    "model": model,
                    "coverage_target_pct": round(100 * coverage),
                    "rows": rows,
                    "segment": group,
                    "pairs": int(mask.sum()),
                    "coverage_pct": 100 * float(inside[mask].mean()),
                    "width_pct": 100 * float(np.median(width[mask])),
                }
            )
    return records


def deal_row(
    fold: Fold,
    model: str,
    rows: str,
    test: pd.DataFrame,
    expected: np.ndarray,
    lower: np.ndarray,
    rule: IntervalSettings,
) -> dict[str, object]:
    """K10 on one test set: below the interval's lower bound and at least the minimum discount below the expected
    price. For new pairs the deals a day are new deals; for pairs on sale, the deals listed on a day, averaged."""
    price = test["price_usd"].to_numpy(dtype="float64")
    score = (expected - price) / expected
    deal = (price < np.exp(lower)) & (score >= rule.deal_min_discount)
    days = pd.date_range(fold.test_start, fold.test_end, freq="D")
    if rows == NEW:
        per_day = deal.sum() / len(days)
    else:
        seen, last = test["first_seen"].to_numpy(), test["last_seen"].to_numpy()
        per_day = np.mean([(deal & (seen <= day) & (last >= day)).sum() for day in days.to_numpy()])
    return {
        "fold": fold.number,
        "model": model,
        "rows": rows,
        "pairs": len(test),
        "deals": int(deal.sum()),
        "deal_share_pct": 100 * float(deal.mean()),
        "deals_per_day": float(per_day),
        "thin_deals": int((deal & test["thin"].fillna(True).to_numpy(dtype=bool)).sum()),
        "median_score_pct": 100 * float(np.median(score[deal])) if deal.any() else float("nan"),
    }


def backtest(
    pairs: pd.DataFrame,
    models: Sequence[str] = DEFAULT_MODELS,
    folds: int = FOLDS,
    intervals: IntervalSettings | None = None,
    **fold_args,
) -> Result:
    made = make_folds(pairs, folds, **fold_args)
    if not made:
        raise BacktestError(
            f"too little data: a fold needs {fold_args.get('min_train_days', MIN_TRAIN_DAYS)} days before a test week"
        )
    intervals = intervals or IntervalSettings()
    by_fold, scored, fallback, interval_records, deal_records = [], [], [], [], []
    coefficients = pd.DataFrame()
    for fold in made:
        expected: dict[tuple[str, str], np.ndarray] = {}
        weights: dict[str, float | None] = {}
        for name in models:
            model = MODELS[name]().fit(fold.train, fold.test_start)
            for rows, test in ((NEW, fold.new), (ON_SALE, fold.on_sale)):
                if test.empty:
                    continue
                predicted = np.exp(model.predict(test))
                if name in INTERVAL_MODELS:
                    expected[name, rows] = predicted
                    weights[name] = getattr(model, "half_life_days", None)
                by_fold.append(
                    {
                        "fold": fold.number,
                        "test_start": fold.test_start.date(),
                        "test_end": fold.test_end.date(),
                        "train_pairs": len(fold.train),
                        "model": name,
                        "rows": rows,
                        **errors(test["price_usd"], predicted, test["usd_try"]),
                    }
                )
                kept = test[["series", "condition_raw", "thin", "price_usd", "usd_try"]].copy()
                scored.append(kept.assign(fold=fold.number, model=name, rows=rows, predicted_usd=predicted))
                if rows == NEW and isinstance(model, SegmentMedian) and model.levels_used is not None:
                    counts = model.levels_used.value_counts()
                    fallback.extend(
                        {"fold": fold.number, "level": level, "pairs": int(n), "share_pct": 100 * n / len(test)}
                        for level, n in counts.items()
                    )
            if fold.number == made[0].number and isinstance(model, LogLinear):
                coefficients = model.coefficients()
        if expected:
            fit_part, calibration = split_calibration(fold.train, fold.test_start, intervals.calibration_share)
            for name, half_life in weights.items():
                for coverage in intervals.coverages:
                    interval = ConformalInterval(coverage, half_life_days=half_life).fit(fit_part, calibration)
                    for rows, test in ((NEW, fold.new), (ON_SALE, fold.on_sale)):
                        if (name, rows) not in expected:
                            continue
                        point = expected[name, rows]
                        lower, upper = interval.predict(test)
                        interval_records += interval_rows(fold, name, rows, test, point, coverage, lower, upper)
                        if coverage == intervals.deal_coverage:
                            deal_records.append(deal_row(fold, name, rows, test, point, lower, intervals))
    all_scored = pd.concat(scored, ignore_index=True)
    all_scored["density"] = np.where(all_scored["thin"].fillna(True), "thin", "dense")
    return Result(
        folds=pd.DataFrame(by_fold),
        pooled=_grouped(all_scored, ["model", "rows"]),
        breakdown=_breakdown(all_scored[all_scored["rows"] == NEW]),
        fallback=pd.DataFrame(fallback, columns=["fold", "level", "pairs", "share_pct"]),
        coefficients=coefficients,
        intervals=pd.DataFrame(interval_records),
        deals=pd.DataFrame(deal_records),
    )


def _grouped(scored: pd.DataFrame, keys: list[str]) -> pd.DataFrame:
    records = []
    for values, group in scored.groupby(keys, sort=True):
        key_values = values if isinstance(values, tuple) else (values,)
        records.append(
            {
                **dict(zip(keys, key_values, strict=True)),
                **errors(group["price_usd"], group["predicted_usd"], group["usd_try"]),
            }
        )
    return pd.DataFrame(records)


def _breakdown(scored: pd.DataFrame) -> pd.DataFrame:
    frames = []
    for breakdown, column in BREAKDOWNS.items():
        frame = _grouped(scored, [column, "model"]).rename(columns={column: "group"})
        frames.append(frame.assign(breakdown=breakdown))
    columns = ["breakdown", "group", "model", "pairs", "mape_pct", "mdape_pct", "mae_tl"]
    return pd.concat(frames, ignore_index=True)[columns]


def check_columns(name: str, frame: pd.DataFrame) -> None:
    if found := sorted(IDENTIFYING & set(frame.columns)):
        raise BacktestError(f"{name} has {', '.join(found)}, which identifies sellers or offers")


ROUNDING = {
    "mape_pct": 1,
    "mdape_pct": 1,
    "share_pct": 1,
    "mae_tl": 0,
    "bias_pct": 1,
    "coefficient": 4,
    "effect_pct": 1,
    "coverage_pct": 1,
    "width_pct": 1,
    "deal_share_pct": 2,
    "deals_per_day": 1,
    "median_score_pct": 1,
}


def rounded(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    for column, digits in ROUNDING.items():
        if column in frame.columns:
            frame[column] = frame[column].round(digits)
            if digits == 0:
                frame[column] = frame[column].astype("Int64")
    return frame


def table_markdown(frame: pd.DataFrame) -> str:
    frame = rounded(frame)
    head = "| " + " | ".join(frame.columns) + " |"
    rule = "|" + "---|" * len(frame.columns)
    body = [
        "| " + " | ".join("" if pd.isna(v) else f"{v:,}" if isinstance(v, int) else str(v) for v in row) + " |"
        for row in frame.itertuples(index=False)
    ]
    return "\n".join([head, rule, *body])


def markdown(result: Result, pairs: pd.DataFrame) -> str:
    sections = [
        "# Price model backtest",
        "",
        *[f"- {line}" for line in dataset.summary(pairs)],
        "- Errors on the dollar price; MAE in lira at each pair's rate.",
        "- `new`: pairs first seen in the test week (K15); `on sale`: every pair on sale in it.",
        "",
    ]
    titles = {
        "pooled": "Pooled over the folds",
        "folds": "By fold",
        "breakdown": "New pairs by series, condition and segment density",
        "intervals": "M2-ns: conformal intervals (coverage, and median width against the expected price)",
        "deals": "M2-ns: the deal rule K10 on the test week",
        "m0_fallback": "M0: level that priced each new pair",
        "m1_coefficients": "M1: coefficients (latest fold)",
    }
    for name, frame in result.tables().items():
        if not frame.empty:
            sections += [f"## {titles[name]}", "", table_markdown(frame), ""]
    return "\n".join(sections)


def write(result: Result, page: str, out: Path) -> list[Path]:
    tables = result.tables()
    for name, frame in tables.items():
        check_columns(name, frame)
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for name, frame in tables.items():
        path = out / f"{name}.csv"
        rounded(frame).to_csv(path, index=False)
        written.append(path)
    page_path = out / "backtest.md"
    page_path.write_text(page, encoding="utf-8")
    return [*written, page_path]


def interval_settings() -> IntervalSettings:
    """Plan 11.7 and K10 as config/settings.yaml (model) sets them."""
    from price_radar.config import load_settings

    model = load_settings().model
    return IntervalSettings(
        coverages=(float(model["valuation_coverage"]), float(model["deal_coverage"])),
        calibration_share=float(model["calibration_share"]),
        deal_coverage=float(model["deal_coverage"]),
        deal_min_discount=float(model["deal_min_discount"]),
    )


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m price_radar.model.backtest", description=__doc__.split("\n")[0])
    parser.add_argument("data", nargs="?", type=Path, default=dataset.DEFAULT_OUT)
    parser.add_argument("--folds", type=int, default=FOLDS)
    parser.add_argument("--models", nargs="+", choices=list(MODELS), default=list(DEFAULT_MODELS))
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--summary", type=Path, help="also append the page to this file (the job summary)")
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        pairs = dataset.offer_price_pairs(dataset.load(args.data))
        result = backtest(pairs, models=args.models, folds=args.folds, intervals=interval_settings())
        page = markdown(result, pairs)
        write(result, page, args.out)
    except (dataset.DatasetError, BacktestError) as err:
        print(err, file=sys.stderr)
        return 2
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as handle:
            handle.write(page + "\n")
    # the log too holds the headline tables, for networks that cannot download the artifact
    for frame in (result.pooled, result.intervals, result.deals):
        if not frame.empty:
            print(table_markdown(frame), end="\n\n")
    print(f"wrote the backtest of {len(result.folds['fold'].unique())} folds to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
