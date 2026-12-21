# Weekly model report

Written by the weekly-retrain workflow on 21.12.2026. Aggregates only; see docs/model.md.

## Weekly training (M2-ns)

Challenger 20261221-170811: trained on 15,446 pairs first seen 12.10–14.12, tested on 1,307 pairs first seen 15.12–21.12.2026.

| Model | MAPE | MdAPE | MAE (TL) | Bias | 80% coverage | 95% coverage | Deals |
|---|---:|---:|---:|---:|---:|---:|---:|
| challenger 20261221-170811 | 6.8% | 5.3% | 4,361 | +0.3% | 78.2% | 95.9% | 14 |
| champion 20261207-081658 | 7.6% | 6.3% | 4,677 | +0.4% | 69.5% | 91.7% | 49 |

M2 (with the seller, analysis only) on the same week: MAPE 5.0%.

**Decision: promoted.** MAPE 6.78% against the champion's 7.62% (needs 7.46%); 95% coverage 95.9%.
MLflow run `52e52da9ec1f4b2881e5682a33234c59`.

## What drives the challenger's prices (SHAP)

On the test week's 1,307 pairs; against a typical phone (the model's base price, $1,120), the mean size of each effect, up or down. Generation, series, launch price and age share what follows from which phone it is.

| Feature | Mean effect |
|---|---:|
| age | 51.3% |
| series | 10.6% |
| US launch price | 10.1% |
| generation | 2.6% |
| condition | 2.3% |
| storage | 1.0% |
| SIM | 0.2% |

- **By group:** the phone (generation, series, launch price, age) 54.9%, condition 2.3%, storage 1.0%, SIM 0.2%, colour 0.0%.
- **By condition** (mean effect, pairs): Premium+ +2.2% (583), Mükemmel +0.5% (537), Premium -2.8% (75), İyi -9.2% (112).
- **By series** (mean effect, pairs): Pro Max series +9.6% (416), Pro series +6.4% (265), standard series -10.8% (451), Plus series -11.6% (98), mini series -11.7% (25), Air series -13.1% (18), SE series -18.3% (24), e series -25.1% (10).
- **By storage** (mean effect, pairs): 1024 GB +1.9% (36), 512 GB +1.1% (152), 256 GB +1.0% (525), 128 GB 0.0% (512), 64 GB -4.0% (82).
- **By SIM** (mean effect, pairs): physical SIM +0.1% (1,294), eSIM only -5.2% (13).

## Drift (PSI)

Pairs first seen 15.12–21.12.2026 (1,307) against the four weeks before, 17.11–14.12 (6,116); predictions of the champion 20261221-170811. Above 0.2 is drift, 0.1–0.2 moderate.

| Column | PSI | Status | Largest change |
|---|---:|---|---|
| color | 0.095 | stable | Alp Yeşili: 0.8% → 0.1% |
| predicted_usd | 0.045 | stable | 880.9–1,013: 9.5% → 5.9% |
| series | 0.026 | stable | SE: 0.6% → 1.8% |
| age_years | 0.022 | stable | 8–9 years: 0.5% → 1.2% |
| price_usd | 0.021 | stable | 1,168–1,304: 9.9% → 12.7% |
| condition_raw | 0.016 | stable | Premium: 8.8% → 5.7% |
| storage_gb | 0.015 | stable | 1024: 4.3% → 2.8% |
| generation | 0.013 | stable | 10: 0.5% → 1.2% |
| us_launch_price_usd | 0.011 | stable | < 799: 6.5% → 8.3% |
| sim_type | 0.001 | stable | esim: 1.4% → 1.0% |

Added to MLflow run `52e52da9ec1f4b2881e5682a33234c59`.
