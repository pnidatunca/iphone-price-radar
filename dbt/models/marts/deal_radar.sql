-- The deals of the latest scored day (plan 13, Deal Radar; K10): the nightly scoring's flags in ml.offer_scores with
-- the offer's device, condition and link. A view, so it shows the scoring as soon as it is written, after the build.
-- No seller name (K22): the link opens the offer on the platform, which names its seller.

{{ config(materialized='view') }}

with latest as (
    select max(snapshot_date) as snapshot_date
    from {{ source('ml', 'offer_scores') }}
)

select
    s.snapshot_date,
    s.platform,
    f.model,
    f.storage_gb,
    f.condition_raw,
    f.generation,
    f.series,
    s.price_tl,
    s.expected_price_tl,
    s.low_95_tl,
    s.high_95_tl,
    s.deal_score,
    s.thin_segment,
    s.explanation,
    f.offer_url,
    f.fetched_at,
    s.model_version,
    s.scored_at
from {{ source('ml', 'offer_scores') }} s
join latest l on l.snapshot_date = s.snapshot_date
join {{ ref('fct_offer_daily') }} f on f.snapshot_date = s.snapshot_date and f.offer_key = s.offer_key
where s.is_deal
