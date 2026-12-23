# Price model

The price model of Phase 3 (plan 11) estimates what an offer should cost from what it is: model, storage, condition,
age. The production model flags offers priced clearly below that (deals). This page describes the training set,
the models built so far and how they are tested, and gives the latest results. The [model card](model_card.md) sums
up the production model: its use, its measured quality and its limits; the [EDA notebook](../notebooks/eda.ipynb)
shows the data behind its choices.

Status (8.12.2026): training set, M0, M1, M2 and M2-ns (LightGBM with monotonic constraints), M2-ns's conformal
intervals and the deal rule, all in the rolling backtest; M2-ns trained weekly, promoted by a champion/challenger rule
and scoring and valuing every offer each night; a weekly drift report and SHAP explanations; the app's Deal radar,
Valuation and Model health pages read it all through mart views.

## Training set

`python -m price_radar.model.dataset extract` reads one row per in-stock offer and day from `core.fct_offer_daily`
in a read-only transaction and writes it to a local Parquet file (default `data/model/offer_daily.parquet`). The
file holds numeric seller ids, which M2 needs for seller premiums, so it stays on the machine or the runner that made
it. `data/` and `*.parquet` are never committed (K12), and no workflow uploads the file.

- **Offer-price pairs (plan 11.3).** One offer at one price is one training row, however long it stays on sale.
  Otherwise an offer on sale for 60 days at the same price would weigh 60 times. A pair's features are those of the
  day it was first seen, and its dollar price uses that day's TCMB rate (plan 5.4). On 12.10-7.11: 7,405 pairs from
  42,872 offer-days.
- **Target (plan 11.2).** The log of the dollar price.
- **Outliers (plan 9).** An offer-day is an outlier when its dollar price is below 0.1 or above 5 times the US
  launch price, or, in a segment with at least 3 offers that day, below half or above twice the segment's median. A
  pair is an outlier when its first day is. Outliers are left out of training and testing. On 12.10-7.11: 1 pair.
- **Thin segments (K30).** A pair is in a thin segment when the segment had fewer than 5 offers in the 7 days up to
  its first day. Errors are reported for thin and dense segments apart.

## Models

| Code | Model | Status |
|---|---|---|
| M0 | Baseline: the median log price of the segment's pairs first seen in the 30 days before the test week. A segment without any falls back to its earlier pairs, then to the device (model and storage, any condition), the model, all pairs | Done |
| M1 | Log-linear hedonic model, least squares: age, log US launch price, log2 storage, Pro, condition (against Mükemmel), eSIM | Done |
| M2-ns | LightGBM with monotonic constraints, without the seller: the production model for valuations and deals (K16) | Done |
| M2 | M2-ns with the seller as a feature; for seller premiums only | Done |

M2-ns reads generation, storage, age, the US launch price, the series, the condition and the SIM type. The colour
was left out on 4.12.2026 (see Results): colour names belong to one model each, so the model used it for which phone
it is.
It may not price a phone higher for being older, nor lower for more storage or a dearer launch price, all else equal
(monotonic constraints, plan 11.4). The condition is a category: Getmobil's Premium+, Mükemmel and Premium share one
level of the common scale but not one price.

M1 is for coefficients one can read, not for prediction. Dummies for every series predict a little better (MAPE 9.2%
against 9.7% on 1-7.11) but carry the same information as the launch price, which turns the launch price coefficient
negative and meaningless. The Pro flag keeps it interpretable.

## Backtest

`python -m price_radar.model.backtest` tests every model week by week (plan 11.6):

- Each fold's test week is one of the latest 7-day periods. Its training set is the pairs first seen in the 83 days
  before it (the 90-day window, plan 11.3), with at least 10 days of them.
- The test week is scored on the pairs **first seen in it** (`new`), which no model has seen (K15). That is the
  measure that counts. It is scored again on **every pair on sale** in it (`on sale`), which includes pairs the model
  trained on. A large gap between the two means the model memorises offers.
- Metrics: MAPE, the median absolute percentage error (MdAPE) and the mean absolute error in lira at each pair's
  rate. They are reported by fold, pooled over the folds, and for new pairs by series, condition and segment density.

The output (`data/model/backtest`: CSV files and `backtest.md`) holds aggregates only. A table with a column that
identifies a seller or an offer is refused (K22).

On Neon, run the **backtest** workflow by hand (Actions → backtest → Run workflow). It extracts the offers into the
runner's temporary directory and puts the results in the job summary and a 14-day artifact. Locally:

```bash
uv sync --group model
uv run python -m price_radar.model.dataset extract   # needs NEON_DATABASE_URL
uv run python -m price_radar.model.backtest
```

## Intervals and deals (plan 11.7, K10)

`ConformalInterval` gives M2-ns an interval for 80% of new pairs (valuations) and one for 95% (deals). Two quantile
LightGBM models give a lower and an upper bound; on a calibration set they never saw, the bounds are widened by the
score that the share asked for of calibration pairs do not exceed (conformalised quantile regression). Coverage on new
pairs then holds whatever the quantile models' quality, as long as new pairs resemble the calibration pairs. LightGBM
refuses monotonic constraints with the quantile objective, so the bounds go without them.

In the backtest the bounds train on the first 80% of a fold's training days and calibrate on the last 20%
(`model.calibration_share`); M2-ns itself trains on all of them. Each test week reports the coverage and the median
width of both intervals for dense and thin segments (K30, target 75-85% and 92-97%), and the deal rule: a price below
the 95% interval's lower bound and at least 8% below M2-ns's expected price (`model.deal_min_discount`). Its counts are
the deals a day the rule would list: new deals for new pairs, and for pairs on sale the deals listed on a day.

## In production (plan 12.1-12.4)

**Weekly training** (`weekly-retrain` workflow, Mondays 10:37 Turkey time; `python -m price_radar.model.production
train`). The last 7 days are the test week. A challenger M2-ns with its 80% and 95% intervals trains on the pairs first
seen in the 83 days before it, and both it and the champion, trained a week earlier, are scored on the pairs first
seen in the test week. The challenger is promoted when:

1. its MAPE is at least 2% (relative) below the champion's (`model.promote_min_improvement`), and
2. its 95% interval covers 92-97% of the new pairs;

or when the champion's 95% interval has left 92-97% on the test week while the challenger's is inside it, at no higher
MAPE (decided 8.12.2026). On 1-7.12.2026 the challenger was not 2% better (6.94% against 6.99%), but the champion's
interval covered 91.8% of the new pairs and it flagged 51 deals against the challenger's 16: a champion whose deal
rule no longer holds should not stay for being about as accurate.

The plan also asks the 80% interval to cover 75-85%. That condition is reported but does not decide: in the backtest
the 80% interval fell to 70% in the weeks around Black Friday while the 95% one, which the deal rule uses, held, and a
rule that no model meets would freeze the champion. The first model is promoted as there is no champion yet. A
promoted model is the model that was measured; it is not trained again with the test week.

Every challenger is kept: its trees and intervals as JSON (LightGBM's text format, no pickle) in the private DagsHub
storage, and a row in `ml.model_versions` with its metrics, the champion's on the same week, the decision, the reason
and the file's SHA-256. Each training is an MLflow run on the DagsHub repository's tracking server, registered as a
version of the model `m2-ns`, with the alias `champion` when promoted. M2 is trained on the same week for its metrics
only; its file would hold seller ids and is not kept. The report, aggregates only, is committed to
[reports/model/weekly.md](../reports/model/weekly.md), which also keeps the repository active (GitHub turns scheduled
workflows off after 60 days without activity).

**Nightly scoring** (the `Score` step of `daily-pipeline`; `python -m price_radar.model.score`). The champion prices
every in-stock offer of the day: expected price and the 80% and 95% bounds in lira at the day's rate, the deal score
and the deal flag of K10 (outliers are never deals), a thin-segment note (K30) and, for deals, the explanation
below. The rows go to `ml.offer_scores`, kept 30 days. Telegram gets the counts and the five largest deals by model,
storage and condition, never a seller. The same run values every device and condition on sale in the last 30 days as
a typical offer of its segment (its most common colour and SIM type, the device's age that day): expected price, 80%
interval and explanation go to `ml.valuations`, which the app's Valuation page reads, so the app needs neither the
model nor its storage.

**Monitoring.** The pairs first seen each night are priced before any model trains on them, so the champion's error
on them (fresh error) is measured, not estimated; it goes to `ops.model_monitoring` with the day's deal counts. An
alert goes out when the 7-day mean fresh error exceeds 1.5 times the champion's MAPE on its test week, and when a day
has more than three times the median deals of the 14 days before (and more than 10).

**Drift** (the `Drift` step of `weekly-retrain`, after the training; `python -m price_radar.model.drift`). The
pairs first seen in the last 7 days are compared with those first seen in the 28 days before, column by column,
with a Population Stability Index (K18: our own calculation, no Evidently): the model's features and the colour,
the dollar price and the champion's expected price. A numeric column with more than 20 distinct values is cut at the reference
weeks' deciles, the others are compared value by value. Age grows every day by construction, so it is compared in
whole years: cut at deciles, the first run gave it a PSI of 2.4 with the same mix of models. A share of zero counts
as 0.0001, so a model new this week raises the PSI without making it infinite. Below 0.1 is stable, 0.1-0.2
moderate and above 0.2 drift, which goes to Telegram as a warning. Each column's PSI, status and largest change
(the bin or value whose share moved most) go to `ops.drift_reports`, to the week's MLflow run (`psi_<column>`,
`psi_max`) and to the weekly report. The plan puts the weekly summary in `ops.model_monitoring`; that table has one
row per day, which the nightly scoring replaces, so the weekly figures have a table of their own.

**Explanations** (plan 11.9; `price_radar.model.explain`). SHAP values come from LightGBM itself (TreeSHAP,
`pred_contrib`), so no other library is needed: for each pair, one value per feature and a base value (the model's
mean prediction) that add up to its prediction. The model predicts the log price, so the values multiply in prices:
an expected price is the base price times (1 + effect) for every feature, and a deal's explanation reads "Pro Max
series +22%, 256 GB +8%, condition İyi −6%".
- **Each training** reports the challenger's values on its test week: the mean size of each feature's effect, by
  group of features and by condition, series, storage and SIM, in the weekly report. MLflow gets the same table,
  a chart and `shap_<feature>` metrics.
- **Each night** every deal keeps its explanation in `ml.offer_scores.explanation` (JSON): the base price in dollars
  and lira and every feature's effect, largest first.

Generation, series, US launch price and age all follow from which phone it is. The model may use any of them for the
same difference, and SHAP splits the credit between them, so their sum ("the phone") means more than any one of them.

A manual run of `weekly-retrain` with `reports_only` reports on the latest week without training or committing: the
drift and the champion's SHAP values on the pairs first seen in the last 7 days.

**Rolling back** is moving the champion flag to an earlier version; the next night scores with it:

```sql
begin;
update ml.model_versions set champion = false where champion;
update ml.model_versions set champion = true, promoted_at = now() where version = '20261203-073712';
commit;
```

## Labelled deals (plan 11.8)

Coverage and error say how well the model prices; they cannot say whether a flagged deal is one a buyer would take.
Once a week the top 20 deals are checked one by one, and **precision@20** is the share of real deals among them.

1. **Export** (`python -m price_radar.model.labels export`): the deals of the last 7 scored days in `ml.offer_scores`,
   each offer once, on the day of its highest deal score, ranked by that score. The first 20 are stored in
   `ml.deal_labels`, with the model version, prices and days flagged, and written to
   `data/labels/deals_<last day>.csv` for Excel in Turkish (`;`, UTF-8 with a byte-order mark). The week's list is
   fixed from then on: a later export of the same week writes the stored list with its labels.
2. **Check** within a day or two, before the listings sell
   (`python -m price_radar.model.labels evidence <file>`). Each offer's price is compared with the other sellers of
   the same phone on the day it was flagged, from the stored offers of that day: the other sellers of the same
   variant, or, when it had none, the other sellers of the same model, storage and condition in other colours (the
   offer's own seller left out). Its page is opened once, as the nightly crawl does: does it show the device the
   offer was parsed as (model, storage, condition), and is the offer still on sale? Getmobil's pages carry no
   description of a seller's own unit, so a defect can only show in the platform's condition grade, which the model
   already uses. The command writes a proposed label, reason and note with the evidence (counts and prices, never a
   seller) into every unlabelled row of the file, by the rules below, and keeps the rows already labelled; every row
   is reviewed before loading. A page that cannot be read leaves an offer that passed the price check `unsure`,
   `unclear`.
3. **Load** (`python -m price_radar.model.labels load <file>`): the file is checked row by row against the stored
   list (rank and device) and stored only if every row is right; loading it again changes nothing. It prints
   precision@20, the reasons of the false alarms and the counts by model.

| Label (in the file) | Code | When |
|---|---|---|
| gerçek fırsat | `deal` | The page shows the parsed device (model, storage, condition); on the day it was flagged the offer was at least 5% below the median of the other sellers of the same phone; no disclosed defect or missing part explains the price. |
| değil | `not_deal` | Not a deal, with one reason: `parse_error` (ayrıştırma: another device), `defect` (kusur: disclosed defect or missing part), `battery` (pil: low battery health), `stale_expected` (piyasa: other sellers asked as little, the expected price lags the market), `other` (diğer, said in the note). |
| belirsiz | `unsure` | Cannot be told: `gone` (kalkmış: the listing is gone) or `unclear` (yetersiz: too little to compare with). |

Precision@20 = real / (real + not): the unsure are left out and reported next to it, the listings gone among them
(decision of 14.12.2026). An offer no longer on sale when checked is still compared with its day's prices: one that
was not at least 5% below the others was no deal (`not_deal`, `stale_expected`); one that was stays `unsure`, `gone`
(decision of 14.12.2026), because a listing withdrawn within days may have sold or may have been a pricing error, and
the page cannot tell which. A real deal can sell within days, so many listings gone would bias precision downward.
The false alarms' reasons point at the next feature or rule: many `stale_expected` mean the model lags a falling
market, many `parse_error` a parser fix.

The list is offer-level: it stays under the git-ignored `data/` (K12), export, evidence and load refuse to run on GitHub
Actions (public logs) and print counts only, and the file has no offer key, seller id or seller name column; its link is
the one the Deal radar page shows (K22). A note may not hold a link and must not name a seller. `ml.deal_labels` is kept
for good, and the app reads it only through the weekly figures of `marts.deal_precision`.

### Weekly results

| Week (scored days) | Model | Listed | Real | Not | Unsure | Precision@20 |
|---|---|---|---|---|---|---|
| 7-13.12.2026 (6 days, no data on 8.12) | 20261207-081658 | 20 | 11 | 0 | 9 (all gone) | 100% (11 of 11) |
| 17-23.12.2026 (7 days) | 20261207-081658 (18), 20261221-170811 (2) | 20 | 5 | 2 | 13 (8 gone, 5 no other seller) | 71% (5 of 7) |

Both weeks together: 16 real deals of 18 decided, 89% (95% interval 65-99%).

The first week, checked on 14.12.2026:

- **No false alarm.** Every page showed the parsed device, and every offer was 8-52% below the median of the other
  sellers of the same phone on its day. The 11 still on sale had not changed their price. With 11 decided offers the
  measure is rough: the 95% interval of 11 out of 11 starts at 72% (Clopper-Pearson). No false alarm also means no
  reason to change the rule or `model.deal_min_discount` (8%) yet.
- **Nine listings were gone within a day to a week**, among them all three iPhone Air offers and three iPhone 12
  256 GB offers priced only 300 TL above the same seller's 128 GB: sold, or withdrawn as a pricing error. Whether the
  iPhone Air deals of early December were real stays open.
- **One seller makes most of the list.** 17 of the 20 offers were the platform's own stock (Getmobil selling its own
  phones), each phone priced alike in several colours (iPhone 12 128 GB and 256 GB İyi, iPhone 13 128 GB İyi,
  iPhone 14 Plus 128 GB Mükemmel), 14-52% below the other sellers; the other three came from two sellers. The deals
  are real, but the top 20 shows one seller's price lines rather than 20 separate bargains: the seller is the part of
  the spread the model leaves out (K16). One row per seller and phone on the Deal radar page would show more of the
  market.
- **Thin comparisons.** Two offers had a single other seller to compare with, and six had none in their own colour
  and were compared with other colours.
- By model: iPhone 12 9 listed (5 real, 4 gone), iPhone 13 4 (4 real), iPhone 14 Plus 4 (2 real, 2 gone), iPhone Air
  3 (3 gone).

The second week, checked on 23.12.2026 (the third, 14-20.12, was not listed):

- **The first false alarms: iPhone SE (2022) 128 GB Mükemmel.** Two offers flagged on 21.12 at 17,249 and 17,849 TL
  against an expected 22,183 TL were each other's only comparison, 3% apart, so neither was 5% below the other
  seller: the expected price stood above what the market asked (`stale_expected`). The SE series is small (24 of the
  1,307 pairs first seen 15-21.12), so the model has little to set its level from.
- **Precision 71% (5 of 7).** With seven decided offers the 95% interval is 29-96%: the week alone says little, both
  weeks together say 89% (16 of 18).
- **More offers could not be decided.** Eight were gone when checked (four of them iPhone 13 128 GB İyi offers of one
  seller, 35-37% below the others), and five had no other seller of the same model, storage and condition on their
  day: an iPhone SE (2020) 256 GB İyi and an iPhone 15 Pro Max 1 TB İyi, both thin segments, and three iPhone 12
  128 GB İyi offers of one seller in three colours.
- **The list is less one seller's.** 13 of the 20 were the platform's own stock (17 the first week), and the 20 came
  from seven sellers (three). Four of the five real deals were the platform's (an iPhone 13 128 GB İyi and an
  iPhone 12 64 GB İyi in three colours, 20-39% below the other sellers); the fifth was an iPhone XR 64 GB Mükemmel,
  16% below.
- **Two champions.** 18 offers were flagged by 20261207-081658 on 17-21.12 (both false alarms among them), two by
  20261221-170811 on 23.12 (one real, one gone): too few to compare the two.
- By model: iPhone 12 8 listed (3 real, 5 unsure), iPhone 13 5 (1 real, 4 unsure), iPhone SE (2022) 2 (2 not),
  iPhone XR 1 (real), iPhone 14 Plus, 15 Pro, 15 Pro Max and SE (2020) 1 each (unsure).

## Results

Data 12.10-3.12.2026, 4 folds: test weeks 6-12.11, 13-19.11, 20-26.11 and 27.11-3.12; 6,262 new pairs in all (backtest
runs 47073356271 and 47074034335).

| Model | MAPE, new | MdAPE, new | MAE, new | Bias, new | MAPE, on sale |
|---|---|---|---|---|---|
| M0 | 7.7% | 5.9% | 4,774 TL | +3.6% | 8.8% |
| M1 | 9.7% | 7.4% | 5,887 TL | | 10.4% |
| **M2-ns** | **6.9%** | **5.0%** | **4,323 TL** | +1.4% | 7.4% |
| M2 (seller, analysis only) | 5.3% | 3.6% | 3,253 TL | | 4.7% |

- **M2-ns beats M0 on new pairs:** MAPE 10% lower, median error 15% lower, and less biased (the median new pair is
  priced 1.4% too high against M0's 3.6%: prices fell over the window). It is the production model (plan 11.6).
- **No sign of memorisation.** M2-ns errs a little more on all pairs on sale than on new ones, not less.
- **The seller explains about a quarter of M2-ns's error** (M2: 5.3%). Most of the rest is the spread between
  sellers of the same phone that no feature captures; its cheap end is what deal detection looks for (K16).
- **Recency weights did not help.** M2-ns-recent (a pair weighs half per 21 days before the cutoff) gave the same MAPE
  (6.9%), a bias of 1.2% and no steadier coverage. M2-ns stays unweighted.
- **The colour was a proxy, and is left out.** The first SHAP report on the champion (pairs first seen 28.11-4.12)
  gave the colour a mean effect of 10.9%, second only to age (42.3%) and above the launch price (7.6%). A colour adds
  little to a phone's price, but Apple names the colours anew for most models, so a colour name tells the model which
  phone it is. Without it, on the four test weeks up to 4.12 (6,313 new pairs, backtest run 47304114146):

  | M2-ns | MAPE | MdAPE | MAE | Bias |
  |---|---|---|---|---|
  | with the colour | 6.9% | 4.8% | 4,392 TL | +0.7% |
  | **without** | **6.9%** | **4.7%** | 4,428 TL | **+0.2%** |

  The same error with less bias and one feature fewer, and the explanations no longer credit the colour for the
  phone. The challengers trained from 7.12.2026 leave it out (`LEFT_OUT` in `models.py`); the first of them,
  20261207-081658, became the champion on 8.12.2026. `M2-ns-colour` repeats the experiment.

M2-ns's intervals on new pairs (median width against the expected price):

| Test week | 80%: coverage | 80%: width | 95%: coverage | 95%: width | 95%, thin segments |
|---|---|---|---|---|---|
| 6-12.11 | 82.4% | 23.5% | 96.1% | 43.5% | 95.3% |
| 13-19.11 | 77.7% | 21.4% | 95.8% | 44.5% | 96.4% |
| 20-26.11 | 71.1% | 20.8% | 95.7% | 41.6% | 96.6% |
| 27.11-3.12 | 70.1% | 23.2% | 92.3% | 40.5% | 90.7% |

- **The 95% interval, which the deal rule uses, meets its target (92-97%) every week**, thin segments included but
  for the last week (90.7%, 162 pairs).
- **The 80% interval falls short in the last two weeks** (target 75-85%). Its bias is small, so the prices did not move
  as much as they spread: the late-November weeks (Black Friday was on 27.11) widened the gap between sellers beyond
  what the calibration days had seen. A conformal interval assumes the test week resembles the calibration days; the
  weekly retraining calibrates on the latest days again, and the coverage is monitored. The valuation page states the
  measured coverage rather than a nominal 80%.

The deal rule K10 (below the 95% lower bound and at least 8% below the expected price):

| Test week | New deals a day | Deals listed a day | Median discount |
|---|---|---|---|
| 6-12.11 | 0.6 | 3.3 | 17.8% |
| 13-19.11 | 1.1 | 1.1 | 19.3% |
| 20-26.11 | 4.4 | 8.1 | 14.2% |
| 27.11-3.12 | 5.3 | 12.0 | 12.6% |

That is within the plan's aim of a few to 20 deals a day (plan 11.7). The rise in late November follows the wider
spread of the same weeks. Whether the deals are real is measured with precision@20 on labelled deals (plan 11.8):
all 11 decided offers of the first week, 7-13.12.2026, were real ([Labelled deals](#labelled-deals-plan-118)).

M1's coefficients on the latest fold of the first backtest (data 12.10-7.11, 5,912 pairs):

| Term | Effect |
|---|---|
| One more year of age | −23.0% |
| US launch price | elasticity 0.85: a launch price 10% higher, a price about 8.5% higher |
| Pro and Pro Max | +10.5% beyond their launch price |
| Double the storage at the same launch price | −2.8%: the market pays less for storage than Apple's price step |
| İyi, against Mükemmel | −8.1% |
| Premium | −2.8% |
| Premium+ | +0.1% |
| eSIM-only | −7.1% (few offers) |

The condition terms compare offers across sellers, like segment medians do: Getmobil's own store sells most Premium
offers below other sellers. The figures within the same seller are in the
[pilot report](../reports/2026-11-pilot.md) (Premium −0.1%, Premium+ +3.8%, İyi −6.1%). The age term is close to
the report's −22.1% a year, which was fitted on Mükemmel segments.
