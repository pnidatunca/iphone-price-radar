-- The latest valuations (plan 13, Valuation page): every device and condition on sale in the 30 days before, priced by
-- the champion as a typical offer of its segment (price_radar.model.score). A view over ml.valuations.

{{ config(materialized='view') }}

select
    snapshot_date,
    device_id,
    condition_raw,
    model,
    storage_gb,
    generation,
    series,
    color,
    sim_type,
    offers_30d,
    model_version,
    usd_try,
    expected_price_tl,
    low_80_tl,
    high_80_tl,
    explanation
from {{ source('ml', 'valuations') }}
where snapshot_date = (select max(snapshot_date) from {{ source('ml', 'valuations') }})
