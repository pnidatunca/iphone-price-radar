"""The tables the price model writes, in the ml and ops schemas (plan 11-13).

The model's jobs create them before they write (price_radar.model.score, .production, .drift, .labels), and the
transform creates them before every dbt build (price_radar.transform.runner), because the marts read them through views
(the Streamlit app's Deal Radar, Valuation and Model Health pages): a view cannot be built over a table that does not
exist yet. Every statement is idempotent. This module imports nothing heavy, so the transform needs no model libraries.
"""

from __future__ import annotations

from typing import Any

SCORES_DDL = """
create schema if not exists ml;
create schema if not exists ops;
create table if not exists ml.offer_scores (
    snapshot_date     date not null,
    offer_key         text not null,
    platform          text not null,
    model_version     text not null,
    price_tl          numeric not null,
    expected_price_tl numeric not null,
    low_80_tl         numeric,
    high_80_tl        numeric,
    low_95_tl         numeric,
    high_95_tl        numeric,
    deal_score        numeric not null,
    is_deal           boolean not null,
    thin_segment      boolean not null,
    outlier           boolean not null,
    scored_at         timestamptz not null default now(),
    primary key (snapshot_date, offer_key)
);
alter table ml.offer_scores add column if not exists explanation jsonb;  -- deals only (plan 11.9)
create table if not exists ops.model_monitoring (
    snapshot_date   date primary key,
    model_version   text not null,
    offers_scored   integer not null,
    deals           integer not null,
    thin_deals      integer not null,
    new_pairs       integer not null,
    mape_pct        numeric,
    mdape_pct       numeric,
    bias_pct        numeric,
    coverage_80_pct numeric,
    coverage_95_pct numeric,
    computed_at     timestamptz not null default now()
);
"""
# The Valuation page (plan 13): every device and condition on sale in the 30 days up to a day, priced by the champion
# as a typical offer of its segment (its most common colour and SIM type, the device's age on that day).
VALUATIONS_DDL = """
create schema if not exists ml;
create table if not exists ml.valuations (
    snapshot_date     date not null,
    device_id         text not null,
    condition_raw     text not null,
    model             text not null,
    storage_gb        integer not null,
    generation        integer not null,
    series            text not null,
    color             text,
    sim_type          text,
    offers_30d        integer not null,
    model_version     text not null,
    usd_try           numeric not null,
    expected_price_tl numeric not null,
    low_80_tl         numeric,
    high_80_tl        numeric,
    explanation       jsonb not null,
    computed_at       timestamptz not null default now(),
    primary key (snapshot_date, device_id, condition_raw)
);
"""
VERSIONS_DDL = """
create schema if not exists ml;
create table if not exists ml.model_versions (
    version          text primary key,
    model            text not null,
    trained_at       timestamptz not null,
    train_start      date not null,
    train_end        date not null,
    test_start       date not null,
    test_end         date not null,
    train_pairs      integer not null,
    test_pairs       integer not null,
    metrics          jsonb not null,
    champion_metrics jsonb,
    champion_before  text,
    decision         text not null,
    reason           text not null,
    path             text not null,
    file_sha256      text not null,
    size_bytes       bigint not null,
    mlflow_run_id    text,
    run_id           text,
    champion         boolean not null default false,
    promoted_at      timestamptz
);
create unique index if not exists model_versions_one_champion on ml.model_versions (champion) where champion;
"""
DRIFT_DDL = """
create schema if not exists ops;
create table if not exists ops.drift_reports (
    week_end        date not null,
    column_name     text not null,
    psi             double precision not null,
    status          text not null,
    method          text not null,
    largest_change  text not null,
    reference_share double precision not null,
    current_share   double precision not null,
    week_start      date not null,
    reference_start date not null,
    current_rows    integer not null,
    reference_rows  integer not null,
    model_version   text,
    run_id          text,
    computed_at     timestamptz not null default now(),
    primary key (week_end, column_name)
);
"""
# Hand-labelled deals (plan 11.8, price_radar.model.labels): each week's list of the top deals, one row per offer, with
# what the scoring said about it and, once checked by hand, its label. Kept for good (no retention rule).
LABELS_DDL = """
create schema if not exists ml;
create table if not exists ml.deal_labels (
    list_end          date not null,
    list_start        date not null,
    rank              integer not null,
    offer_key         text not null,
    snapshot_date     date not null,
    model_version     text not null,
    model             text not null,
    storage_gb        integer not null,
    condition_raw     text not null,
    price_tl          numeric not null,
    expected_price_tl numeric not null,
    low_95_tl         numeric,
    deal_score        numeric not null,
    thin_segment      boolean not null,
    days_flagged      integer not null,
    last_seen         date,
    offer_url         text not null,
    label             text check (label in ('deal', 'not_deal', 'unsure')),
    reason            text check (
        reason in ('parse_error', 'defect', 'battery', 'stale_expected', 'other', 'gone', 'unclear')
    ),
    note              text,
    listed_at         timestamptz not null default now(),
    labeled_at        timestamptz,
    primary key (list_end, rank),
    unique (list_end, offer_key),
    check (reason is null or label is not null)
);
"""
DDL = SCORES_DDL + VALUATIONS_DDL + VERSIONS_DDL + DRIFT_DDL + LABELS_DDL


def ensure(conn: Any) -> None:
    """Create every table the model writes, if it does not exist yet."""
    conn.execute(DDL)
