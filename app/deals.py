"""The Deal Radar page (plan 13, K10): the latest scored day's deals, with filters and each deal's explanation.

A deal is an offer below the 95% interval of the price model's expected price and at least 8% below it. It reads
marts.deal_radar (a view over the nightly scoring) and the day's counts from marts.model_monitoring. No seller is
named (K22): the link opens the offer on Getmobil, whose page names it. A deal in a segment with few offers carries a
note (K30).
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

TIMEZONE = "Europe/Istanbul"
QUERIES = {
    "deals": """
        select snapshot_date, model, storage_gb, condition_raw, generation, series, price_tl::float8 as price_tl,
               expected_price_tl::float8 as expected_price_tl, low_95_tl::float8 as low_95_tl,
               high_95_tl::float8 as high_95_tl, deal_score::float8 as deal_score, thin_segment, explanation,
               offer_url, fetched_at, model_version
        from marts.deal_radar
    """,
    "day": """
        select snapshot_date, offers_scored, deals, thin_deals
        from marts.model_monitoring
        order by snapshot_date desc
        limit 1
    """,
}
FEW_OFFERS = "Few offers"


@st.cache_data(ttl=CACHE_TTL, show_spinner="Reading the deals…")
def load_deals() -> dict[str, pd.DataFrame]:
    return read(QUERIES)


def ordered(deals: pd.DataFrame) -> pd.DataFrame:
    """Largest discount first."""
    return deals.sort_values(["deal_score", "model"], ascending=[False, True], kind="stable").reset_index(drop=True)


def filtered(
    deals: pd.DataFrame,
    models: list[str] | None = None,
    storages: list[int] | None = None,
    conditions: list[str] | None = None,
    min_discount: float = 0.0,
    hide_thin: bool = False,
) -> pd.DataFrame:
    keep = deals["deal_score"] >= min_discount
    if models:
        keep &= deals["model"].isin(models)
    if storages:
        keep &= deals["storage_gb"].isin(storages)
    if conditions:
        keep &= deals["condition_raw"].isin(conditions)
    if hide_thin:
        keep &= ~deals["thin_segment"].astype(bool)
    return deals[keep]


def table(deals: pd.DataFrame) -> pd.DataFrame:
    """The rows as the page shows them."""
    read_at = pd.to_datetime(deals["fetched_at"], utc=True).dt.tz_convert(TIMEZONE).dt.tz_localize(None)
    return pd.DataFrame(
        {
            "Model": deals["model"],
            "Storage": deals["storage_gb"].map(storage_name),
            "Condition": deals["condition_raw"],
            "Price (TL)": deals["price_tl"].round(0),
            "Expected (TL)": deals["expected_price_tl"].round(0),
            "95% range (TL)": [
                f"{low:,.0f} – {high:,.0f}" for low, high in zip(deals["low_95_tl"], deals["high_95_tl"], strict=True)
            ],
            "Below expected": deals["deal_score"],
            "Note": deals["thin_segment"].map({True: FEW_OFFERS, False: ""}),
            "Read at": read_at,
            "Offer": deals["offer_url"],
        }
    ).reset_index(drop=True)


def name(row: pd.Series) -> str:
    return f"{row['model']} {storage_name(int(row['storage_gb']))} {row['condition_raw']}: {tl(row['price_tl'])}"


def render() -> None:
    st.title("Deal radar")
    st.caption(
        "Refurbished iPhones on Getmobil priced well below what the price model expects: below its 95% range and at "
        "least 8% under the expected price. A deal is a lead to check, not a verdict: the listing may say what the "
        "model does not know (battery, scratches, warranty)."
    )
    try:
        frames = load_deals()
    except DataUnavailable as err:
        st.error(f"The deals cannot be read right now ({err}).")
        return
    deals, day = ordered(frames["deals"]), frames["day"]
    if day.empty:
        st.info("No scoring yet.")
        return
    latest = day.iloc[0]
    cards = st.columns(3)
    cards[0].metric("Deals", f"{len(deals):,}", help="Offers flagged on the latest scored day")
    cards[1].metric("Offers scored", f"{int(latest['offers_scored']):,}")
    if not deals.empty:
        cards[2].metric(
            "Median discount", f"{100 * deals['deal_score'].median():.0f}%", help="Below the expected price"
        )
    st.caption(f"Scoring of {latest['snapshot_date']:%d.%m.%Y}; the list changes once a day, after the nightly run.")
    if deals.empty:
        st.info("No offer is priced low enough to be a deal today.")
        return

    left, middle, right, low, thin = st.columns([3, 2, 2, 2, 2])
    models = left.multiselect("Model", models_in_order(deals), placeholder="All models")
    storages = middle.multiselect(
        "Storage", sorted(deals["storage_gb"].unique()), format_func=storage_name, placeholder="All"
    )
    conditions = right.multiselect("Condition", conditions_in_order(deals["condition_raw"]), placeholder="All")
    min_discount = low.slider("At least below expected", 0, 50, 8, step=1, format="%d%%") / 100
    hide_thin = thin.toggle("Hide few-offer segments", help="Segments with fewer than 5 offers in 7 days")
    shown = filtered(deals, models, storages, conditions, min_discount, hide_thin)
    st.dataframe(
        table(shown),
        hide_index=True,
        width="stretch",
        column_config={
            "Price (TL)": st.column_config.NumberColumn(format="localized"),
            "Expected (TL)": st.column_config.NumberColumn(format="localized"),
            "Below expected": st.column_config.NumberColumn(format="percent"),
            "Read at": st.column_config.DatetimeColumn(format="DD.MM HH:mm", help="Turkey time"),
            "Offer": st.column_config.LinkColumn(display_text="Open on Getmobil"),
        },
    )
    st.caption(
        f"{len(shown)} of {len(deals)} deals. {FEW_OFFERS}: a segment with fewer than 5 offers in the last 7 days, "
        "so the expected price rests on few prices. If an offer has ended since it was read, Getmobil may show another "
        "seller's price at the same link."
    )

    if shown.empty:
        return
    st.subheader("Why the model expects more")
    choice = st.selectbox("Deal", range(len(shown)), format_func=lambda i: name(shown.iloc[i]))
    deal = shown.iloc[choice]
    explanation = deal["explanation"] or {}
    base = explanation.get("base_tl")
    st.altair_chart(
        effects_chart(effects(explanation), theme()),
        width="stretch",
        alt="Bar chart of each feature's effect on the deal's expected price",
    )
    st.caption(
        (f"A typical phone: {tl(base)}; this one is expected at {tl(deal['expected_price_tl'])}. " if base else "")
        + EXPLANATION_NOTE
    )
