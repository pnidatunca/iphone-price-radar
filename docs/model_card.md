# Model card: M2-ns

The price model behind the deal list and the valuations of iPhone Price Radar. The method and every result are in
[docs/model.md](model.md); this page says what the model is for, how well it works and where it fails. Figures as of
21.12.2026.

## Model

| | |
|---|---|
| Name | M2-ns (`m2-ns` in MLflow), the production model of K16 |
| Type | Gradient-boosted trees (LightGBM 4), 500 rounds, learning rate 0.05, 31 leaves, at least 20 pairs a leaf |
| Target | The log of the price in dollars at the TCMB rate of the day the price was first seen |
| Features | Generation, storage, age, US launch price, series, condition, SIM type. The colour is left out since 7.12.2026 (below) |
| Constraints | Monotonic: not dearer for being older, not cheaper for more storage or a dearer launch price, all else equal |
| Intervals | 80% (valuations) and 95% (deals): conformalised quantile regression, calibrated on the last 20% of the training days |
| Versions | Trained every Monday; a new version replaces the champion only under the promotion rule; every version is kept (`ml.model_versions`, MLflow, DagsHub storage with its SHA-256) |
| Champion | 20261221-170811, trained on 15,446 pairs first seen 12.10-14.12.2026, promoted on 21.12.2026; before it 20261207-081658 (8-21.12) and 20261203-092828 (3-8.12, with the colour) |

The seller is not a feature. A model with it (M2) prices better (MAPE 5.3% against 6.9% in the backtest) but would
call an offer cheap only against its own seller's prices; a deal is an offer cheap against the market (K16).

## Intended use

- **Expected price of a refurbished iPhone on Getmobil**, Turkey's refurbished marketplace, from what the phone is:
  the deal score compares it with the price asked, the valuation page shows it with its 80% interval.
- **A deal list** (K10): offers below the 95% interval's lower bound and at least 8% below the expected price.
  A deal is a lead to check, not a verdict: the listing may say what the features do not (a battery, a scratch).
- **Not for:** new phones, other platforms, private sales (a private seller usually asks less than a refurbisher),
  other countries, phones without a row in the device seed, or judging a seller.

## Data

The [data card](data_card.md) describes the data in full: collection, fields, gaps and caveats.

- Getmobil's public offers, read once a day since 12.10.2026: one row per offer and day in stock
  (`core.fct_offer_daily`).
- **Offer-price pairs:** one offer at one price is one training row, however long it stays on sale, so an offer on
  sale for 60 days does not weigh 60 times.
- **Window:** a challenger trains on the pairs first seen in the 83 days before its test week (90 days with it).
- **Outliers** (a price below 0.1 or above 5 times the launch price, or below half or above twice the day's segment
  median) are left out of training and testing.
- Device facts (generation, series, release date, US launch price) come from a seed with a source for every row
  (`dbt/seeds/devices.csv`).
- **What the data look like** ([EDA notebook](../notebooks/eda.ipynb), 12.10-23.12.2026, no data on 8.12): 17,219 pairs
  of 6,952 offers, 105 devices and 363 sellers; no missing value in the features; 5 outliers. The device explains 96% of
  the variance of the log price, and the seller more than half of what the device, condition and week leave.

## Evaluation

Every figure is on pairs **first seen** after the model was trained: no model is scored on prices it saw.

Rolling backtest, four test weeks 7.11-4.12.2026, 6,313 new pairs (run 47304114146):

| Model | MAPE | Median error | Mean error | Bias |
|---|---|---|---|---|
| M0, segment medians (baseline) | 7.8% | 5.8% | 4,843 TL | +3.5% |
| M2-ns with the colour (the champion of 3.12) | 6.9% | 4.8% | 4,392 TL | +0.7% |
| **M2-ns without the colour** (the champion since 8.12) | **6.9%** | **4.7%** | 4,428 TL | **+0.2%** |

The intervals and the deal rule in the backtest up to 3.12 ([docs/model.md](model.md#results)):

| Test week | 80% interval covers | 95% interval covers | Deals a day |
|---|---|---|---|
| 6-12.11 | 82.4% | 96.1% | 3.3 |
| 13-19.11 | 77.7% | 95.8% | 1.1 |
| 20-26.11 | 71.1% | 95.7% | 8.1 |
| 27.11-3.12 | 70.1% | 92.3% | 12.0 |

In production:

- **Champion's test week** (15-21.12, 1,307 new pairs): MAPE 6.8%, median error 5.3%, bias +0.3%, 80% coverage
  78.2%, 95% coverage 95.9%, 14 deals. The champion before it scored MAPE 7.6% on the same week, 69.5% and 91.7%
  coverage and 49 deals; the challenger was more than 2% better (it needed 7.46%) with its interval in the band.
- **The weeks before.** On 8.12 20261207-081658 replaced the first champion, whose 95% interval had left the 92-97%
  band (1-7.12: 91.8% coverage, 51 deals against the challenger's 6.9% MAPE, 94.2% and 16; the promotion rule of
  8.12.2026, [docs/model.md](model.md)). On 15.12 the challenger was better (MAPE 7.2% against 8.2%) but its 95%
  interval covered 91.6% of the week's 1,352 new pairs, outside the band, so the champion stayed (its own: 90.6%).
- **The night of 7.12** (240 pairs first seen that day): MAPE 7.4%, bias +2.3%, 95% coverage 93%, 9 deals among 1,841
  offers; the champion before it gave 7.8%, +3.4%, 90% and 22 deals.
- **Drift** (15-21.12 against the four weeks before): every feature, the price and the prediction stable, largest PSI
  0.095 (colour, which the model leaves out); 0.045 for the prediction.
- **Precision@20** of the deal list (plan 11.8): **100%** in the first checked week (7-13.12, 11 of 11 decided offers
  real deals) and **71%** in the second (17-23.12, 5 of 7); together 16 of 18, 89% (95% interval 65-99%). A real deal
  showed the parsed phone on its page, priced at least 5% below the other sellers of the same phone that day (8-52%
  in the first week, 16-39% in the second). Both false alarms were iPhone SE (2022) offers whose expected price stood
  above what the other seller asked. Listings gone when checked, and offers with no other seller to compare with, are
  left out: 9 and 13 a week ([docs/model.md](model.md#labelled-deals-plan-118)).

## What drives the price

SHAP values (LightGBM's TreeSHAP) of the champion on its test week's 1,307 pairs (15-21.12.2026), against its base
price of $1,120. The mean size of each feature's effect, up or down; in brackets, the champion before it on its own
test week (1-7.12), and the first champion, with the colour, on 28.11-4.12:

| Feature | Mean effect |
|---|---|
| Age | 51.3% (47.8%, 42.3%) |
| Series | 10.6% (10.8%, 2.2%) |
| US launch price | 10.1% (9.4%, 7.6%) |
| Generation | 2.6% (2.4%, 2.2%) |
| Condition | 2.3% (2.0%, 1.9%) |
| Storage | 1.0% (1.0%, 1.0%) |
| SIM | 0.2% (0.2%, 0.2%) |
| Colour | left out (left out, 10.9%) |

- **Which phone it is decides the price**: generation, series, launch price and age together move it by 54.9% on
  average. The model may use any of the four for the same difference, so how it splits the credit means little.
- **The colour was a stand-in for the phone.** Apple names the colours anew for most models, so a colour name says
  which phone it is ([EDA notebook](../notebooks/eda.ipynb): it removes 62% of the uncertainty about the
  generation). Left out, the backtest gave the same error with less bias (above), and the series took most of its
  share (2.2% → 10.8%).
- **Storage shows little because the launch price carries it**: a phone's US launch price differs by storage, and the
  model takes the step from there (storage 1.0%, launch price 10.1%).
- **Condition, against a typical phone:** Premium+ +2.2%, Mükemmel +0.5%, Premium −2.8%, İyi −9.2%. Same order as the
  [pilot report](../reports/2026-11-pilot.md)'s comparison within sellers (Premium+ +3.8%, İyi −6.1% against
  Mükemmel).
- **SIM:** an eSIM-only phone −5.2% against a typical one.

Each deal keeps its own explanation in `ml.offer_scores` (base price and every feature's effect); the weekly report
and MLflow get these figures for every challenger.

## Limitations

- **New models have little history.** A model released a few months ago has few pairs, all of them young, and its
  price falls fastest in its first year. In early December most of the largest deals were iPhone Air offers: real
  discounts, or an expected price that lags a falling market. The first checked week (7-13.12) had three, all gone
  when checked, so this stays open; such a deal deserves a second look.
- **The deal list follows a few sellers' prices.** The model leaves the seller out (K16), so a seller who prices a
  whole line low fills the list: 17 of the first checked week's top 20 were the platform's own stock, the same phone
  in several colours, and 13 of the second's. Those deals were real, but they are one seller's price lines rather than
  20 separate bargains.
- **Small series are priced from little.** The iPhone SE (2022) 128 GB Mükemmel was expected at 22,183 TL while its
  two sellers asked 17,249 and 17,849 TL on 21.12: the two false alarms of the second checked week. The SE series had
  24 of the 1,307 pairs first seen 15-21.12; a deal on an SE or e model deserves a second look.
- **Prices drift down.** The price index fell about 3% a month in November 2026; a model trained on the weeks before
  prices a phone a little high (bias +1.4% in the backtest, +2.5% on the first night), which flags a few deals too
  many rather than too few.
- **The 80% interval was too narrow in late November** (70-71%, target 75-85%): Black Friday widened the gap between
  sellers beyond what the calibration days had seen. The 95% interval, which decides a deal, held. The valuation page
  states the measured coverage, not a nominal 80%.
- **The seller explains a quarter of the error.** Two sellers ask different prices for the same phone for reasons no
  feature captures (warranty, reputation, stock to clear); the cheap end of that spread is what the deal list finds.
- **Thin segments.** A segment with fewer than 5 offers in 7 days gives the model little to go on; its deals are
  listed with a note (K30). Its 95% coverage fell to 90.7% in the last backtest week.
- **One platform, its own labels.** The conditions are Getmobil's (Premium+, Mükemmel, Premium, Çok İyi, İyi), not a
  common standard, and no source gives battery health per offer.
- **A value the training pairs lack** (a series new to the market) is treated as missing; until the weekly training
  has seen it, the phone is priced from its generation, launch price and age alone.

## Privacy and fairness

- The data are public offers of businesses; no personal data are read. The offer's URL is not read.
- The seller id is read for M2's analysis only. It stays on the machine or runner that read it: the Parquet extract
  is never committed or uploaded, M2's file is not kept, and no report, message or chart names a seller (K12, K22).
- Every output of the model's code (job summaries, the weekly report, MLflow, Telegram) holds aggregates or one
  phone's model, storage and condition, never an offer id.

## Monitoring and maintenance

- **Weekly** (`weekly-retrain`): a challenger is trained and compared with the champion on the last week's new pairs;
  it is promoted when its MAPE is at least 2% lower and its 95% interval covers 92-97% of them, or when the
  champion's 95% interval has left that band and the challenger's is inside it at no higher MAPE. Then the drift
  report.
- **Nightly** (`daily-pipeline`): every offer is scored; the champion's error on the pairs first seen that day is
  measured. An alert goes to Telegram when the 7-day mean error exceeds 1.5 times the champion's test MAPE, when a
  day has more than three times the usual deals, and when a feature, the price or the prediction drifts (PSI > 0.2).
- **Rolling back** is moving the champion flag to an earlier version in `ml.model_versions`
  ([docs/model.md](model.md#in-production-plan-121-124)).
