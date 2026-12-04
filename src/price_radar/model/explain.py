"""Why M2-ns prices a phone as it does (plan 11.9): SHAP values.

    python -m price_radar.model.explain [DATA] [--summary FILE]

LightGBM computes them itself (TreeSHAP, ``pred_contrib``; no other library): for each row one value per feature and
a base value, the model's mean prediction on its training pairs, which add up to the row's prediction. The model
predicts the log of the dollar price, so the values add up in logs and multiply in prices: exp(value) - 1 is the
feature's effect on the price against a typical phone. An expected price is the base price times (1 + effect) for
every feature, which is how a deal's explanation reads ("Pro Max series +22%, 256 GB +8%, condition İyi -6%").

Generation, series, US launch price and age all follow from which phone it is. The model may use any of them for the
same difference and SHAP splits the credit between them, so their sum ("the phone") says more than any one of them.

The weekly training reports the challenger's values on its test week (the weekly report and MLflow: the table, a
chart and ``shap_<feature>`` metrics); the nightly scoring keeps each deal's explanation in ml.offer_scores; the
command reports the champion's values on the pairs first seen in the last 7 days of DATA (the extract of python -m
price_radar.model.dataset extract), for a manual run. Everything shown is a mean over pairs, by feature or by value
of a feature, never an offer or a seller (K12, K22).
"""

from __future__ import annotations

import argparse
import io
import logging
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from price_radar.model import dataset
from price_radar.model.models import CATEGORICAL, NUMERIC, Boosted

log = logging.getLogger(__name__)

BASE = "base"
FEATURES = (*NUMERIC, *CATEGORICAL)
PHONE = ("generation", "series", "us_launch_price_usd", "age_years")  # all follow from which phone it is
GROUPS = {
    "the phone (generation, series, launch price, age)": PHONE,
    "storage": ("storage_gb",),
    "condition": ("condition_raw",),
    "SIM": ("sim_type",),
    "colour": ("color",),
}
NAMES = {
    "generation": "generation",
    "storage_gb": "storage",
    "age_years": "age",
    "us_launch_price_usd": "US launch price",
    "series": "series",
    "condition_raw": "condition",
    "sim_type": "SIM",
    "color": "colour",
}
BY_VALUE = ("condition_raw", "series", "storage_gb", "sim_type")  # per-value effects in the report
REASONS = 3  # effects in a deal's short explanation
WEEK_DAYS = 7  # the command's window: pairs first seen in the last 7 days


def contributions(model: Boosted, rows: pd.DataFrame) -> pd.DataFrame:
    """One SHAP value per feature (log price) and the base value; each row adds up to the model's prediction."""
    if model.booster is None:
        raise RuntimeError("fit the model first")
    x = model.matrix(rows)
    values = np.asarray(model.booster.predict(x, pred_contrib=True), dtype="float64")
    return pd.DataFrame(values, index=rows.index, columns=[*x.columns, BASE])


def effect_pct(log_values: Any) -> Any:
    """A log-price contribution as a percentage of the price."""
    return 100 * np.expm1(log_values)


def label(feature: str, value: Any) -> str:
    """How a feature's value reads in an explanation."""
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return f"{NAMES.get(feature, feature)} unknown"
    match feature:
        case "generation":
            return f"generation {int(value)}"
        case "storage_gb":
            return f"{int(value)} GB"
        case "age_years":
            return f"{float(value):.1f} years old"
        case "us_launch_price_usd":
            return f"US launch price ${float(value):,.0f}"
        case "series":
            return f"{'standard' if value == 'standart' else value} series"
        case "condition_raw":
            return f"condition {value}"
        case "sim_type":
            return "eSIM only" if value == "esim" else "physical SIM"
        case "color":
            return f"colour {value}"
    return f"{feature} {value}"


def explanations(model: Boosted, rows: pd.DataFrame) -> list[dict[str, Any]]:
    """Each row's base dollar price and its features' effects, largest first (ml.offer_scores.explanation)."""
    if rows.empty:
        return []
    contrib = contributions(model, rows)
    features = [c for c in contrib.columns if c != BASE]
    result = []
    for (_, values), (_, row) in zip(contrib.iterrows(), rows.iterrows(), strict=True):
        effects = [
            {"feature": f, "label": label(f, row[f]), "pct": round(float(effect_pct(values[f])), 1)} for f in features
        ]
        effects.sort(key=lambda e: -abs(e["pct"]))
        result.append({"base_usd": round(float(np.exp(values[BASE])), 2), "effects": effects})
    return result


def reasons(explanation: dict[str, Any], top: int = REASONS) -> str:
    """The largest effects in one line: "Air series +35%, 256 GB +3%, condition Mükemmel +1%"."""
    return ", ".join(f"{e['label']} {_signed(e['pct'], 0)}" for e in explanation["effects"][:top])


def _signed(value: float, digits: int = 1) -> str:
    return f"{0:.{digits}f}%" if round(value, digits) == 0 else f"{value:+.{digits}f}%"


@dataclass
class Summary:
    """Mean effects on a set of pairs: by feature, by group of features and by value of a few features."""

    pairs: int
    base_usd: float
    features: pd.DataFrame  # feature, mean_abs_pct
    groups: pd.DataFrame  # group, mean_abs_pct
    values: pd.DataFrame  # feature, value, pairs, mean_pct

    def metrics(self) -> dict[str, float]:
        """For MLflow: shap_<feature>, the mean absolute effect in %."""
        return {f"shap_{r.feature}": float(r.mean_abs_pct) for r in self.features.itertuples()}


def summary(model: Boosted, rows: pd.DataFrame) -> Summary:
    """Mean absolute effects (the typical size of a feature's effect, either way) and mean effects by value.

    A mean of log contributions turned into a percentage: the mean absolute effect of 20% means the feature moves a
    typical price by a factor of about 1.2, up or down. A value's mean effect is against the base price.
    """
    contrib = contributions(model, rows)
    features = [c for c in contrib.columns if c != BASE]
    by_feature = pd.DataFrame(
        {"feature": features, "mean_abs_pct": [float(effect_pct(contrib[f].abs().mean())) for f in features]}
    ).sort_values("mean_abs_pct", ascending=False, ignore_index=True)
    groups = pd.DataFrame(
        {
            "group": list(GROUPS),
            "mean_abs_pct": [
                float(effect_pct(contrib[[c for c in members if c in contrib]].sum(axis=1).abs().mean()))
                for members in GROUPS.values()
            ],
        }
    ).sort_values("mean_abs_pct", ascending=False, ignore_index=True)
    parts = []
    for feature in BY_VALUE:
        frame = pd.DataFrame({"value": rows[feature].astype("object").to_numpy(), "log": contrib[feature].to_numpy()})
        means = frame.groupby("value", dropna=False)["log"].agg(["size", "mean"]).reset_index()
        parts.append(
            pd.DataFrame(
                {
                    "feature": feature,
                    "value": means["value"].to_numpy(),
                    "pairs": means["size"].to_numpy(),
                    "mean_pct": effect_pct(means["mean"].to_numpy()),
                }
            ).sort_values("mean_pct", ascending=False)
        )
    values = pd.concat(parts, ignore_index=True)
    return Summary(len(rows), float(np.exp(contrib[BASE].mean())), by_feature, groups, values)


def markdown(result: Summary, *, title: str = "What drives the expected price (SHAP)", subject: str = "") -> str:
    lines = [
        f"### {title}",
        "",
        f"{subject}{result.pairs:,} pairs; against a typical phone (the model's base price, ${result.base_usd:,.0f}),"
        " the mean size of each effect, up or down. Generation, series, launch price and age share what follows from"
        " which phone it is.",
        "",
        "| Feature | Mean effect |",
        "|---|---:|",
        *(f"| {NAMES.get(r.feature, r.feature)} | {r.mean_abs_pct:.1f}% |" for r in result.features.itertuples()),
        "",
        "- **By group:** " + ", ".join(f"{r.group} {r.mean_abs_pct:.1f}%" for r in result.groups.itertuples()) + ".",
    ]
    for feature in BY_VALUE:
        rows = result.values[result.values["feature"] == feature]
        if len(rows) < 2:
            continue
        parts = [
            f"{label(feature, r.value).removeprefix('condition ')} {_signed(r.mean_pct)} ({r.pairs:,})"
            for r in rows.itertuples()
        ]
        lines.append(f"- **By {NAMES[feature]}** (mean effect, pairs): {', '.join(parts)}.")
    return "\n".join(lines) + "\n"


def chart(result: Summary, title: str = "What drives the expected price") -> bytes:
    """The mean absolute effect of each feature as a PNG (the light theme of the report charts)."""
    import matplotlib
    from matplotlib.ticker import FuncFormatter

    from price_radar.analysis.charts import RC, THEMES, figure, tip_labels

    theme = THEMES[0]
    rows = list(result.features.itertuples())
    with matplotlib.rc_context(RC):
        fig, ax = figure(
            theme,
            1.5 + 0.38 * len(rows),
            title,
            f"SHAP on {result.pairs:,} pairs · mean size of each feature's effect on the price, up or down",
        )
        ax.grid(axis="x", color=theme.grid, linewidth=0.8)
        values = [r.mean_abs_pct for r in rows]
        ax.barh(range(len(rows)), values, height=0.6, color=theme.series_1, zorder=2)
        tip_labels(ax, theme, [(i, v, f"{v:.1f}%") for i, v in enumerate(values)])
        ax.set_yticks(range(len(rows)), [NAMES.get(r.feature, r.feature) for r in rows], color=theme.ink)
        ax.set_ylim(len(rows) - 0.5, -0.5)
        ax.set_xlim(0, max(values, default=1) * 1.15 + 0.5)
        ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:.0f}%"))
        buffer = io.BytesIO()
        fig.savefig(buffer, format="png", dpi=150, facecolor=theme.surface, metadata={"Software": None})
    return buffer.getvalue()


def last_week(pairs: pd.DataFrame) -> pd.DataFrame:
    """The pairs first seen in the last 7 days of the extract, outliers left out (the drift report's week)."""
    end = pairs["last_seen"].max().normalize()
    seen = pairs["first_seen"]
    return pairs[~pairs["outlier"] & (seen > end - pd.Timedelta(days=WEEK_DAYS)) & (seen <= end)]


def main(argv: Iterable[str] | None = None) -> int:
    from price_radar.archive.parquet_export import TOKEN_NAME, DagsHubStore, describe, quiet_clients, secret_parts
    from price_radar.config import database_url, load_settings, secret
    from price_radar.model.production import Versions, load_champion

    parser = argparse.ArgumentParser(prog="python -m price_radar.model.explain")
    parser.add_argument("data", nargs="?", type=Path, default=dataset.DEFAULT_OUT)
    parser.add_argument("--summary", type=Path, help="append a Markdown summary to this file (the job summary)")
    args = parser.parse_args(list(argv) if argv is not None else None)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")
    quiet_clients()

    settings = load_settings()
    url, token = database_url(), secret(TOKEN_NAME)
    if settings.archive is None or not url or not token:
        print(f"the explanation needs settings.archive, NEON_DATABASE_URL and {TOKEN_NAME} (environment or .env)")
        return 2
    try:
        import psycopg

        week = last_week(dataset.offer_price_pairs(dataset.load(args.data)))
        with psycopg.connect(url, connect_timeout=30, autocommit=True) as conn:
            champion = load_champion(Versions(conn), DagsHubStore(settings.archive, token))
        if champion is None:
            print("no champion yet: nothing to explain")
            return 0
        if week.empty:
            print("no pairs first seen in the last 7 days: nothing to explain")
            return 0
        result = summary(champion.model, week)
    except Exception as error:  # reported the same way, without secrets
        print(f"explanation failed: {describe(error, secret_parts(token, url))}")
        return 1
    first, last = week["first_seen"].min(), week["first_seen"].max()
    text = markdown(
        result,
        title=f"What drives the champion's prices (SHAP), {first:%d.%m}–{last:%d.%m.%Y}",
        subject=f"Champion {champion.version} on the pairs first seen in the last 7 days: ",
    )
    print(text)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as f:
            f.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
