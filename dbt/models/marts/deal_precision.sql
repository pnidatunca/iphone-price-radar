-- Precision@20 of the deal list, one row per hand-labelled week (plan 11.8, Model Health page): the week's top deals
-- as listed and labelled by hand in ml.deal_labels (price_radar.model.labels). Counts only: no offer, link, seller or
-- note. Precision is real deals among the decided ones; the unsure are left out and counted next to it.

{{ config(materialized='view') }}

select
    list_end,
    min(list_start) as list_start,
    count(*) as listed,
    count(label) as labeled,
    count(*) filter (where label = 'deal') as real_deals,
    count(*) filter (where label = 'not_deal') as not_deals,
    count(*) filter (where label = 'unsure') as unsure,
    count(*) filter (where reason = 'gone') as listings_gone,
    round(
        count(*) filter (where label = 'deal')::numeric
        / nullif(count(*) filter (where label in ('deal', 'not_deal')), 0),
        3
    ) as deal_precision,
    count(*) filter (where reason = 'parse_error') as parse_errors,
    count(*) filter (where reason = 'defect') as defects,
    count(*) filter (where reason = 'battery') as low_battery,
    count(*) filter (where reason = 'stale_expected') as stale_expected,
    count(*) filter (where label = 'not_deal' and reason = 'other') as other_reasons,
    string_agg(distinct model_version, ', ' order by model_version) as model_versions,
    max(labeled_at) as labeled_at
from {{ source('ml', 'deal_labels') }}
group by list_end
