"""The Valuation page (plan 13): what a refurbished iPhone should cost on Getmobil, with its 80% range and why.

The nightly scoring prices every device and condition on sale in the last 30 days as a typical offer of its segment
(its most common colour and SIM type, the device's age that day) and writes the grid that marts.valuations shows; the
page only looks the choice up, so it needs neither the model nor its storage. The range's coverage is the one
measured on the prices first seen in the last 7 days (marts.model_monitoring), not a nominal 80%.
"""

from __future__ import annotations

import pandas as pd
import streamlit as st
from common import (
    CACHE_TTL,
    EXPLANATION_NOTE,
    DataUnavailable,
    conditions_in_order,
    effects,
    effects_chart,
    models_in_order,
    read,
    storage_name,
    theme,
    tl,
)

QUERIES = {
    "grid": """
        select snapshot_date, device_id, condition_raw, model, storage_gb, generation, series, color, sim_type,
               offers_30d, model_version, usd_try::float8 as usd_try, expected_price_tl::float8 as expected_price_tl,
               low_80_tl::float8 as low_80_tl, high_80_tl::float8 as high_80_tl, explanation
        from marts.valuations
    """,
    "coverage": """
        select snapshot_date, new_pairs, coverage_80_pct::float8 as coverage_80_pct
        from marts.model_monitoring
        where snapshot_date > (select max(snapshot_date) - 7 from marts.model_monitoring)
    """,
}
SIM_NAMES = {"esim": "eSIM only", "physical": "physical SIM"}


@st.cache_data(ttl=CACHE_TTL, show_spinner="Reading the valuations…")
def load_valuations() -> dict[str, pd.DataFrame]:
    return read(QUERIES)


def measured_coverage(monitoring: pd.DataFrame) -> tuple[float, int] | None:
    """The share of the last days' new prices inside their 80% range, weighted by the days' new pairs."""
    days = monitoring.dropna(subset=["coverage_80_pct"])
    days = days[days["new_pairs"] > 0]
    if days.empty:
        return None
    pairs = days["new_pairs"].astype(float)
    return float((days["coverage_80_pct"] * pairs).sum() / pairs.sum()), int(pairs.sum())


def pick(grid: pd.DataFrame, model: str, storage_gb: int, condition: str) -> pd.Series | None:
    rows = grid[(grid["model"] == model) & (grid["storage_gb"] == storage_gb) & (grid["condition_raw"] == condition)]
    return None if rows.empty else rows.iloc[0]


def render() -> None:
    st.title("Valuation")
    st.caption(
        "What a refurbished iPhone should cost on Getmobil today, from what it is: model, storage and condition. The "
        "price model's estimate for a typical offer, with the range most offers fall in."
    )
    try:
        frames = load_valuations()
    except DataUnavailable as err:
        st.error(f"The valuations cannot be read right now ({err}).")
        return
    grid = frames["grid"]
    if grid.empty:
        st.info("No valuations yet: they are written by the nightly scoring.")
        return

    left, middle, right = st.columns(3)
    model = left.selectbox("Model", models_in_order(grid), index=None, placeholder="Choose a model")
    if model is None:
        st.caption(f"{grid['model'].nunique()} models in {len(grid)} storage and condition combinations on sale.")
        return
    of_model = grid[grid["model"] == model]
    storage = middle.selectbox("Storage", sorted(of_model["storage_gb"].unique()), format_func=storage_name)
    of_storage = of_model[of_model["storage_gb"] == storage]
    condition = right.selectbox("Condition", conditions_in_order(of_storage["condition_raw"]))
    row = pick(grid, model, int(storage), condition)
    if row is None:
        st.info("No valuation for this choice.")
        return

    cards = st.columns(3)
    cards[0].metric("Expected price", tl(row["expected_price_tl"]))
    if pd.notna(row["low_80_tl"]) and pd.notna(row["high_80_tl"]):
        cards[1].metric("80% range", f"{row['low_80_tl']:,.0f} – {row['high_80_tl']:,.0f} TL")
    cards[2].metric("Offers in 30 days", f"{int(row['offers_30d']):,}", help="Offers of this segment the model saw")
    assumed = [f"colour {row['color']}" if row["color"] else None, SIM_NAMES.get(row["sim_type"])]
    coverage = measured_coverage(frames["coverage"])
    st.caption(
        f"Valued on {row['snapshot_date']:%d.%m.%Y} at {row['usd_try']:.2f} TL per dollar, as the segment's typical "
        f"offer ({', '.join(a for a in assumed if a)}), by model {row['model_version']}."
        + (
            f" In the last 7 days, {coverage[0]:.0f}% of {coverage[1]:,} newly listed prices fell inside their 80% "
            "range."
            if coverage
            else ""
        )
    )
    if int(row["offers_30d"]) < 5:
        st.warning("Few offers of this phone in the last 30 days: the estimate rests on few prices.")

    st.subheader("What makes up the price")
    explanation = row["explanation"] or {}
    st.altair_chart(
        effects_chart(effects(explanation), theme()),
        width="stretch",
        alt="Bar chart of each feature's effect on the expected price",
    )
    base = explanation.get("base_tl")
    st.caption((f"A typical phone: {tl(base)}. " if base else "") + EXPLANATION_NOTE)
