"""The Model Health page (plan 13, 12.3-12.4): the model in production and how well it is doing.

It reads four views over the model's tables: marts.model_versions (every weekly training and its decision),
marts.model_monitoring (the nightly scoring's counts and the champion's error on the prices first seen each day),
marts.drift_reports (the latest weekly drift report) and marts.deal_precision (precision@20 of the hand-labelled weeks,
plan 11.8). Aggregates only.
"""

from __future__ import annotations

import altair as alt
import pandas as pd
import streamlit as st
from common import CACHE_TTL, INK, SERIES, DataUnavailable, read, theme

FRESH_ERROR_DAYS = 7
FRESH_ERROR_FACTOR = 1.5  # an alert above this times the champion's test MAPE (price_radar.model.score)
QUERIES = {
    "versions": """
        select version, trained_at, train_start, train_end, test_start, test_end, train_pairs, test_pairs,
               mape_pct::float8 as mape_pct, bias_pct::float8 as bias_pct,
               coverage_80_pct::float8 as coverage_80_pct, coverage_95_pct::float8 as coverage_95_pct,
               champion_mape_pct::float8 as champion_mape_pct,
               champion_coverage_95_pct::float8 as champion_coverage_95_pct, decision, reason, champion, promoted_at
        from marts.model_versions
        order by trained_at
    """,
    "monitoring": """
        select snapshot_date, model_version, offers_scored, deals, thin_deals, new_pairs, mape_pct::float8 as mape_pct,
               bias_pct::float8 as bias_pct, coverage_80_pct::float8 as coverage_80_pct,
               coverage_95_pct::float8 as coverage_95_pct
        from marts.model_monitoring
        order by snapshot_date
    """,
    "drift": """
        select week_end, week_start, column_name, psi::float8 as psi, status, largest_change, current_rows,
               reference_rows
        from marts.drift_reports
        where week_end = (select max(week_end) from marts.drift_reports)
        order by psi desc
    """,
}
PRECISION_QUERY = {
    "precision": """
        select list_end, list_start, listed, labeled, real_deals, not_deals, unsure, listings_gone,
               deal_precision::float8 as deal_precision, parse_errors, defects, low_battery, stale_expected,
               other_reasons, model_versions
        from marts.deal_precision
        where labeled > 0
        order by list_end
    """,
}
# The reasons of a false alarm (price_radar.model.labels), most telling first.
REASON_NAMES = {
    "stale_expected": "expected price above the market",
    "defects": "defect or missing part",
    "parse_errors": "parsed as another device",
    "low_battery": "low battery",
    "other_reasons": "other",
}
COLUMN_NAMES = {
    "price_usd": "price (USD)",
    "predicted_usd": "prediction (USD)",
    "age_years": "age",
    "us_launch_price_usd": "US launch price",
    "storage_gb": "storage",
    "condition_raw": "condition",
    "sim_type": "SIM",
    "color": "colour",
}


@st.cache_data(ttl=CACHE_TTL, show_spinner="Reading the model's records…")
def load_health() -> dict[str, pd.DataFrame]:
    return read(QUERIES)


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def load_precision() -> pd.DataFrame:
    return read(PRECISION_QUERY)["precision"]


def champion(versions: pd.DataFrame) -> pd.Series | None:
    rows = versions[versions["champion"].astype(bool)]
    return None if rows.empty else rows.iloc[-1]


def fresh_error(monitoring: pd.DataFrame, days: int = FRESH_ERROR_DAYS) -> float | None:
    """The mean of the last days' MAPE on new prices, as the nightly alert computes it."""
    values = monitoring["mape_pct"].dropna().tail(days)
    return None if values.empty else float(values.mean())


def trainings(versions: pd.DataFrame) -> pd.DataFrame:
    """Every weekly training, latest first, as the page shows it."""
    latest = versions.iloc[::-1]
    return pd.DataFrame(
        {
            "Trained": pd.to_datetime(latest["trained_at"], utc=True).dt.strftime("%d.%m.%Y"),
            "Test week": [
                f"{a:%d.%m}–{b:%d.%m}" for a, b in zip(latest["test_start"], latest["test_end"], strict=True)
            ],
            "New pairs": latest["test_pairs"],
            "MAPE": latest["mape_pct"].round(2),
            "Champion's MAPE": latest["champion_mape_pct"].round(2),
            "95% coverage": latest["coverage_95_pct"].round(1),
            "Decision": latest["decision"],
            "Why": latest["reason"],
            "Version": latest["version"],
        }
    ).reset_index(drop=True)


def precision_table(weeks: pd.DataFrame) -> pd.DataFrame:
    """Every hand-labelled week, latest first, as the page shows it."""
    latest = weeks.iloc[::-1]

    def reasons(row: pd.Series) -> str:
        parts = [f"{name} {int(row[column])}" for column, name in REASON_NAMES.items() if row[column]]
        return ", ".join(parts) or "–"

    return pd.DataFrame(
        {
            "Week": [f"{a:%d.%m}–{b:%d.%m.%Y}" for a, b in zip(latest["list_start"], latest["list_end"], strict=True)],
            "Checked": latest["labeled"],
            "Real deals": latest["real_deals"],
            "Not deals": latest["not_deals"],
            "Unsure": latest["unsure"],
            "Precision": latest["deal_precision"].map(lambda p: "–" if pd.isna(p) else f"{100 * p:.0f}%"),
            "Why not a deal": latest.apply(reasons, axis=1),
            "Model": latest["model_versions"],
        }
    ).reset_index(drop=True)


def drift_table(drift: pd.DataFrame) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "Column": drift["column_name"].map(lambda c: COLUMN_NAMES.get(c, c)),
            "PSI": drift["psi"].round(3),
            "Status": drift["status"],
            "Largest change": drift["largest_change"],
        }
    ).reset_index(drop=True)


def error_chart(monitoring: pd.DataFrame, test_mape: float | None, mode: str) -> alt.LayerChart:
    days = monitoring.dropna(subset=["mape_pct"]).assign(day=lambda f: pd.to_datetime(f["snapshot_date"]))
    line = (
        alt.Chart(days)
        .mark_line(point=True, strokeWidth=2, color=SERIES[mode][0])
        .encode(
            x=alt.X("day:T", title=None, axis=alt.Axis(format="%d.%m", grid=False)),
            y=alt.Y("mape_pct:Q", title="MAPE on new prices (%)", scale=alt.Scale(zero=True)),
            tooltip=[
                alt.Tooltip("day:T", title="Day", format="%d.%m.%Y"),
                alt.Tooltip("mape_pct:Q", title="MAPE (%)", format=".1f"),
                alt.Tooltip("new_pairs:Q", title="New prices", format=","),
            ],
        )
    )
    layers = [line]
    if test_mape:
        rules = pd.DataFrame(
            {
                "y": [test_mape, FRESH_ERROR_FACTOR * test_mape],
                "what": ["Champion's test MAPE", f"Alert above ({FRESH_ERROR_FACTOR}×, 7-day mean)"],
            }
        )
        layers.append(
            alt.Chart(rules)
            .mark_rule(strokeDash=[4, 4], color=INK[mode])
            .encode(y="y:Q", tooltip=[alt.Tooltip("what:N", title=""), alt.Tooltip("y:Q", title="%", format=".1f")])
        )
    return alt.layer(*layers).properties(height=280)


def deals_chart(monitoring: pd.DataFrame, mode: str) -> alt.Chart:
    days = monitoring.assign(day=lambda f: pd.to_datetime(f["snapshot_date"]))
    return (
        alt.Chart(days)
        .mark_bar(color=SERIES[mode][0], cornerRadiusEnd=3)
        .encode(
            x=alt.X("day:T", title=None, axis=alt.Axis(format="%d.%m", grid=False)),
            y=alt.Y("deals:Q", title="Deals"),
            tooltip=[
                alt.Tooltip("day:T", title="Day", format="%d.%m.%Y"),
                alt.Tooltip("deals:Q", title="Deals"),
                alt.Tooltip("thin_deals:Q", title="In few-offer segments"),
                alt.Tooltip("offers_scored:Q", title="Offers scored", format=","),
            ],
        )
        .properties(height=220)
    )


def render() -> None:
    st.title("Model health")
    st.caption(
        "The price model in production: retrained every Monday and replaced only by a challenger that is at least 2% "
        "more accurate on the last week's new prices; every night it prices every offer and is scored on the prices "
        "first seen that day, which no model has trained on."
    )
    try:
        frames = load_health()
    except DataUnavailable as err:
        st.error(f"The model's records cannot be read right now ({err}).")
        return
    versions, monitoring, drift = frames["versions"], frames["monitoring"], frames["drift"]
    current = champion(versions)
    if current is None:
        st.info("No model in production yet.")
        return
    mode = theme()
    recent = fresh_error(monitoring)
    cards = st.columns(4)
    cards[0].metric("Model in production", current["version"], help=f"Trained {current['trained_at']:%d.%m.%Y}")
    cards[1].metric(
        "Test MAPE",
        f"{current['mape_pct']:.1f}%",
        help=f"On the {int(current['test_pairs']):,} new prices of {current['test_start']:%d.%m}–"
        f"{current['test_end']:%d.%m.%Y}",
    )
    if recent is not None:
        cards[2].metric("MAPE, last 7 days", f"{recent:.1f}%", help="Mean of the daily errors on new prices")
    if not monitoring.empty:
        last = monitoring.iloc[-1]
        cards[3].metric("Deals today", f"{int(last['deals'])}", help=f"Scoring of {last['snapshot_date']:%d.%m.%Y}")
        st.caption(
            f"Last training {versions.iloc[-1]['trained_at']:%d.%m.%Y} ({versions.iloc[-1]['decision']}); last "
            f"scoring {last['snapshot_date']:%d.%m.%Y}, {int(last['offers_scored']):,} offers."
        )

    left, right = st.columns(2)
    with left:
        st.subheader("Error on new prices")
        if monitoring["mape_pct"].notna().any():
            st.altair_chart(
                error_chart(monitoring, current["mape_pct"], mode),
                width="stretch",
                alt="Line chart of the daily error on newly listed prices",
            )
        else:
            st.info("No new prices scored yet.")
    with right:
        st.subheader("Deals a day")
        if not monitoring.empty:
            st.altair_chart(deals_chart(monitoring, mode), width="stretch", alt="Bar chart of the deals of each day")

    st.subheader("Are the deals real?")
    try:
        weeks = load_precision()
    except DataUnavailable:
        weeks = pd.DataFrame()
    if weeks.empty:
        st.info(
            "No hand-checked week yet. Each week the 20 largest deals are checked by hand, and precision@20 is the "
            "share of real deals among them."
        )
    else:
        st.dataframe(precision_table(weeks), hide_index=True, width="stretch")
        st.caption(
            "Each week the 20 largest deals of the last 7 scored days are checked by hand on Getmobil. A real deal is "
            "the phone it was read as, at least 5% below the median of the other sellers on its page, with no "
            "disclosed defect behind its price. Precision counts the real deals among the decided ones; the unsure "
            "(listing gone, too little information) are left out."
        )

    st.subheader("Weekly trainings")
    st.dataframe(trainings(versions), hide_index=True, width="stretch")
    st.caption(
        "Each challenger and the champion are scored on the same week of new prices; the 95% coverage is the "
        "challenger's, and must be 92-97% for it to be promoted."
    )

    st.subheader("Drift")
    if drift.empty:
        st.info("No drift report yet.")
    else:
        week = drift.iloc[0]
        st.dataframe(drift_table(drift), hide_index=True, width="stretch")
        st.caption(
            "Population stability index of each feature, the price and the prediction: the "
            f"{int(week['current_rows']):,} new prices of {week['week_start']:%d.%m}–{week['week_end']:%d.%m.%Y} "
            "against the four weeks before. "
            "Above 0.2 is drift, 0.1-0.2 moderate."
        )
