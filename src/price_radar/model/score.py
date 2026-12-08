"""Nightly scoring with the champion (plan 11.7, 12.1, 12.4): every in-stock offer of the day gets its expected price,
its intervals and its deal flag, and the model's fresh error is measured.

    python -m price_radar.model.score [--day YYYY-MM-DD] [--summary FILE] [--annotate]
                                      [--notify always|problems|never]

The day (default: the latest in core.fct_offer_daily) and the 29 days before it are read read-only. Each offer of the
day is priced by the champion of ml.model_versions (price_radar.model.production), whose file is read from the
private DagsHub storage and checked against its SHA-256. The expected price and the bounds of the 80% and 95%
intervals are in dollars, turned into lira at the day's rate. A deal (K10) is an offer below the 95% interval's lower
bound and at least `model.deal_min_discount` below its expected price, and not an outlier (plan 9). An offer in a
segment with fewer than 5 offers in the last 7 days is marked thin and stays listed (K30). Each deal keeps its
explanation (plan 11.9, price_radar.model.explain): the base price and every feature's effect on the expected price.
The day's rows replace any earlier scoring of it in ml.offer_scores (kept 30 days by the retention step).

Valuations (plan 13, the Valuation page): every device and condition on sale in the 30 days up to the day is priced as
a typical offer of its segment: the segment's most common colour and SIM type, the device's age on the day, the day's
rate. Its expected price, 80% interval and explanation replace the day's rows in ml.valuations, so the app shows a
valuation without the model.

Fresh error (plan 12.4): the offer-price pairs first seen that day are priced by the champion before any model has
trained on them, so their error is measured, not estimated. The day's figures go to ops.model_monitoring. A problem is
reported when the 7-day mean MAPE exceeds 1.5 times the champion's MAPE on its test week, or when the day has more
than three times the deals of the median of the 14 days before (and more than 10): a sudden jump in deals usually
means a data or matching error.

The job summary holds counts only. The Telegram message adds the day's five largest deals by model, storage and
condition, never a seller (K22).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from price_radar.model import dataset, explain
from price_radar.model.backtest import IntervalSettings, errors, interval_settings
from price_radar.model.production import Bundle, Versions, load_champion
from price_radar.storage.model_tables import SCORES_DDL, VALUATIONS_DDL

log = logging.getLogger(__name__)

WINDOW_DAYS = 30  # read back for new pairs and segment density
FRESH_ERROR_FACTOR = 1.5  # plan 12.4
FRESH_ERROR_DAYS = 7
DEAL_JUMP_FACTOR = 3.0
DEAL_JUMP_MIN = 10
DEAL_BASE_DAYS = 14

SCORE_COLUMNS = (
    "snapshot_date",
    "offer_key",
    "platform",
    "model_version",
    "price_tl",
    "expected_price_tl",
    "low_80_tl",
    "high_80_tl",
    "low_95_tl",
    "high_95_tl",
    "deal_score",
    "is_deal",
    "thin_segment",
    "outlier",
    "explanation",
)
VALUATION_COLUMNS = (
    "snapshot_date",
    "device_id",
    "condition_raw",
    "model",
    "storage_gb",
    "generation",
    "series",
    "color",
    "sim_type",
    "offers_30d",
    "model_version",
    "usd_try",
    "expected_price_tl",
    "low_80_tl",
    "high_80_tl",
    "explanation",
)
DEVICE_COLUMNS = ("model", "storage_gb", "generation", "series", "release_date", "us_launch_price_usd")


class ScoreError(RuntimeError):
    """A failure whose message is safe to show."""


@dataclass
class Scored:
    day: date
    version: str
    scores: pd.DataFrame  # one row per offer of the day, the columns of ml.offer_scores (and the device for messages)
    fresh: dict[str, float]  # the champion's errors and coverage on the pairs first seen that day
    problems: list[str] = field(default_factory=list)
    valuations: pd.DataFrame = field(default_factory=lambda: pd.DataFrame(columns=list(VALUATION_COLUMNS)))

    @property
    def deals(self) -> pd.DataFrame:
        return self.scores[self.scores["is_deal"]]


def score_day(daily: pd.DataFrame, day: pd.Timestamp, bundle: Bundle, rule: IntervalSettings) -> Scored:
    """Score the offers of `day` in `daily` (the window up to it) and measure the fresh error."""
    daily = daily.sort_values(["snapshot_date", "offer_key"], kind="stable").reset_index(drop=True)
    daily["outlier"] = dataset.outliers(daily)
    today = daily[daily["snapshot_date"] == day].copy()
    if today.empty:
        raise ScoreError(f"no in-stock offers on {day:%d.%m.%Y}")
    week = daily[daily["snapshot_date"] > day - pd.Timedelta(days=dataset.DENSITY_DAYS)]
    density = dataset.segment_offers(week)
    density = density[density["snapshot_date"] == day].set_index("segment_id")["segment_offers"]
    today["thin_segment"] = today["segment_id"].map(density).fillna(0).to_numpy() < dataset.THIN_OFFERS
    today["age_years"] = today["device_age_days"] / 365.25
    predicted = bundle.predict(today)
    rate = today["usd_try"].to_numpy(dtype="float64")
    expected = np.exp(predicted["expected"].to_numpy()) * rate
    price = today["price_tl"].to_numpy(dtype="float64")
    scores = pd.DataFrame(
        {
            "snapshot_date": day.date(),
            "offer_key": today["offer_key"].astype(str).to_numpy(),
            "platform": dataset.PLATFORM,
            "model_version": bundle.version,
            "price_tl": price,
            "expected_price_tl": expected.round(2),
            "deal_score": ((expected - price) / expected).round(4),
            "thin_segment": today["thin_segment"].to_numpy(dtype=bool),
            "outlier": today["outlier"].to_numpy(dtype=bool),
            "model": today["model"].astype(str).to_numpy(),
            "storage_gb": today["storage_gb"].to_numpy(),
            "condition_raw": today["condition_raw"].astype(str).to_numpy(),
        }
    )
    for key in (80, 95):
        for side in ("lower", "upper"):
            column = f"{side}_{key}"
            bound = (np.exp(predicted[column].to_numpy()) * rate).round(2) if column in predicted else np.nan
            scores[f"{'low' if side == 'lower' else 'high'}_{key}_tl"] = bound
    deal_key = round(100 * rule.deal_coverage)
    scores["is_deal"] = (
        (scores["price_tl"] < scores[f"low_{deal_key}_tl"])
        & (scores["deal_score"] >= rule.deal_min_discount)
        & ~scores["outlier"]
    )
    deals = scores["is_deal"].to_numpy()
    scores["explanation"] = None
    if deals.any():
        texts = []
        for item, usd_try in zip(explain.explanations(bundle.model, today[deals]), rate[deals], strict=True):
            item["base_tl"] = round(item["base_usd"] * float(usd_try))
            texts.append(json.dumps(item, ensure_ascii=False))
        scores.loc[deals, "explanation"] = texts
    graded = valuations(daily, day, bundle)
    return Scored(day.date(), bundle.version, scores, fresh_error(daily, day, bundle), valuations=graded)


def most_common(values: pd.Series) -> Any:
    """The most frequent value (the first in sort order on a tie), or None."""
    counts = values.dropna().astype("object").value_counts()
    return None if counts.empty else sorted(counts[counts == counts.max()].index)[0]


def valuations(daily: pd.DataFrame, day: pd.Timestamp, bundle: Bundle) -> pd.DataFrame:
    """Every device and condition on sale in `daily` (the window up to `day`), priced as a typical offer of its
    segment: its most common colour and SIM type, the device's age on `day` and the day's rate (plan 13)."""
    window = daily[~dataset.outliers(daily)]
    keys = ["device_id", "condition_raw"]
    grouped = window.groupby(keys)
    grid = window.sort_values("snapshot_date", kind="stable").groupby(keys).tail(1).set_index(keys)
    grid = grid.loc[:, list(DEVICE_COLUMNS)]
    grid["color"] = grouped["color"].agg(most_common)
    grid["sim_type"] = grouped["sim_type"].agg(most_common)
    grid["offers_30d"] = grouped["offer_key"].nunique()
    grid = grid.reset_index().sort_values(keys, kind="stable").reset_index(drop=True)
    grid["age_years"] = (day - pd.to_datetime(grid["release_date"])).dt.days / 365.25
    usd_try = float(daily.loc[daily["snapshot_date"] == day, "usd_try"].median())
    predicted = bundle.predict(grid)
    result = grid.loc[:, ["device_id", "condition_raw", "model", "storage_gb", "generation", "series"]]
    result.insert(0, "snapshot_date", day.date())
    result["color"], result["sim_type"], result["offers_30d"] = grid["color"], grid["sim_type"], grid["offers_30d"]
    result["model_version"] = bundle.version
    result["usd_try"] = usd_try
    result["expected_price_tl"] = (np.exp(predicted["expected"]) * usd_try).round(2)
    for side, column in (("lower", "low_80_tl"), ("upper", "high_80_tl")):
        bound = predicted.get(f"{side}_80")
        result[column] = (np.exp(bound) * usd_try).round(2) if bound is not None else np.nan
    texts = []
    for item in explain.explanations(bundle.model, grid):
        item["base_tl"] = round(item["base_usd"] * usd_try)
        texts.append(json.dumps(item, ensure_ascii=False))
    result["explanation"] = texts
    return result.loc[:, list(VALUATION_COLUMNS)]


def fresh_error(daily: pd.DataFrame, day: pd.Timestamp, bundle: Bundle) -> dict[str, float]:
    """The champion's errors and coverage on the offer-price pairs first seen on `day` (outliers left out)."""
    pairs = dataset.offer_price_pairs(daily.drop(columns=["outlier"], errors="ignore"))
    new = pairs[(pairs["first_seen"] == day) & ~pairs["outlier"]]
    if new.empty:
        return {"pairs": 0.0}
    predicted = bundle.predict(new)
    result = errors(new["price_usd"], np.exp(predicted["expected"]), new["usd_try"])
    actual = new["log_price"].to_numpy(dtype="float64")
    for key in (80, 95):
        if f"lower_{key}" in predicted:
            inside = (predicted[f"lower_{key}"].to_numpy() <= actual) & (actual <= predicted[f"upper_{key}"].to_numpy())
            result[f"coverage_{key}_pct"] = 100 * float(inside.mean())
    return result


def checks(scored: Scored, history: pd.DataFrame, champion_mape: float | None) -> list[str]:
    """Plan 12.4: the 7-day fresh error against the champion's test MAPE, and a jump in the day's deals.
    `history` holds ops.model_monitoring's earlier days (snapshot_date, mape_pct, new_pairs, deals)."""
    problems = []
    earlier = history[history["snapshot_date"] < scored.day].sort_values("snapshot_date")
    recent = earlier.tail(FRESH_ERROR_DAYS - 1)
    mapes = [*recent["mape_pct"].dropna().astype(float), scored.fresh.get("mape_pct", np.nan)]
    mapes = [m for m in mapes if np.isfinite(m)]
    if champion_mape and mapes:
        mean = float(np.mean(mapes))
        if mean > FRESH_ERROR_FACTOR * champion_mape:
            problems.append(
                f"fresh error {mean:.1f}% over {len(mapes)} days, above {FRESH_ERROR_FACTOR}× the champion's"
                f" test MAPE ({champion_mape:.1f}%)"
            )
    base = earlier.tail(DEAL_BASE_DAYS)["deals"].astype(float)
    deals = len(scored.deals)
    if len(base) >= 7 and deals > DEAL_JUMP_MIN and deals > DEAL_JUMP_FACTOR * max(float(base.median()), 1.0):
        problems.append(f"{deals} deals today against a median of {base.median():.0f} over the {len(base)} days before")
    return problems


def write(conn: Any, scored: Scored) -> None:
    """Replace the day's scores and monitoring row in one transaction."""
    rows = scored.scores.loc[:, list(SCORE_COLUMNS)]
    fresh = scored.fresh
    with conn.transaction():
        conn.execute(SCORES_DDL)
        conn.execute("delete from ml.offer_scores where snapshot_date = %s", (scored.day,))
        with conn.cursor() as cur, cur.copy(f"copy ml.offer_scores ({', '.join(SCORE_COLUMNS)}) from stdin") as copy:
            for row in rows.itertuples(index=False):
                copy.write_row([_plain(value) for value in row])
        conn.execute(VALUATIONS_DDL)
        conn.execute("delete from ml.valuations where snapshot_date = %s", (scored.day,))
        columns = ", ".join(VALUATION_COLUMNS)
        with conn.cursor() as cur, cur.copy(f"copy ml.valuations ({columns}) from stdin") as copy:
            for row in scored.valuations.loc[:, list(VALUATION_COLUMNS)].itertuples(index=False):
                copy.write_row([_plain(value) for value in row])
        conn.execute("delete from ops.model_monitoring where snapshot_date = %s", (scored.day,))
        conn.execute(
            "insert into ops.model_monitoring (snapshot_date, model_version, offers_scored, deals, thin_deals,"
            " new_pairs, mape_pct, mdape_pct, bias_pct, coverage_80_pct, coverage_95_pct)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                scored.day,
                scored.version,
                len(rows),
                int(rows["is_deal"].sum()),
                int((rows["is_deal"] & rows["thin_segment"]).sum()),
                int(fresh.get("pairs", 0)),
                *(_rounded(fresh.get(k)) for k in ("mape_pct", "mdape_pct", "bias_pct")),
                *(_rounded(fresh.get(f"coverage_{k}_pct")) for k in (80, 95)),
            ),
        )


def _plain(value: Any) -> Any:
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, float) and not np.isfinite(value):
        return None
    return value


def _rounded(value: float | None) -> float | None:
    return None if value is None or not np.isfinite(value) else round(float(value), 3)


def history(conn: Any) -> pd.DataFrame:
    columns = ["snapshot_date", "mape_pct", "new_pairs", "deals"]
    if conn.execute("select to_regclass('ops.model_monitoring')").fetchone()[0] is None:
        return pd.DataFrame(columns=columns)
    rows = conn.execute(
        f"select {', '.join(columns)} from ops.model_monitoring order by snapshot_date desc limit 30"
    ).fetchall()
    return pd.DataFrame(rows, columns=columns)


def champion_mape(conn: Any) -> float | None:
    row = conn.execute("select (metrics ->> 'mape_pct')::float from ml.model_versions where champion").fetchone()
    return None if row is None else row[0]


def markdown(scored: Scored) -> str:
    deals = scored.deals
    fresh = scored.fresh
    lines = [
        "### Scoring",
        "",
        f"{scored.day:%d.%m.%Y}, champion {scored.version}: {len(scored.scores):,} offers scored, {len(deals)} deals"
        f" ({int(deals['thin_segment'].sum())} in thin segments, shown with a note);"
        f" {len(scored.valuations):,} devices and conditions valued.",
    ]
    if fresh.get("pairs"):
        lines.append(
            f"Fresh error on {int(fresh['pairs'])} pairs first seen today: MAPE {fresh['mape_pct']:.1f}%, bias"
            f" {fresh['bias_pct']:+.1f}%, 95% coverage {fresh.get('coverage_95_pct', float('nan')):.0f}%."
        )
    lines += [f"- **Problem:** {problem}" for problem in scored.problems]
    return "\n".join(lines) + "\n"


def message(scored: Scored) -> str:
    head = "[ALERT]" if scored.problems else "[OK]"
    lines = [f"{head} iPhone Price Radar, scoring {scored.day:%d.%m.%Y}", markdown(scored).splitlines()[2]]
    lines += [f"Problem: {problem}" for problem in scored.problems]
    top = scored.deals.sort_values("deal_score", ascending=False).head(5)
    if not top.empty:
        lines.append("Top deals:")
        lines += [
            f"- {r.model} {r.storage_gb} GB {r.condition_raw}: {r.price_tl:,.0f} TL,"
            f" expected {r.expected_price_tl:,.0f} ({100 * r.deal_score:.0f}% below)"
            f"{' (few offers)' if r.thin_segment else ''}"
            for r in top.itertuples()
        ]
    return "\n".join(lines)


def main(argv: Iterable[str] | None = None) -> int:
    from price_radar.archive.parquet_export import TOKEN_NAME, DagsHubStore, describe, quiet_clients, secret_parts
    from price_radar.config import database_url, load_settings, secret
    from price_radar.notify import telegram

    parser = argparse.ArgumentParser(prog="python -m price_radar.model.score")
    parser.add_argument("--day", type=date.fromisoformat, help="the day to score (default: the latest in the fact)")
    parser.add_argument("--summary", type=Path, help="append a Markdown summary to this file (the job summary)")
    parser.add_argument("--annotate", action="store_true", help="print GitHub Actions annotations")
    parser.add_argument("--notify", choices=["always", "problems", "never"], default="problems")
    args = parser.parse_args(list(argv) if argv is not None else None)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")
    quiet_clients()
    settings = load_settings()
    url, token = database_url(), secret(TOKEN_NAME)
    if settings.archive is None or not url or not token:
        print(f"scoring needs settings.archive, NEON_DATABASE_URL and {TOKEN_NAME} (environment or .env)")
        return 2
    try:
        import psycopg

        with psycopg.connect(url, connect_timeout=30, autocommit=True) as conn:
            bundle = load_champion(Versions(conn), DagsHubStore(settings.archive, token))
            if bundle is None:
                print("no champion yet: nothing scored (the weekly training promotes the first model)")
                return 0
            day = args.day or conn.execute("select max(snapshot_date) from core.fct_offer_daily").fetchone()[0]
            daily = dataset.extract(url, day - timedelta(days=WINDOW_DAYS - 1), day)
            scored = score_day(daily, pd.Timestamp(day), bundle, interval_settings())
            scored.problems = checks(scored, history(conn), champion_mape(conn))
            write(conn, scored)
    except Exception as error:  # reported the same way, without secrets
        text = describe(error, secret_parts(token, url))
        print(f"scoring failed: {text}")
        if args.annotate:
            print(f"::error title=Scoring::{text}")
        if args.notify != "never":
            telegram.send(f"[ALERT] iPhone Price Radar, scoring\n{text}")
        return 1
    summary = markdown(scored)
    print(summary)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as f:
            f.write(summary)
    if args.annotate:
        level = "warning" if scored.problems else "notice"
        print(f"::{level} title=Scoring::{summary.splitlines()[2]}")
    if args.notify == "always" or (args.notify == "problems" and scored.problems):
        telegram.send(message(scored))
    log.info("scored %s at %s", scored.day, datetime.now(UTC).isoformat(timespec="seconds"))
    return 1 if scored.problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
