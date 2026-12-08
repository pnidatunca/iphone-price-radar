-- The nightly scoring's figures, one row per day (plan 12.4, Model Health page): offers scored, deals, and the
-- champion's fresh error and interval coverage on the prices first seen that day. A view over ops.model_monitoring.

{{ config(materialized='view') }}

select
    snapshot_date,
    model_version,
    offers_scored,
    deals,
    thin_deals,
    new_pairs,
    mape_pct,
    mdape_pct,
    bias_pct,
    coverage_80_pct,
    coverage_95_pct,
    computed_at
from {{ source('ops', 'model_monitoring') }}
