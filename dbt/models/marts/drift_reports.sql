-- The weekly drift report (plan 12.4, Model Health page): the PSI of each feature, the price and the prediction, the
-- week's new pairs against the four weeks before (price_radar.model.drift). A view over ops.drift_reports.

{{ config(materialized='view') }}

select
    week_end,
    week_start,
    reference_start,
    column_name,
    psi,
    status,
    method,
    largest_change,
    reference_share,
    current_share,
    current_rows,
    reference_rows,
    model_version,
    computed_at
from {{ source('ops', 'drift_reports') }}
