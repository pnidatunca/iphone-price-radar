# Weekly model report

Written by the weekly-retrain workflow on 15.12.2026. Aggregates only; see docs/model.md.

## Weekly training (M2-ns)

Challenger 20261215-035950: trained on 14,132 pairs first seen 12.10–07.12, tested on 1,352 pairs first seen 09.12–15.12.2026.

| Model | MAPE | MdAPE | MAE (TL) | Bias | 80% coverage | 95% coverage | Deals |
|---|---:|---:|---:|---:|---:|---:|---:|
| challenger 20261215-035950 | 7.2% | 5.5% | 4,467 | -0.5% | 72.7% | 91.6% | 24 |
| champion 20261207-081658 | 8.2% | 6.9% | 4,815 | +0.8% | 71.0% | 90.6% | 60 |

M2 (with the seller, analysis only) on the same week: MAPE 5.3%.

**Decision: kept.** MAPE 7.20% against the champion's 8.19% (needs 8.03%); 95% coverage 91.6%; kept the champion: 95% coverage 91.6% outside 92-97%.
MLflow run `28c2caeff21c48c382462e74f010c499`.

## What drives the challenger's prices (SHAP)

On the test week's 1,352 pairs; against a typical phone (the model's base price, $1,129), the mean size of each effect, up or down. Generation, series, launch price and age share what follows from which phone it is.

| Feature | Mean effect |
|---|---:|
| age | 57.2% |
| series | 10.1% |
| US launch price | 10.1% |
| generation | 2.6% |
| condition | 2.3% |
| storage | 1.1% |
| SIM | 0.2% |

- **By group:** the phone (generation, series, launch price, age) 58.6%, condition 2.3%, storage 1.1%, SIM 0.2%, colour 0.0%.
- **By condition** (mean effect, pairs): Premium+ +1.9% (599), Mükemmel +0.6% (500), Premium -2.8% (97), Çok İyi -3.9% (2), İyi -8.2% (154).
- **By series** (mean effect, pairs): Pro Max series +9.6% (397), Pro series +5.9% (326), standard series -10.4% (427), mini series -10.8% (41), Plus series -12.1% (118), Air series -13.5% (15), SE series -15.5% (10), e series -22.7% (18).
- **By storage** (mean effect, pairs): 2048 GB +4.0% (3), 1024 GB +1.9% (66), 512 GB +1.1% (122), 256 GB +1.0% (498), 128 GB +0.1% (569), 64 GB -4.3% (94).
- **By SIM** (mean effect, pairs): physical SIM +0.1% (1,335), eSIM only -6.0% (17).

## Drift (PSI)

Pairs first seen 09.12–15.12.2026 (1,352) against the four weeks before, 11.11–08.12 (6,221); predictions of the champion 20261207-081658. Above 0.2 is drift, 0.1–0.2 moderate.

| Column | PSI | Status | Largest change |
|---|---:|---|---|
| color | 0.073 | stable | Beyaz Titanyum: 2.9% → 1.6% |
| price_usd | 0.051 | stable | 1,058–1,186: 10.0% → 6.5% |
| predicted_usd | 0.043 | stable | 494.7–703.2: 10.0% → 15.2% |
| generation | 0.041 | stable | 14: 22.3% → 17.2% |
| age_years | 0.041 | stable | 4–5 years: 22.8% → 17.5% |
| us_launch_price_usd | 0.041 | stable | 1,199–1,399: 19.5% → 14.4% |
| storage_gb | 0.028 | stable | 64: 4.8% → 7.0% |
| series | 0.027 | stable | Air: 2.2% → 1.1% |
| condition_raw | 0.027 | stable | İyi: 7.9% → 11.4% |
| sim_type | 0.000 | stable | esim: 1.5% → 1.3% |

Added to MLflow run `28c2caeff21c48c382462e74f010c499`.
