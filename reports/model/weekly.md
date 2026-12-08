# Weekly model report

Written by the weekly-retrain workflow on 08.12.2026. Aggregates only; see docs/model.md.

## Weekly training (M2-ns)

Challenger 20261207-081658: trained on 12,576 pairs first seen 12.10–30.11, tested on 1,556 pairs first seen 01.12–07.12.2026.

| Model | MAPE | MdAPE | MAE (TL) | Bias | 80% coverage | 95% coverage | Deals |
|---|---:|---:|---:|---:|---:|---:|---:|
| challenger 20261207-081658 | 6.9% | 5.3% | 4,450 | +1.4% | 74.5% | 94.2% | 16 |
| champion 20261203-092828 | 7.0% | 5.3% | 4,487 | +1.8% | 69.4% | 91.8% | 51 |

M2 (with the seller, analysis only) on the same week: MAPE 5.0%.

**Decision: promoted.** MAPE 6.94% against the champion's 6.99% (needs 6.85%); 95% coverage 94.2%; the champion's 91.8% is outside 92-97%.
MLflow run `df4945113d7d4cd78c59f29ec9f52519`.

## What drives the challenger's prices (SHAP)

On the test week's 1,556 pairs; against a typical phone (the model's base price, $1,130), the mean size of each effect, up or down. Generation, series, launch price and age share what follows from which phone it is.

| Feature | Mean effect |
|---|---:|
| age | 47.8% |
| series | 10.8% |
| US launch price | 9.4% |
| generation | 2.4% |
| condition | 2.0% |
| storage | 1.0% |
| SIM | 0.2% |

- **By group:** the phone (generation, series, launch price, age) 48.6%, condition 2.0%, storage 1.0%, SIM 0.2%, colour 0.0%.
- **By condition** (mean effect, pairs): Premium+ +2.0% (672), Mükemmel +0.4% (638), Premium -2.2% (120), Çok İyi -3.6% (1), İyi -7.9% (125).
- **By series** (mean effect, pairs): Pro Max series +10.4% (512), Pro series +6.3% (374), mini series -10.0% (27), Air series -11.2% (34), standard series -11.5% (470), Plus series -12.7% (114), SE series -14.6% (9), e series -20.9% (16).
- **By storage** (mean effect, pairs): 2048 GB +3.4% (4), 1024 GB +1.8% (77), 512 GB +1.0% (183), 256 GB +0.9% (634), 128 GB -0.1% (585), 64 GB -4.6% (73).
- **By SIM** (mean effect, pairs): physical SIM +0.1% (1,527), eSIM only -5.1% (29).

## Drift (PSI)

Pairs first seen 01.12–07.12.2026 (1,556) against the four weeks before, 03.11–30.11 (6,389); predictions of the champion 20261207-081658. Above 0.2 is drift, 0.1–0.2 moderate.

| Column | PSI | Status | Largest change |
|---|---:|---|---|
| predicted_usd | 0.048 | stable | 1,779–2,244: 10.1% → 6.9% |
| price_usd | 0.039 | stable | 1,532–1,835: 10.0% → 13.4% |
| color | 0.028 | stable | Sarı: 1.3% → 0.6% |
| age_years | 0.027 | stable | 7–8 years: 6.1% → 3.5% |
| us_launch_price_usd | 0.019 | stable | < 799: 7.1% → 4.6% |
| generation | 0.018 | stable | 11: 6.3% → 3.7% |
| series | 0.008 | stable | e: 0.5% → 1.0% |
| condition_raw | 0.004 | stable | Premium+: 40.2% → 43.2% |
| sim_type | 0.003 | stable | esim: 1.2% → 1.9% |
| storage_gb | 0.002 | stable | 2048: 0.5% → 0.3% |

Added to MLflow run `df4945113d7d4cd78c59f29ec9f52519`.
