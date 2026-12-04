"""The price models of plan 11.5 and the intervals of plan 11.7.

All learn from offer-price pairs (price_radar.model.dataset) and predict the log of a pair's dollar price (plan 11.2):
M0, the baseline (segment medians); M1, the log-linear hedonic model, for coefficients one can read; M2-ns, gradient
boosted trees (LightGBM) with monotonic constraints, the production model (K16); and M2, the same with the seller, for
seller premiums only. ConformalInterval puts an interval around a price: quantile models of M2-ns's form, widened on a
calibration set until the share asked for of pairs falls inside (conformalised quantile regression).
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Protocol

import lightgbm as lgb
import numpy as np
import pandas as pd

PRO_SERIES = ("Pro", "Pro Max")
REFERENCE_CONDITION = "Mükemmel"  # the dbt var reference_condition


class Model(Protocol):
    name: str

    def fit(self, train: pd.DataFrame, cutoff: pd.Timestamp) -> Model: ...

    def predict(self, rows: pd.DataFrame) -> np.ndarray: ...


@dataclass
class SegmentMedian:
    """M0: the median log price of the segment's pairs first seen in the `window_days` days before the cutoff.

    A segment with no such pair falls back to its whole history, then to its device (model and storage, any
    condition), then to its model, then to all pairs. `levels_used` says which level priced each row of the last
    prediction.
    """

    window_days: int = 30
    name: str = "M0"
    levels: list[tuple[str, str, pd.Series]] = field(default_factory=list)
    overall: float = math.nan
    levels_used: pd.Series | None = None

    def fit(self, train: pd.DataFrame, cutoff: pd.Timestamp) -> SegmentMedian:
        recent = train[train["first_seen"] >= cutoff - pd.Timedelta(days=self.window_days)]
        self.levels = [
            ("segment", "segment_id", recent.groupby("segment_id")["log_price"].median()),
            ("segment, earlier", "segment_id", train.groupby("segment_id")["log_price"].median()),
            ("device", "device_id", train.groupby("device_id")["log_price"].median()),
            ("model", "model", train.groupby("model")["log_price"].median()),
        ]
        self.overall = float(train["log_price"].median())
        return self

    def predict(self, rows: pd.DataFrame) -> np.ndarray:
        prediction = pd.Series(np.nan, index=rows.index, dtype="float64")
        used = pd.Series("all pairs", index=rows.index, dtype="object")
        for level, key, medians in self.levels:
            open_rows = prediction.isna()
            if not open_rows.any():
                break
            found = rows.loc[open_rows, key].astype("object").map(medians).astype("float64").dropna()
            prediction.loc[found.index] = found
            used.loc[found.index] = level
        self.levels_used = used
        return prediction.fillna(self.overall).to_numpy()


@dataclass
class LogLinear:
    """M1: least squares of the log dollar price on the pair's features (plan 11.4), for coefficients one can read.

    Terms: age in years, the log of the US launch price, log2 of the storage, Pro and Pro Max models, each condition
    against Mükemmel, and eSIM. The launch price term is an elasticity: 0.9 means a launch price 10% higher goes with
    a price about 9% higher. For the others exp(coefficient) - 1 is the change in price for one more year, for double
    the storage at the same launch price, or against the reference. Dummies for every series would fit a little
    better but share what the launch price says, which turns its coefficient meaningless (negative on 12.10-7.11);
    prediction is the job of M2. A tiny ridge keeps the solution unique when two terms coincide in the data.
    """

    ridge: float = 1e-6
    name: str = "M1"
    condition_levels: tuple[str, ...] = ()
    terms: tuple[str, ...] = ()
    coef: np.ndarray | None = None

    def design(self, rows: pd.DataFrame) -> pd.DataFrame:
        columns: dict[str, object] = {
            "intercept": 1.0,
            "age_years": rows["age_years"].to_numpy(dtype="float64"),
            "log_launch_price": np.log(rows["us_launch_price_usd"].to_numpy(dtype="float64")),
            "log2_storage": np.log2(rows["storage_gb"].to_numpy(dtype="float64")),
            "pro": rows["series"].astype("object").isin(PRO_SERIES).to_numpy(dtype="float64"),
        }
        condition = rows["condition_raw"].astype("object").to_numpy()
        for level in self.condition_levels:
            columns[f"condition: {level}"] = (condition == level).astype("float64")
        columns["esim"] = (rows["sim_type"].astype("object").to_numpy() == "esim").astype("float64")
        return pd.DataFrame(columns, index=rows.index)

    def fit(self, train: pd.DataFrame, cutoff: pd.Timestamp | None = None) -> LogLinear:
        self.condition_levels = tuple(sorted(set(train["condition_raw"].dropna()) - {REFERENCE_CONDITION}))
        x = self.design(train)
        self.terms = tuple(x.columns)
        x_values = x.to_numpy()
        penalty = np.eye(len(self.terms)) * self.ridge * len(train)
        penalty[0, 0] = 0.0  # the intercept is not shrunk
        self.coef = np.linalg.solve(x_values.T @ x_values + penalty, x_values.T @ train["log_price"].to_numpy())
        return self

    def predict(self, rows: pd.DataFrame) -> np.ndarray:
        if self.coef is None:
            raise RuntimeError("fit the model first")
        return self.design(rows).to_numpy() @ self.coef

    def coefficients(self) -> pd.DataFrame:
        if self.coef is None:
            raise RuntimeError("fit the model first")
        frame = pd.DataFrame({"term": self.terms, "coefficient": self.coef})
        multiplicative = ~frame["term"].isin(["intercept", "log_launch_price"])
        frame["effect_pct"] = np.where(multiplicative, 100 * np.expm1(frame["coefficient"]), np.nan)
        return frame


# M2-ns's features (plan 11.4). Trees need no log: age in years, storage and the US launch price as they are. The
# constraints keep what is known from being unlearned on thin data: an older phone is not dearer, nor is one with more
# storage or a dearer launch price, all else equal. The condition is a category, not the common scale: Getmobil's
# Premium+, Mükemmel and Premium share one level (ref.condition_map) but differ in price. Generation is left free.
# The colour is left out (LEFT_OUT): colour names belong to one model each, so SHAP found the colour standing in for
# which phone it is (a mean effect of 11%, second to age), and without it the backtest gave the same error with less
# bias (4.12.2026). The drift report still compares it.
NUMERIC = ("generation", "storage_gb", "age_years", "us_launch_price_usd")
CATEGORICAL = ("series", "condition_raw", "sim_type", "color")
SELLER = "seller_id"  # M2 only (K16)
MONOTONE = {"storage_gb": 1, "age_years": -1, "us_launch_price_usd": 1}
LEFT_OUT = ("color",)
PARAMS: dict[str, Any] = {
    "learning_rate": 0.05,
    "num_leaves": 31,
    "min_data_in_leaf": 20,
    "lambda_l2": 1.0,
    "cat_smooth": 10.0,
    "seed": 7,
    "deterministic": True,
    "force_row_wise": True,
    "num_threads": 1,
    "verbosity": -1,
}
ROUNDS = 500


def recency_weights(
    train: pd.DataFrame, cutoff: pd.Timestamp | None, half_life_days: float | None
) -> np.ndarray | None:
    """Weights halving every `half_life_days` days before the cutoff; None (equal weights) without a half-life."""
    if half_life_days is None:
        return None
    if cutoff is None:
        raise ValueError("recency weights need the cutoff")
    days = (cutoff - train["first_seen"]).dt.days.to_numpy(dtype="float64")
    return np.power(0.5, np.clip(days, 0, None) / half_life_days)


@dataclass
class Boosted:
    """M2-ns (the default) and M2: LightGBM on the pair's features with monotonic constraints (plan 11.4-11.5).

    `objective` is LightGBM's: "regression" fits the mean log price, "quantile" the quantile `alpha` (the bounds of
    ConformalInterval). LightGBM refuses monotonic constraints with the quantile objective (and with the median's,
    "regression_l1"), so the bounds go without them; the conformal step does not need them. A category the training
    pairs lack (a new colour, an unseen seller) is treated as missing.

    With `half_life_days`, a pair first seen that many days before the cutoff weighs half as much as one seen on it:
    prices drift (the index fell about 3% a month in November 2026), and recent pairs say more about the next week.
    `drop` names the features left out: the colour by default (see LEFT_OUT).
    """

    seller: bool = False
    name: str = "M2-ns"
    objective: str = "regression"
    alpha: float | None = None
    rounds: int = ROUNDS
    half_life_days: float | None = None
    drop: tuple[str, ...] = LEFT_OUT
    booster: lgb.Booster | None = None
    categories: dict[str, list[str]] = field(default_factory=dict)

    @property
    def numeric(self) -> tuple[str, ...]:
        return tuple(c for c in NUMERIC if c not in self.drop)

    @property
    def categorical(self) -> tuple[str, ...]:
        names = (*CATEGORICAL, SELLER) if self.seller else CATEGORICAL
        return tuple(c for c in names if c not in self.drop)

    def matrix(self, rows: pd.DataFrame) -> pd.DataFrame:
        x = rows.loc[:, list(self.numeric)].astype("float64")
        for column in self.categorical:
            values = rows[column].astype("object")
            known = values.where(values.isin(self.categories[column]))  # an unseen category becomes missing
            x[column] = pd.Categorical(known, categories=self.categories[column])
        return x

    def fit(self, train: pd.DataFrame, cutoff: pd.Timestamp | None = None) -> Boosted:
        self.categories = {c: sorted(train[c].dropna().astype("object").unique()) for c in self.categorical}
        x = self.matrix(train)
        params: dict[str, Any] = {**PARAMS, "objective": self.objective}
        if self.objective == "quantile":
            params["alpha"] = self.alpha
        else:
            params["monotone_constraints"] = [MONOTONE.get(column, 0) for column in x.columns]
        data = lgb.Dataset(
            x,
            label=train["log_price"].to_numpy(),
            weight=recency_weights(train, cutoff, self.half_life_days),
            categorical_feature=list(self.categorical),
        )
        self.booster = lgb.train(params, data, num_boost_round=self.rounds)
        return self

    def predict(self, rows: pd.DataFrame) -> np.ndarray:
        if self.booster is None:
            raise RuntimeError("fit the model first")
        return np.asarray(self.booster.predict(self.matrix(rows)), dtype="float64")

    def to_dict(self) -> dict[str, Any]:
        """The fitted model as plain data: its settings, categories and trees in LightGBM's text format (no pickle)."""
        if self.booster is None:
            raise RuntimeError("fit the model first")
        return {
            "name": self.name,
            "seller": self.seller,
            "objective": self.objective,
            "alpha": self.alpha,
            "rounds": self.rounds,
            "half_life_days": self.half_life_days,
            "drop": list(self.drop),
            "categories": self.categories,
            "booster": self.booster.model_to_string(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Boosted:
        model = cls(**{key: data[key] for key in ("name", "seller", "objective", "alpha", "rounds", "half_life_days")})
        model.drop = tuple(data.get("drop", ()))  # files written before 4.12.2026 read every feature
        model.categories = {column: list(values) for column, values in data["categories"].items()}
        model.booster = lgb.Booster(model_str=data["booster"])
        return model


@dataclass
class ConformalInterval:
    """An interval for the log price that holds a share `coverage` of new pairs (plan 11.7, CQR).

    Two quantile models of M2-ns's form give a lower and an upper bound ((1 - coverage) / 2 on each side). On a
    calibration set the models never saw, each pair's score is how far it falls outside its bounds (negative when
    inside); the bounds are widened by the score that ceil((n + 1) * coverage) of the n scores do not exceed. That
    keeps coverage on new pairs at least `coverage` whenever they are exchangeable with the calibration pairs, however
    good or bad the quantile models are.
    """

    coverage: float
    rounds: int = ROUNDS
    half_life_days: float | None = None  # weights of the quantile models, counted back from the calibration's start
    lower: Boosted | None = None
    upper: Boosted | None = None
    margin: float = math.nan

    def fit(self, train: pd.DataFrame, calibration: pd.DataFrame) -> ConformalInterval:
        if calibration.empty:
            raise ValueError("the interval needs calibration pairs")
        tail = (1 - self.coverage) / 2
        start = calibration["first_seen"].min() if self.half_life_days is not None else None
        bounds = {"objective": "quantile", "rounds": self.rounds, "half_life_days": self.half_life_days}
        self.lower = Boosted(alpha=tail, **bounds).fit(train, start)
        self.upper = Boosted(alpha=1 - tail, **bounds).fit(train, start)
        actual = calibration["log_price"].to_numpy(dtype="float64")
        scores = np.maximum(self.lower.predict(calibration) - actual, actual - self.upper.predict(calibration))
        level = min(1.0, math.ceil((len(scores) + 1) * self.coverage) / len(scores))
        self.margin = float(np.quantile(scores, level, method="higher"))
        return self

    def predict(self, rows: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
        if self.lower is None or self.upper is None:
            raise RuntimeError("fit the interval first")
        lower, upper = self.lower.predict(rows) - self.margin, self.upper.predict(rows) + self.margin
        return np.minimum(lower, upper), np.maximum(lower, upper)

    def to_dict(self) -> dict[str, Any]:
        if self.lower is None or self.upper is None:
            raise RuntimeError("fit the interval first")
        return {
            "coverage": self.coverage,
            "rounds": self.rounds,
            "half_life_days": self.half_life_days,
            "margin": self.margin,
            "lower": self.lower.to_dict(),
            "upper": self.upper.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ConformalInterval:
        interval = cls(data["coverage"], rounds=data["rounds"], half_life_days=data["half_life_days"])
        interval.margin = float(data["margin"])
        interval.lower, interval.upper = Boosted.from_dict(data["lower"]), Boosted.from_dict(data["upper"])
        return interval


MODELS: dict[str, Callable[[], Model]] = {
    "M0": SegmentMedian,
    "M1": LogLinear,
    "M2-ns": Boosted,
    "M2-ns-recent": partial(Boosted, half_life_days=21.0, name="M2-ns-recent"),  # an experiment
    "M2-ns-colour": partial(Boosted, drop=(), name="M2-ns-colour"),  # the experiment of 4.12.2026: with the colour
    "M2": partial(Boosted, seller=True, name="M2"),
}
