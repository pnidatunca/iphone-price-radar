"""What the pages of the Streamlit app share: the read-only connection, reading the marts, the theme and the chart of
an explanation.

Every page reads the marts with the read-only database role (RADAR_READER_URL, a Streamlit secret) and caches what it
read for two hours, so visits do not keep the database awake. A connection error is reported by its type only: its
message may name the host.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

import altair as alt
import pandas as pd
import streamlit as st

CACHE_TTL = timedelta(hours=2)
CONDITION_ORDER = ("Premium+", "Mükemmel", "Premium", "Çok İyi", "İyi")
# Two series of the dataviz reference palette (blue, orange), stepped per theme.
SERIES = {"light": ("#2a78d6", "#eb6834"), "dark": ("#3987e5", "#d95926")}
INK = {"light": "#52514e", "dark": "#c3c2b7"}


class DataUnavailable(RuntimeError):
    """The marts could not be read (no secret, no connection, no data yet)."""


def reader_url() -> str | None:
    try:
        url = st.secrets.get("RADAR_READER_URL")
    except FileNotFoundError:  # no secrets file at all (a local run)
        url = None
    return url or os.environ.get("RADAR_READER_URL")


def read(queries: Mapping[str, str], params: Mapping[str, Any] | None = None) -> dict[str, pd.DataFrame]:
    """Each query's rows as a DataFrame, in one connection. Raises DataUnavailable."""
    import psycopg  # imported here so a page renders its error without a driver

    url = reader_url()
    if not url:
        raise DataUnavailable("RADAR_READER_URL is not set")
    try:
        with psycopg.connect(url, connect_timeout=20) as conn:
            frames = {}
            for name, sql in queries.items():
                cursor = conn.execute(sql, params or {})
                columns = [column.name for column in cursor.description]
                frames[name] = pd.DataFrame(cursor.fetchall(), columns=columns)
    except psycopg.Error as err:
        raise DataUnavailable(type(err).__name__) from None  # the message may name the host
    return frames


def theme() -> str:
    kind = getattr(getattr(st.context, "theme", None), "type", None)
    return "dark" if kind == "dark" else "light"


def storage_name(gb: int) -> str:
    return f"{gb // 1024} TB" if gb >= 1024 else f"{gb} GB"


def tl(value: float) -> str:
    return f"{value:,.0f} TL"


def models_in_order(frame: pd.DataFrame) -> list[str]:
    """Model names from the oldest generation to the newest, then by name."""
    ordered = frame.drop_duplicates("model").sort_values(["generation", "model"], kind="stable")
    return ordered["model"].tolist()


def conditions_in_order(values: pd.Series) -> list[str]:
    present = set(values)
    return [c for c in CONDITION_ORDER if c in present] + sorted(present - set(CONDITION_ORDER))


def effects(explanation: Mapping[str, Any] | None, top: int = 7) -> pd.DataFrame:
    """The largest effects of an explanation (price_radar.model.explain): label and percent."""
    rows = list((explanation or {}).get("effects", []))[:top]
    return pd.DataFrame(rows, columns=["feature", "label", "pct"])


def effects_chart(table: pd.DataFrame, mode: str) -> alt.LayerChart:
    bars = (
        alt.Chart(table)
        .mark_bar(color=SERIES[mode][0], cornerRadiusEnd=4, height=16)
        .encode(
            y=alt.Y("label:N", title=None, sort=None),
            x=alt.X("pct:Q", title="Effect on the expected price (%)"),
            tooltip=[alt.Tooltip("label:N", title="Feature"), alt.Tooltip("pct:Q", title="Effect (%)", format="+.1f")],
        )
    )
    zero = alt.Chart(pd.DataFrame({"x": [0]})).mark_rule(color=INK[mode]).encode(x="x:Q")
    return alt.layer(bars, zero).properties(height=34 * max(len(table), 1) + 40)


EXPLANATION_NOTE = (
    "SHAP values of the price model: the expected price starts from a typical phone's and each feature moves it up or "
    "down by the percent shown. Generation, series, launch price and age all say which phone it is, so the model may "
    "credit any of them for the same difference."
)
