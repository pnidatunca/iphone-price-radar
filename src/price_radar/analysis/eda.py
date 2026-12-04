"""The exploratory analysis behind the price model (plan 11.1), shown in notebooks/eda.ipynb.

The notebook reads the extract python -m price_radar.model.dataset extract writes: one row per in-stock offer and
day, and the offer-price pairs built from it (one row per offer and price, the model's training rows). This module
turns them into tables of aggregates and draws the notebook's charts from those tables, so every figure is tested on
synthetic offers (tests/test_eda.py).

Nothing it returns identifies a seller or an offer (K12, K22). The seller id is read for one figure, the share of the
price the seller explains, and a table with a column of IDENTIFYING is refused before it is returned. The runner of
the notebook checks the executed notebook's outputs once more (price_radar.analysis.notebook).
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path

import numpy as np
import pandas as pd

from price_radar.analysis.run import IDENTIFYING
from price_radar.config import REPO_ROOT
from price_radar.model import dataset

DATA_VARIABLE = "RADAR_EDA_DATA"
DEFAULT_DATA = REPO_ROOT / dataset.DEFAULT_OUT
UNKNOWN = "unknown"
MIN_PAIRS = 30  # a comparison or a chart point with fewer pairs is left out
AGE_STEP = 0.5  # years: the age bins of the depreciation curve
REFERENCE_CONDITION = "Mükemmel"
REFERENCE_SIM = "physical"
CONDITION_ORDER = ("Premium+", "Mükemmel", "Premium", "Çok İyi", "İyi")
PRO_SERIES = ("Pro", "Pro Max")
FAMILIES = ("Pro and Pro Max", "the other series")
DAY_BINS = ((1, 1, "1 day"), (2, 3, "2-3 days"), (4, 7, "4-7 days"), (8, 14, "8-14 days"), (15, 30, "15-30 days"))
DENSITY_BINS = ((1, 1, "1"), (2, 4, "2-4"), (5, 9, "5-9"), (10, 19, "10-19"))
CHANGE_LIMIT = 30.0  # percent: larger price changes go to the end bins of the histogram
CHANGE_STEP = 2.5
# The features of the association matrix, with their names in the notebook. The age is in whole years.
FEATURES = {
    "model": "model",
    "generation": "generation",
    "series": "series",
    "storage_gb": "storage",
    "age": "age",
    "us_launch_price_usd": "US launch price",
    "condition_raw": "condition",
    "sim_type": "SIM",
    "color": "colour",
}
# The fixed effects added one at a time to explain the log price of a pair.
STEPS = (
    ("device (model and storage)", ("device_id",), "devices"),
    ("+ condition", ("segment_id",), "segments"),
    ("+ week first seen", ("segment_id", "week"), "weeks"),
    ("+ seller", ("segment_id", "week", "seller_id"), "sellers"),
)


class EdaError(RuntimeError):
    """A table would identify a seller or an offer."""


# -- data ---------------------------------------------------------------------------------------------------------


def data_path() -> Path:
    """The extract the notebook reads: RADAR_EDA_DATA, else the file the extract writes by default."""
    return Path(os.environ.get(DATA_VARIABLE) or DEFAULT_DATA)


def load(path: Path | None = None) -> tuple[pd.DataFrame, pd.DataFrame]:
    """The offer-days of the extract and their offer-price pairs."""
    daily = dataset.load(path or data_path())
    return daily, dataset.offer_price_pairs(daily)


def checked(name: str, table: pd.DataFrame) -> pd.DataFrame:
    names = {str(column) for column in table.columns} | {str(name) for name in table.index.names if name}
    if found := sorted(IDENTIFYING & names):
        raise EdaError(f"{name} has {', '.join(found)}, which identifies sellers or offers")
    return table


def kept(pairs: pd.DataFrame) -> pd.DataFrame:
    """The pairs the model trains and is tested on: outliers left out (plan 11.3)."""
    return pairs[~pairs["outlier"]]


def labels(values: pd.Series) -> pd.Series:
    return values.astype("string").fillna(UNKNOWN)


def week_of(days: pd.Series) -> pd.Series:
    """The Monday of each day's week."""
    return days.dt.to_period("W-SUN").dt.start_time


def family(series: pd.Series) -> pd.Series:
    return pd.Series(np.where(series.isin(PRO_SERIES), FAMILIES[0], FAMILIES[1]), index=series.index)


def storage_name(gb: float) -> str:
    return f"{int(gb) // 1024} TB" if gb >= 1024 else f"{int(gb)} GB"


def day(value: pd.Timestamp) -> str:
    return f"{value.day}.{value.month}.{value.year}"


def span(days: pd.Series | pd.Index) -> str:
    first, last = pd.Timestamp(days.min()), pd.Timestamp(days.max())
    head = f"{first.day}.{first.month}" if first.year == last.year else day(first)
    return f"{head}-{day(last)}"


def rounded(table: pd.DataFrame, digits: int = 1) -> pd.DataFrame:
    floats = table.select_dtypes("float").columns
    return table.assign(**{column: table[column].round(digits) for column in floats})


def binned(values: pd.Series, bins: Sequence[tuple[int, int, str]]) -> pd.Series:
    """The label of each value's bin; values above the last bin get "<last low>+"."""
    labels_ = pd.Series(f"{bins[-1][1] + 1}+", index=values.index, dtype="string")
    for low, high, label in reversed(bins):
        labels_[(values >= low) & (values <= high)] = label
    return labels_


def bin_order(bins: Sequence[tuple[int, int, str]]) -> list[str]:
    return [label for _, _, label in bins] + [f"{bins[-1][1] + 1}+"]


# -- what the extract holds ---------------------------------------------------------------------------------------


def overview(daily: pd.DataFrame, pairs: pd.DataFrame) -> pd.DataFrame:
    days = pd.DatetimeIndex(daily["snapshot_date"].unique()).sort_values()
    calendar = pd.date_range(days[0], days[-1])
    outliers = int(pairs["outlier"].sum())
    thin = kept(pairs)["thin"]
    rows = [
        ("Days", f"{span(days)}: {len(days)} of {len(calendar)} days collected"),
        ("Offer-days (rows of the extract)", f"{len(daily):,}"),
        ("Offers", f"{daily['offer_key'].nunique():,}"),
        ("Offer-price pairs", f"{len(pairs):,}"),
        ("Models", f"{daily['model'].nunique():,}"),
        ("Devices (model and storage)", f"{daily['device_id'].nunique():,}"),
        ("Sellers", f"{daily['seller_id'].nunique():,}"),
        ("Outlier pairs", f"{outliers:,} ({outliers / len(pairs):.2%})"),
        ("Pairs in thin segments (fewer than 5 offers in 7 days)", f"{int(thin.sum()):,} ({thin.mean():.1%})"),
    ]
    return checked("overview", pd.DataFrame(rows, columns=["", "value"]).set_index(""))


def missing(daily: pd.DataFrame) -> pd.DataFrame:
    """Missing values of each column the model reads (the identifying columns are never empty, and not shown)."""
    columns = [column for column in dataset.COLUMNS if column not in IDENTIFYING]
    counts = daily[columns].isna().sum()
    table = pd.DataFrame({"missing_rows": counts, "missing_pct": 100 * counts / len(daily)})
    table.index.name = "column"
    return checked("missing", rounded(table.sort_values("missing_rows", ascending=False), 2))


def supply(daily: pd.DataFrame, pairs: pd.DataFrame) -> pd.DataFrame:
    """Offers in stock, new pairs and the dollar's rate, day by day (no new pairs on the first day: all are new)."""
    by_day = daily.groupby("snapshot_date").agg(offers=("offer_key", "nunique"), usd_try=("usd_try", "median"))
    new = pairs.groupby("first_seen").size().rename("new_pairs").astype("float64")
    table = by_day.join(new).fillna({"new_pairs": 0.0})
    table.loc[table.index[0], "new_pairs"] = np.nan
    table.index.name = "day"
    return checked("supply", table)


def pair_weights(pairs: pd.DataFrame) -> pd.DataFrame:
    """Pairs by days on sale, with their share of the offer-days: why a pair, not an offer-day, is a training row."""
    bins = binned(pairs["days_seen"], DAY_BINS)
    table = pairs.groupby(bins).agg(pairs=("days_seen", "size"), offer_days=("days_seen", "sum"))
    table = table.reindex([label for label in bin_order(DAY_BINS) if label in table.index])
    table["share_of_pairs_pct"] = 100 * table["pairs"] / table["pairs"].sum()
    table["share_of_offer_days_pct"] = 100 * table["offer_days"] / table["offer_days"].sum()
    table.index.name = "on sale for"
    return checked("pair_weights", rounded(table))


def density(pairs: pd.DataFrame) -> pd.DataFrame:
    """Pairs by the offers of their segment in the 7 days up to their first day (K30: fewer than 5 is thin)."""
    rows = kept(pairs)
    bins = binned(rows["segment_offers"], DENSITY_BINS)
    table = rows.groupby(bins).size().rename("pairs").to_frame()
    table = table.reindex([label for label in bin_order(DENSITY_BINS) if label in table.index])
    table["share_pct"] = 100 * table["pairs"] / table["pairs"].sum()
    table["thin"] = [label in {"1", "2-4"} for label in table.index]
    table.index.name = "offers in the segment"
    return checked("density", rounded(table))


# -- the price ----------------------------------------------------------------------------------------------------


def price_shape(pairs: pd.DataFrame) -> pd.DataFrame:
    """Skewness of the price on three scales: the log of the dollar price is the model's target."""
    rows = kept(pairs)
    scales = {
        "price in lira": rows["price_tl"],
        "price in dollars": rows["price_usd"],
        "log of the dollar price": rows["log_price"],
    }
    table = pd.DataFrame(
        {
            "skewness": [values.skew() for values in scales.values()],
            "p90_to_p10": [values.quantile(0.9) / values.quantile(0.1) for values in scales.values()],
        },
        index=pd.Index(list(scales), name="scale"),
    )
    table.loc["log of the dollar price", "p90_to_p10"] = np.nan  # a ratio of logs means nothing
    return checked("price_shape", rounded(table, 2))


def day_effects(
    values: pd.Series, segment: pd.Series, day_: pd.Series, iterations: int = 200, tol: float = 1e-9
) -> pd.Series:
    """The day effects of values = segment effect + day effect + noise, by least squares (backfitting)."""
    effect = pd.Series(0.0, index=values.index)
    for _ in range(iterations):
        segment_effect = (values - effect).groupby(segment).transform("mean")
        updated = (values - segment_effect).groupby(day_).transform("mean")
        done = float((updated - effect).abs().max()) < tol
        effect = updated
        if done:
            break
    return effect.groupby(day_).first().sort_index()


def price_index(daily: pd.DataFrame) -> pd.DataFrame:
    """A price index of the same segments in lira and in dollars, and the dollar's rate, 100 on the first day.

    Each offer-day's log price is a segment effect plus a day effect; the index is the day effect, so segments that
    come and go do not move it.
    """
    rows = daily[~dataset.outliers(daily)]
    segment, day_ = rows["segment_id"], rows["snapshot_date"]
    table = pd.DataFrame(
        {
            "lira": day_effects(np.log(rows["price_tl"]), segment, day_),
            "dollar": day_effects(np.log(rows["price_tl"] / rows["usd_try"]), segment, day_),
            "rate": np.log(rows.groupby(day_)["usd_try"].median()),
        }
    )
    table = 100 * np.exp(table - table.iloc[0])
    table.index.name = "day"
    return checked("price_index", rounded(table, 2))


def monthly_change(index: pd.DataFrame) -> pd.Series:
    """The trend of each index column in percent per 30 days (a log-linear fit over the days)."""
    days = (index.index - index.index[0]).days.to_numpy(dtype="float64")
    slopes = {column: np.polyfit(days, np.log(index[column].to_numpy()), 1)[0] for column in index.columns}
    return pd.Series({column: round(100 * np.expm1(30 * slope), 1) for column, slope in slopes.items()})


def depreciation(pairs: pd.DataFrame, step: float = AGE_STEP, min_pairs: int = MIN_PAIRS) -> pd.DataFrame:
    """The price as a share of the US launch price, by age and series family: median and quartiles."""
    rows = kept(pairs)
    frame = pd.DataFrame(
        {
            "family": family(rows["series"]),
            "age_years": np.floor(rows["age_years"] / step) * step + step / 2,
            "ratio": rows["price_usd"] / rows["us_launch_price_usd"],
        }
    )
    grouped = frame.groupby(["family", "age_years"])["ratio"]
    table = pd.DataFrame(
        {
            "pairs": grouped.size(),
            "median": grouped.median(),
            "q25": grouped.quantile(0.25),
            "q75": grouped.quantile(0.75),
        }
    ).reset_index()
    return checked("depreciation", rounded(table[table["pairs"] >= min_pairs].reset_index(drop=True), 3))


def depreciation_fit(pairs: pd.DataFrame, min_pairs: int = MIN_PAIRS) -> pd.DataFrame:
    """A log-linear fit of the price to the launch price on age: the change per year of age."""
    rows = kept(pairs)
    groups = [("all series", rows), *((name, rows[family(rows["series"]) == name]) for name in FAMILIES)]
    records = []
    for name, group in groups:
        if len(group) < min_pairs or group["age_years"].max() - group["age_years"].min() < 1:
            continue
        y = np.log(group["price_usd"] / group["us_launch_price_usd"]).to_numpy()
        x = group["age_years"].to_numpy()
        slope, intercept = np.polyfit(x, y, 1)
        r2 = 1 - np.sum((y - (intercept + slope * x)) ** 2) / np.sum((y - y.mean()) ** 2)
        records.append(
            {
                "series": name,
                "pairs": len(group),
                "change_per_year_pct": 100 * np.expm1(slope),
                "ratio_at_1_year": np.exp(intercept + slope),
                "r2": r2,
            }
        )
    table = pd.DataFrame(records).set_index("series")
    table = table.round({"change_per_year_pct": 1, "ratio_at_1_year": 2, "r2": 2})
    return checked("depreciation_fit", table)


def relative_prices(
    pairs: pd.DataFrame,
    column: str,
    reference: str,
    *,
    within: Sequence[str] = ("device_id",),
    order: Sequence[str] = (),
    min_pairs: int = MIN_PAIRS,
) -> pd.DataFrame:
    """How much dearer or cheaper each value of `column` is than `reference`, within the same group and week.

    The median log price of each value is compared with the reference's in each group (a device, or a device and
    condition) and week where both are on sale; the differences are averaged, weighted by the smaller count of pairs.
    """
    rows = kept(pairs)
    frame = pd.DataFrame(
        {
            **{key: rows[key] for key in within},
            "week": week_of(rows["first_seen"]),
            "value": labels(rows[column]),
            "log_price": rows["log_price"],
        }
    )
    keys = [*within, "week"]
    medians = frame.groupby([*keys, "value"])["log_price"].agg(median="median", size="size").reset_index()
    references = medians[medians["value"] == reference].drop(columns="value")
    compared = medians[medians["value"] != reference].merge(references, on=keys, suffixes=("", "_ref"))
    compared["weight"] = np.minimum(compared["size"], compared["size_ref"])
    compared["weighted"] = compared["weight"] * (compared["median"] - compared["median_ref"])
    summed = compared.groupby("value").agg(
        groups=("weight", "size"), pairs_compared=("weight", "sum"), weighted=("weighted", "sum")
    )
    table = (100 * frame["value"].value_counts(normalize=True)).rename("share_of_pairs_pct").to_frame()
    table = table.join(summed[["groups", "pairs_compared"]])
    table["vs_reference_pct"] = 100 * np.expm1(summed["weighted"] / summed["pairs_compared"])
    table.loc[table["pairs_compared"] < min_pairs, "vs_reference_pct"] = np.nan
    if reference in table.index:
        table.loc[reference, "vs_reference_pct"] = 0.0
    table[["groups", "pairs_compared"]] = table[["groups", "pairs_compared"]].astype("Int64")
    if order:
        table = table.reindex([v for v in order if v in table.index] + [v for v in table.index if v not in order])
    table.index.name = FEATURES.get(column, column)
    return checked("relative_prices", rounded(table))


def storage_steps(pairs: pd.DataFrame, min_pairs: int = MIN_PAIRS) -> pd.DataFrame:
    """What the next storage up adds to the price of the same model and condition in the same week, against what it
    added to the US launch price."""
    rows = kept(pairs)
    frame = rows[["model", "condition_raw", "storage_gb", "log_price", "us_launch_price_usd"]].assign(
        week=week_of(rows["first_seen"])
    )
    keys = ["model", "condition_raw", "week"]
    sizes = (
        frame.groupby([*keys, "storage_gb"])
        .agg(median=("log_price", "median"), size=("log_price", "size"), launch=("us_launch_price_usd", "first"))
        .reset_index()
        .sort_values([*keys, "storage_gb"])
    )
    following = sizes.groupby(keys)[["storage_gb", "median", "size", "launch"]].shift(-1)
    steps = sizes.assign(
        to_gb=following["storage_gb"],
        step=following["median"] - sizes["median"],
        launch_step=np.log(following["launch"] / sizes["launch"]),
        weight=np.minimum(sizes["size"], following["size"]),
    ).dropna(subset=["to_gb"])
    steps["weighted"] = steps["weight"] * steps["step"]
    steps["weighted_launch"] = steps["weight"] * steps["launch_step"]
    summed = steps.groupby(["storage_gb", "to_gb"]).agg(
        groups=("weight", "size"),
        pairs_compared=("weight", "sum"),
        weighted=("weighted", "sum"),
        weighted_launch=("weighted_launch", "sum"),
    )
    summed = summed[summed["pairs_compared"] >= min_pairs]
    table = pd.DataFrame(
        {
            "groups": summed["groups"],
            "pairs_compared": summed["pairs_compared"].astype("int64"),
            "refurbished_pct": 100 * np.expm1(summed["weighted"] / summed["pairs_compared"]),
            "launch_pct": 100 * np.expm1(summed["weighted_launch"] / summed["pairs_compared"]),
        }
    )
    table.index = pd.Index([f"{storage_name(a)} → {storage_name(b)}" for a, b in summed.index], name="step")
    return checked("storage_steps", rounded(table))


# -- the features -------------------------------------------------------------------------------------------------


def cramers_v(x: pd.Series, y: pd.Series) -> float:
    """Cramér's V with the bias correction of Bergsma (2013): 0 unrelated, 1 one determines the other."""
    table = pd.crosstab(labels(x), labels(y)).to_numpy(dtype="float64")
    n = table.sum()
    r, k = table.shape
    if n < 2 or min(r, k) < 2:
        return float("nan")
    expected = np.outer(table.sum(axis=1), table.sum(axis=0)) / n
    phi2 = ((table - expected) ** 2 / expected).sum() / n
    phi2 = max(0.0, phi2 - (k - 1) * (r - 1) / (n - 1))
    r_, k_ = r - (r - 1) ** 2 / (n - 1), k - (k - 1) ** 2 / (n - 1)
    denominator = min(k_ - 1, r_ - 1)
    return float(np.sqrt(phi2 / denominator)) if denominator > 0 else float("nan")


def entropy(counts: pd.Series | np.ndarray) -> float:
    p = np.asarray(counts, dtype="float64")
    p = p[p > 0] / p.sum()
    return float(-(p * np.log(p)).sum())


def uncertainty(given: pd.Series, target: pd.Series) -> float:
    """Theil's U: the share of the target's entropy that knowing `given` removes (0 nothing, 1 all of it)."""
    joint = pd.crosstab(labels(given), labels(target))
    total = entropy(joint.sum(axis=0))
    if total == 0:
        return float("nan")
    n = joint.to_numpy().sum()
    conditional = sum(row.sum() / n * entropy(row) for _, row in joint.iterrows())
    return (total - conditional) / total


def feature_frame(pairs: pd.DataFrame) -> pd.DataFrame:
    rows = kept(pairs)
    return rows[[column for column in FEATURES if column != "age"]].assign(
        age=np.floor(rows["age_years"]).astype("int64")
    )


def associations(pairs: pd.DataFrame) -> pd.DataFrame:
    """Cramér's V of every two features (numeric ones as categories, the age in whole years)."""
    frame = feature_frame(pairs)
    names = list(FEATURES)
    values = [[1.0 if a == b else cramers_v(frame[a], frame[b]) for b in names] for a in names]
    labels_ = [FEATURES[name] for name in names]
    return checked("associations", pd.DataFrame(values, index=labels_, columns=labels_).round(2))


def colour_proxy(pairs: pd.DataFrame) -> pd.DataFrame:
    """How much the colour says about which phone it is."""
    rows = kept(pairs)
    colours = labels(rows["color"])
    named = colours != UNKNOWN
    generations = rows[named].groupby(colours[named])["generation"].nunique()
    single = generations[generations == 1].index
    on_one = colours[named].isin(single)
    records = [
        ("Colour names", f"{len(generations):,}"),
        ("Names found on one generation only", f"{len(single):,} ({len(single) / max(len(generations), 1):.0%})"),
        ("Pairs with such a colour", f"{on_one.mean():.0%}"),
        ("What the colour tells of the generation (Theil's U)", f"{uncertainty(colours, rows['generation']):.2f}"),
        ("... of the model", f"{uncertainty(colours, rows['model']):.2f}"),
        ("... and what the storage tells of the model", f"{uncertainty(rows['storage_gb'], rows['model']):.2f}"),
    ]
    return checked("colour_proxy", pd.DataFrame(records, columns=["", "value"]).set_index(""))


# -- the seller and time ------------------------------------------------------------------------------------------


def residual(values: pd.Series, factors: Sequence[pd.Series], iterations: int = 500, tol: float = 1e-8) -> pd.Series:
    """What is left of values once every factor's fixed effect is taken out (alternating projections)."""
    left = values - values.mean()
    for _ in range(iterations):
        before = left
        for factor in factors:
            left = left - left.groupby(factor).transform("mean")
        if len(factors) == 1 or float((before - left).abs().max()) < tol:
            break
    return left


def variance_shares(pairs: pd.DataFrame) -> pd.DataFrame:
    """The share of the log price's variance explained as the device, condition, week and seller are added.

    The seller ids are read here and nowhere else; the table holds their count only.
    """
    rows = kept(pairs)
    frame = rows[["device_id", "segment_id", "seller_id"]].assign(week=week_of(rows["first_seen"]))
    values = rows["log_price"]
    total = float(((values - values.mean()) ** 2).sum())
    records, explained = [], 0.0
    for name, factors, counted in STEPS:
        left = residual(values, [frame[factor] for factor in factors])
        r2 = 1 - float((left**2).sum()) / total
        records.append(
            {
                "step": name,
                "added": f"{frame[factors[-1]].nunique():,} {counted}",
                "r2_pct": 100 * r2,
                "of_the_rest_pct": 100 * (r2 - explained) / (1 - explained) if explained < 1 else np.nan,
                "residual_spread_pct": 100 * float(left.std()),
            }
        )
        explained = r2
    return checked("variance_shares", rounded(pd.DataFrame(records).set_index("step")))


def changes(pairs: pd.DataFrame) -> pd.DataFrame:
    """Each change of an offer's price: the percent change in lira and the days since the previous price was first
    seen (an offer back at a price it had before is not a new pair, so that return is not counted)."""
    rows = kept(pairs).sort_values(["offer_key", "first_seen"], kind="stable")
    by_offer = rows.groupby("offer_key")
    frame = pd.DataFrame(
        {
            "change_pct": 100 * (rows["price_tl"] / by_offer["price_tl"].shift() - 1),
            "days_since": (rows["first_seen"] - by_offer["first_seen"].shift()).dt.days,
        }
    )
    return frame.dropna().reset_index(drop=True)


def price_changes(pairs: pd.DataFrame) -> pd.DataFrame:
    rows = kept(pairs)
    found = changes(pairs)
    offers = rows["offer_key"].nunique()
    repriced = int((rows.groupby("offer_key").size() > 1).sum())
    down = found["change_pct"] < 0
    records = [
        ("Offers", f"{offers:,}"),
        ("Offers repriced at least once", f"{repriced:,} ({repriced / max(offers, 1):.0%})"),
        ("Price changes", f"{len(found):,}"),
        ("Of which cuts", f"{down.mean():.0%}"),
        ("Median cut", f"{found.loc[down, 'change_pct'].median():.1f}%"),
        ("Median rise", f"+{found.loc[~down, 'change_pct'].median():.1f}%"),
        ("Median days between two prices", f"{found['days_since'].median():.0f}"),
    ]
    return checked("price_changes", pd.DataFrame(records, columns=["", "value"]).set_index(""))


def change_bins(pairs: pd.DataFrame) -> pd.DataFrame:
    """The price changes in bins of 2.5 points; changes beyond ±30% fall in the end bins."""
    edges = np.arange(-CHANGE_LIMIT, CHANGE_LIMIT + CHANGE_STEP, CHANGE_STEP)
    values = changes(pairs)["change_pct"].clip(-CHANGE_LIMIT, CHANGE_LIMIT - 1e-9)
    counts, _ = np.histogram(values, bins=edges)
    return checked("change_bins", pd.DataFrame({"from_pct": edges[:-1], "to_pct": edges[1:], "changes": counts}))


def new_pairs_by_week(pairs: pd.DataFrame) -> pd.DataFrame:
    """A week's new pairs: new offers, and offers seen before at a new price (whose earlier price the model may
    have trained on, as it may in production). The first week is left out: every offer is new in it."""
    rows = kept(pairs).sort_values(["offer_key", "first_seen"], kind="stable")
    repriced = rows.groupby("offer_key").cumcount() > 0
    weeks = week_of(rows["first_seen"])
    table = pd.DataFrame({"new_offers": (~repriced).groupby(weeks).sum(), "repriced": repriced.groupby(weeks).sum()})
    first, last = pairs["first_seen"].min(), pairs["last_seen"].max()
    table["days"] = [  # the week's days within the extract: the last week may be short
        (min(week + pd.Timedelta(days=6), last) - max(week, first)).days + 1 for week in table.index
    ]
    table["repriced_pct"] = 100 * table["repriced"] / (table["new_offers"] + table["repriced"])
    table.index.name = "week"
    return checked("new_pairs_by_week", rounded(table.iloc[1:]))


# -- charts -------------------------------------------------------------------------------------------------------

# The blue ramp of the palette, light to dark, for one magnitude (the association matrix).
SEQUENTIAL = ("#cce3fd", "#84b9f3", "#338ced", "#1b64be", "#0e3d7e")
WHITE = "#ffffff"


def _theme():
    from price_radar.analysis.charts import THEMES

    return THEMES[0]


def _dates(ax) -> None:
    from matplotlib.dates import AutoDateLocator, DateFormatter

    ax.xaxis.set_major_locator(AutoDateLocator(minticks=4, maxticks=8))
    ax.xaxis.set_major_formatter(DateFormatter("%d.%m"))


def _grid(ax, theme, axis: str = "y") -> None:
    ax.grid(axis=axis, color=theme.grid, linewidth=0.8)


def chart_supply(table: pd.DataFrame):
    import matplotlib

    from price_radar.analysis.charts import RC, baseline, panels

    theme = _theme()
    with matplotlib.rc_context(RC):
        fig, (top, bottom) = panels(
            theme,
            4.8,
            "Offers in stock and new pairs, day by day",
            f"{span(table.index)} · a new pair is an offer at a price not seen before (every pair is new on day one)",
            rows=2,
            sharex=True,
        )
        top.plot(table.index, table["offers"], color=theme.series_1, linewidth=2)
        top.set_ylabel("offers in stock")
        top.set_ylim(0, table["offers"].max() * 1.1)
        bottom.bar(table.index, table["new_pairs"], width=0.8, color=theme.series_1)
        bottom.set_ylabel("new pairs")
        for ax in (top, bottom):
            _grid(ax, theme)
        baseline(bottom, theme)
        _dates(bottom)
    return fig


def chart_price_index(index: pd.DataFrame):
    import matplotlib

    from price_radar.analysis.charts import RC, figure, legend

    theme = _theme()
    lines = (
        ("lira", "Prices in lira", theme.series_2, "-"),
        ("dollar", "Prices in dollars", theme.series_1, "-"),
        ("rate", "The dollar in lira", theme.muted, "--"),
    )
    with matplotlib.rc_context(RC):
        fig, ax = figure(
            theme,
            3.8,
            "The same phones in lira and in dollars",
            f"{span(index.index)} · 100 on the first day · each segment's price against its own level",
        )
        _grid(ax, theme)
        ax.axhline(100, color=theme.axis, linewidth=0.8)
        handles = []
        for column, name, colour, dash in lines:
            (line,) = ax.plot(index.index, index[column], color=colour, linewidth=2, linestyle=dash, label=name)
            handles.append(line)
            last = index[column].iloc[-1]
            ax.annotate(
                f"{last:.1f}",
                (index.index[-1], last),
                xytext=(4, 0),
                textcoords="offset points",
                va="center",
                color=theme.ink_2,
                fontsize=8.5,
            )
        legend(ax, theme, handles)
        _dates(ax)
    return fig


def chart_price_shape(pairs: pd.DataFrame):
    import matplotlib
    from matplotlib.ticker import FuncFormatter, NullFormatter

    from price_radar.analysis.charts import RC, baseline, panels

    theme = _theme()
    prices = kept(pairs)["price_usd"]
    with matplotlib.rc_context(RC):
        fig, (left, right) = panels(
            theme,
            3.4,
            "The dollar price of a pair, on two scales",
            f"{len(prices):,} pairs, outliers left out · the model learns the log of the price",
            cols=2,
        )
        left.hist(prices, bins=40, color=theme.series_1, edgecolor=theme.surface, linewidth=0.5)
        left.set_xlabel("price in dollars")
        right.hist(
            prices, bins=np.geomspace(prices.min(), prices.max(), 41), color=theme.series_1,
            edgecolor=theme.surface, linewidth=0.5,
        )  # fmt: skip
        right.set_xscale("log")
        right.set_xlabel("price in dollars, log scale")
        steps = (100, 150, 200, 300, 500, 700, 1000, 1500, 2000, 3000)
        ticks = [t for t in steps if prices.min() <= t <= prices.max()]
        right.set_xticks(ticks)
        right.xaxis.set_minor_formatter(NullFormatter())
        dollars = FuncFormatter(lambda v, _: f"${v:,.0f}")
        for ax in (left, right):
            ax.xaxis.set_major_formatter(dollars)
            ax.set_ylabel("pairs")
            _grid(ax, theme)
            baseline(ax, theme)
    return fig


def chart_pair_weights(table: pd.DataFrame):
    import matplotlib
    from matplotlib.patches import Patch

    from price_radar.analysis.charts import RC, figure, legend

    theme = _theme()
    y = np.arange(len(table))
    with matplotlib.rc_context(RC):
        fig, ax = figure(
            theme,
            1.6 + 0.42 * len(table),
            "Long-lived pairs fill the offer-days",
            "Share of the pairs and of the offer-days, by how long a pair was on sale",
        )
        _grid(ax, theme, "x")
        for offset, column, colour in (
            (-0.2, "share_of_pairs_pct", theme.series_1),
            (0.2, "share_of_offer_days_pct", theme.series_2),
        ):
            ax.barh(y + offset, table[column], height=0.38, color=colour, edgecolor=theme.surface, linewidth=1)
        ax.set_yticks(y, table.index, color=theme.ink)
        ax.set_ylim(len(table) - 0.5, -0.5)
        ax.xaxis.set_major_formatter(lambda v, _: f"{v:.0f}%")
        legend(ax, theme, [Patch(color=theme.series_1, label="pairs"), Patch(color=theme.series_2, label="offer-days")])
    return fig


def chart_depreciation(table: pd.DataFrame):
    import matplotlib
    from matplotlib.lines import Line2D

    from price_radar.analysis.charts import RC, figure, legend

    theme = _theme()
    colours = {FAMILIES[0]: theme.series_1, FAMILIES[1]: theme.series_2}
    with matplotlib.rc_context(RC):
        fig, ax = figure(
            theme,
            4.0,
            "What a refurbished iPhone keeps of its US launch price",
            f"Median by half year of age, quartiles shaded · bins with at least {MIN_PAIRS} pairs",
        )
        _grid(ax, theme)
        handles = []
        for name, colour in colours.items():
            rows = table[table["family"] == name]
            if rows.empty:
                continue
            ax.fill_between(rows["age_years"], 100 * rows["q25"], 100 * rows["q75"], color=colour, alpha=0.15, lw=0)
            ax.plot(rows["age_years"], 100 * rows["median"], color=colour, linewidth=2, marker="o", markersize=4)
            handles.append(Line2D([], [], color=colour, linewidth=2, label=name))
        ax.set_xlabel("age in years")
        ax.yaxis.set_major_formatter(lambda v, _: f"{v:.0f}%")
        ax.set_ylim(bottom=0)
        legend(ax, theme, handles)
    return fig


def chart_relative(table: pd.DataFrame, title: str, reference: str, basis: str = "device"):
    import matplotlib

    from price_radar.analysis.charts import RC, figure, pct, signed_ticks, tip_labels

    theme = _theme()
    rows = table.dropna(subset=["vs_reference_pct"])
    values = rows["vs_reference_pct"].tolist()
    with matplotlib.rc_context(RC):
        fig, ax = figure(
            theme,
            1.5 + 0.4 * len(rows),
            title,
            f"Against {reference} on the same {basis} in the same week · median prices",
        )
        _grid(ax, theme, "x")
        ax.axvline(0, color=theme.axis, linewidth=0.8)
        ax.barh(range(len(rows)), values, height=0.6, color=theme.series_1, zorder=2)
        tip_labels(
            ax,
            theme,
            [
                (i, v, "reference" if name == reference else pct(v))
                for i, (name, v) in enumerate(zip(rows.index, values, strict=True))
            ],
        )
        ax.set_yticks(range(len(rows)), rows.index, color=theme.ink)
        ax.set_ylim(len(rows) - 0.5, -0.5)
        low, high = min(0, *values), max(0, *values)
        pad = max(high - low, 1) * 0.2
        ax.set_xlim(low - pad, high + pad)
        signed_ticks(ax)
    return fig


def chart_storage(table: pd.DataFrame):
    import matplotlib
    from matplotlib.patches import Patch

    from price_radar.analysis.charts import RC, figure, legend, pct

    theme = _theme()
    y = np.arange(len(table))
    with matplotlib.rc_context(RC):
        fig, ax = figure(
            theme,
            1.6 + 0.48 * len(table),
            "What the next storage up adds",
            "Same model and condition in the same week, against the step in the US launch price",
        )
        _grid(ax, theme, "x")
        for offset, column, colour in (
            (-0.2, "refurbished_pct", theme.series_1),
            (0.2, "launch_pct", theme.series_2),
        ):
            ax.barh(y + offset, table[column], height=0.38, color=colour, edgecolor=theme.surface, linewidth=1)
        ax.set_yticks(y, table.index, color=theme.ink)
        ax.set_ylim(len(table) - 0.5, -0.5)
        ax.xaxis.set_major_formatter(lambda v, _: pct(v, digits=0))
        legend(
            ax,
            theme,
            [Patch(color=theme.series_1, label="refurbished price"), Patch(color=theme.series_2, label="US launch")],
        )
    return fig


def chart_associations(matrix: pd.DataFrame):
    import matplotlib
    from matplotlib.colors import LinearSegmentedColormap

    from price_radar.analysis.charts import RC, figure

    theme = _theme()
    ramp = LinearSegmentedColormap.from_list("blue", SEQUENTIAL)
    values = matrix.to_numpy(dtype="float64")
    with matplotlib.rc_context(RC):
        fig, ax = figure(
            theme,
            6.4,
            "How much the features say about each other",
            "Cramér's V, bias-corrected: 0 unrelated, 1 one determines the other",
        )
        ax.imshow(values, cmap=ramp, vmin=0, vmax=1)
        for i in range(values.shape[0]):
            for j in range(values.shape[1]):
                if np.isnan(values[i, j]):
                    continue
                ink = WHITE if values[i, j] >= 0.55 else theme.ink
                ax.text(j, i, f"{values[i, j]:.2f}", ha="center", va="center", color=ink, fontsize=8)
        ax.set_xticks(range(len(matrix.columns)), matrix.columns, rotation=40, ha="right", color=theme.ink)
        ax.set_yticks(range(len(matrix.index)), matrix.index, color=theme.ink)
    return fig


def chart_variance(table: pd.DataFrame):
    import matplotlib

    from price_radar.analysis.charts import RC, figure, pct, tip_labels

    theme = _theme()
    values = table["r2_pct"].tolist()
    with matplotlib.rc_context(RC):
        fig, ax = figure(
            theme,
            1.5 + 0.42 * len(table),
            "How much of the price each step explains",
            "Share of the log price's variance, fixed effects added one at a time",
        )
        _grid(ax, theme, "x")
        ax.barh(range(len(table)), values, height=0.6, color=theme.series_1, zorder=2)
        tip_labels(ax, theme, [(i, v, pct(v, signed=False)) for i, v in enumerate(values)])
        ax.set_yticks(range(len(table)), table.index, color=theme.ink)
        ax.set_ylim(len(table) - 0.5, -0.5)
        ax.set_xlim(0, 110)
        ax.xaxis.set_major_formatter(lambda v, _: f"{v:.0f}%")
    return fig


def chart_price_changes(bins: pd.DataFrame):
    import matplotlib
    from matplotlib.patches import Patch

    from price_radar.analysis.charts import RC, baseline, figure, legend, pct

    theme = _theme()
    centres = (bins["from_pct"] + bins["to_pct"]) / 2
    colours = [theme.below if centre < 0 else theme.above for centre in centres]
    with matplotlib.rc_context(RC):
        fig, ax = figure(
            theme,
            3.4,
            "How offers change their price",
            f"Price changes in lira, {CHANGE_STEP:g}-point bins · beyond ±{CHANGE_LIMIT:.0f}% in the end bins",
        )
        _grid(ax, theme)
        ax.bar(centres, bins["changes"], width=CHANGE_STEP * 0.9, color=colours)
        ax.xaxis.set_major_formatter(lambda v, _: pct(v, digits=0))
        ax.set_ylabel("price changes")
        baseline(ax, theme)
        legend(ax, theme, [Patch(color=theme.below, label="cut"), Patch(color=theme.above, label="rise")])
    return fig


def chart_new_pairs(table: pd.DataFrame):
    import matplotlib
    from matplotlib.patches import Patch

    from price_radar.analysis.charts import RC, baseline, figure, legend

    theme = _theme()
    x = np.arange(len(table))
    with matplotlib.rc_context(RC):
        fig, ax = figure(
            theme,
            3.4,
            "What a week's new pairs are",
            "New offers, and offers seen before at a new price · week starting on the Monday shown",
        )
        _grid(ax, theme)
        ax.bar(x, table["new_offers"], width=0.7, color=theme.series_1, edgecolor=theme.surface, linewidth=1)
        ax.bar(
            x, table["repriced"], width=0.7, bottom=table["new_offers"], color=theme.series_2,
            edgecolor=theme.surface, linewidth=1,
        )  # fmt: skip
        ax.set_xticks(x, [f"{week.day}.{week.month}" for week in table.index])
        ax.set_ylabel("new pairs")
        baseline(ax, theme)
        legend(
            ax, theme, [Patch(color=theme.series_1, label="new offers"), Patch(color=theme.series_2, label="repriced")]
        )
    return fig
