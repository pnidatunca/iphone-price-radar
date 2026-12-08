-- Every weekly training of the price model (plan 12.3, Model Health page): the challenger's and the champion's errors
-- on the same test week of new pairs, and the decision. The model file's path and checksum stay in ml.model_versions.

{{ config(materialized='view') }}

select
    version,
    model,
    trained_at,
    train_start,
    train_end,
    test_start,
    test_end,
    train_pairs,
    test_pairs,
    {%- for prefix, column in [('', 'metrics'), ('champion_', 'champion_metrics')] %}
    {%- for key in ['mape_pct', 'mdape_pct', 'mae_tl', 'bias_pct', 'coverage_80_pct', 'coverage_95_pct', 'deals'] %}
    ({{ column }} ->> '{{ key }}')::numeric as {{ prefix }}{{ key }},
    {%- endfor %}
    {%- endfor %}
    champion_before,
    decision,
    reason,
    champion,
    promoted_at
from {{ source('ml', 'model_versions') }}
