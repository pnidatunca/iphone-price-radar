# How the pipeline runs

Every scheduled and manual job of iPhone Price Radar, in the order the data flows. The [README](../README.md) has the
overview and the architecture diagram; the other pages of `docs/` hold the method of each step.

## Collection

One collection run of one source writes `offers.jsonl` and `run_summary.json` (`data/` is not committed):

```bash
uv run python -m price_radar.ingest.run --source getmobil --out data/runs/getmobil --max-requests 40
```

The manual `access-test` workflow runs the same command on GitHub Actions with `--summary-only`; it keeps no data
and writes only counts and timings to the job summary.

The `daily-pipeline` workflow runs every morning at 04:47 Turkey time, with a fallback at 08:47 that does nothing if
that day's run is already loaded (GitHub sometimes drops scheduled runs, and often starts them hours late). Each source
(Getmobil) gets one full run, loaded into Neon with `python -m price_radar.storage.snapshots load`: one row per offer
and day in `raw.offer_snapshots` (the payload only when the offer changed), rejected offers in `raw.rejected_offers`
and one health row per run in `ops.pipeline_runs`. A run that collects no offer fails. Nothing is uploaded as an
artifact.

The listing pages are read only to find the variants; the offers come from each variant's page, which lists every
seller ([docs/feasibility.md](feasibility.md)). Getmobil has changed its site twice since collection began: on
15.10.2026 it moved its catalogue to new paths, and on 8.12.2026 it changed the data its listing pages carry. Both times
the crawler collected nothing until the adapter was fixed; the second change cost one day of data (the
[data card](data_card.md) lists it).

## Exchange rates

The `fx-rates` workflow runs every morning and stores the TCMB bulletins that are not stored yet in `ref.fx_rates`
(`python -m price_radar.fx.tcmb`, then `python -m price_radar.storage.fx_rates load`). Prices of day D are converted
with the USD forex selling rate announced on the last business day before D.

## Archive

The `weekly-archive` workflow runs on Mondays and copies every complete ISO week (Monday to Sunday, Turkey time) of
`raw.offer_snapshots`, `raw.rejected_offers` and `ops.pipeline_runs` to Parquet files in the private DagsHub
repository's storage, one file per table, platform and week (`raw/offer_snapshots/platform=getmobil/2026-W44.parquet`),
with the rows exactly as the table holds them (`python -m price_radar.archive.parquet_export`). Nothing is uploaded
unless the DagsHub API reports the repository as private. Each file is read back and recorded in `ops.archive_runs`
(rows, first and last day, SHA-256 of the rows and of the file); the retention step deletes detail rows only from weeks
recorded there. Weeks not archived yet are caught up, the last two weeks are compared again and rewritten if rows were
added later, and a manual run can pick one week (`--week 2026-W44`).

## Transform (dbt)

After loading, the nightly job builds the dbt project in `dbt/` (`python -m price_radar.transform.runner build`, which
takes the connection from `NEON_DATABASE_URL` and never prints it):

| Layer | Schema | Models |
|---|---|---|
| Staging (views) | `staging` | `stg_offer_snapshots` rebuilds every day's full offer: the payload of the offer's latest change, and list prices of rows stored before the column existed; `stg_fx_rates`, `stg_devices` |
| Core | `core` | `dim_device`, `dim_condition` (seed `ref.condition_map`), `dim_seller` (numeric ids only), `fct_offer_daily`: one row per offer and day with its segment and its price in lira and in dollars (the TCMB rate announced before the day) |
| Marts (permanent) | `marts` | `daily_segment_prices` (day × segment: offers and price distribution), `daily_market`, `daily_condition_premiums` (what a seller asks for a condition against its own Mükemmel offer of the same device), `daily_seller_positions` (where each seller prices against the segment's median seller), `offer_lifecycle` (one row per offer over its life), `price_index_basket` and `price_index` (refurbished iPhone price index, TL and USD, its basket renewed monthly) |
| Model views | `marts` | `deal_radar`, `valuations`, `model_versions`, `model_monitoring`, `drift_reports`: what the model wrote, for the read-only role |

A segment is model + storage + condition. The marts are incremental with `full_refresh: false`: their raw detail is
deleted after 90 days, so each run computes the last 3 days again (a later run may add offers to them) and keeps the
rest; [docs/reprocessing.md](reprocessing.md) describes a deliberate rebuild. A failed model or test fails the nightly
run and goes to Telegram; an offer whose model or condition label the reference tables lack is a warning. The
`transform` workflow runs the build alone. CI builds the project twice on a throwaway PostgreSQL with synthetic offers
and requires a full rebuild to give the same marts.

`dbt/seeds/devices.csv` is the device reference: one row per model and storage size from the iPhone X on, with
generation, series, US release date, the US launch price Apple announced and Apple Türkiye's launch price (TL), each
with its source. Model names are spelled as the normaliser writes them. dbt loads it into `ref.devices` as a seed, in
every build; `tests/test_devices.py` validates each row first. The `ref-devices` workflow loads it as soon as the file
changes and every Monday checks that each model and storage size in `raw.offer_snapshots` has a row
(`python -m price_radar.storage.devices check`): an unknown model fails the job and goes to Telegram, an unknown size
is a warning.

## Retention

After a clean build the retention step deletes the detail past its retention (raw offers and the fact table 90 days,
rejected offers 30, run records 180) in whole weeks, and only weeks whose rows match their archived file (`python -m
price_radar.archive.retention`). It deletes since 14.12.2026 (`retention.delete` in `config/settings.yaml`; set to false
it only reports what it would delete); the first offer rows go on 17.01.2027. `python -m price_radar.archive.restore`
loads the archive back into a scratch PostgreSQL to rebuild a mart; the manual `archive-check` workflow runs that
restore on a throwaway server, builds the models there and compares the rebuilt marts with production's.

## Documentation and BI

The dbt documentation (every model and column, the tests and the lineage graph) is published from CI's throwaway
server to GitHub Pages: <https://pnidatunca.github.io/iphone-price-radar/>. It holds no data rows, and before each
upload CI checks the generated files for anything that names the production database
(`python -m price_radar.transform.runner check-docs`). Power BI imports the same marts through a read-only role;
[docs/power_bi.md](power_bi.md) describes the model and the DAX measures.

## Analyses and reports

The analyses (depreciation by age, condition differences, the spread between sellers, supply) and the headline figures
of the market reports are SQL files in `dbt/analyses/` over the marts. The manual `analysis` workflow runs them
read-only on Neon (`python -m price_radar.analysis.run`) and puts their tables in the job summary and a 14-day
artifact: aggregates only, sellers ranked rather than named. The report charts are drawn from those tables
(`python -m price_radar.analysis.charts`, in the same artifact). [docs/analyses.md](analyses.md) describes each method
and what to read with care.

The [EDA notebook](../notebooks/eda.ipynb) shows the data behind the model's choices. The manual `eda` workflow runs it
on a runner's extract, checks that its outputs are aggregates only and commits it.

## Model

`python -m price_radar.model.dataset extract` reads the daily offers read-only into a local Parquet file, which is
never committed. `python -m price_radar.model.backtest` turns them into offer-price pairs, trains the baseline (M0, the
segment median), a log-linear hedonic model (M1) and gradient boosted trees with monotonic constraints (M2-ns, the
production model, without the seller; M2 with it), and tests them week by week on pairs first seen in the test week.
The manual `backtest` workflow runs it on GitHub Actions and keeps aggregates only.

In production:

- **Weekly** (`weekly-retrain`, Mondays): a challenger is trained and compared with the champion on the last week's
  new pairs and promoted under a fixed rule; model files go to the private DagsHub storage with their SHA-256, runs and
  versions to MLflow on DagsHub, rows to `ml.model_versions`. The challenger's SHAP table and a drift report (PSI of
  the week's offers, prices and predictions against the four weeks before) follow, and the workflow commits the
  [weekly model report](../reports/model/weekly.md).
- **Nightly** (the Score step of `daily-pipeline`, or `score` by hand): the champion prices every offer of the day into
  `ml.offer_scores`, flags the deals and explains each deal with SHAP, values every device and condition on sale into
  `ml.valuations`, and measures its error on the prices first seen that day (`ops.model_monitoring`).

[docs/model.md](model.md) describes the method and the results; the [model card](model_card.md) says what the model is
for, how well it works and where it fails.

## App

The Streamlit app in `app/` is the public live view of the marts. The Market page shows the day's figures, the price
index, depreciation by model age and the price of each condition. Deal radar lists the latest day's deals with
filters, a link to each offer and why the model expects more; Valuation gives the expected price and 80% range of a
chosen model, storage and condition with its explanation; Model health shows the model in production, its error on new
prices night by night, the checked precision@20 of the deal list, the weekly trainings and the drift report. It reads the marts only, through a read-only database
role (the model's tables reach it through views), and caches them for two hours; [docs/streamlit.md](streamlit.md)
describes the role and the deployment on Streamlit Community Cloud. Run it locally with
`uv run --group app streamlit run app/streamlit_app.py` and `RADAR_READER_URL` set.

## Health checks and alerts

Health checks (`python -m price_radar.monitoring.health`) run after every nightly run and again in the afternoon
(`health-check` workflow), because a run that never started sends no failure e-mail. GitHub starts the afternoon
check hours late, often after midnight; such a run checks the day it was scheduled for (`--scheduled 17:17`), not
the new day, whose nightly run has not started yet (until 9.12.2026 that raised a false alarm almost every night).
Errors: no complete run today
or yesterday, offers below half of the 7-day average, listing pages that flag the crawler as a bot. Warnings: the
request budget nearly spent, more than 5% rejected offers, stale TCMB rates. An error turns the job red; with the
`TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` secrets set, the nightly summary and every finding also go to Telegram
(`python -m price_radar.notify.telegram chat-id` finds the chat id after you message the bot). The model adds its own
alerts: a rising error on new prices, an unusual number of deals and drift.

## Schedule

| Workflow | When (Turkey time) | What |
|---|---|---|
| `daily-pipeline` | daily 04:47, fallback 08:47 | crawl, load, dbt build, retention report, scoring, health check |
| `fx-rates` | daily 06:13 | TCMB bulletins |
| `weekly-archive` | Mondays 06:37 | Parquet archive of the complete weeks |
| `ref-devices` | Mondays 07:07, and when the seed changes | device reference load and check |
| `weekly-retrain` | Mondays 10:37 | challenger training, promotion, SHAP, drift, weekly report |
| `health-check` | daily 17:17 | health checks again |
| `source-probe` | 1st of the month | watch of a candidate source |
| `ci` | every push | lint, tests, dbt on a throwaway PostgreSQL, the notebook, dbt docs to Pages |
| `transform`, `score`, `analysis`, `backtest`, `eda`, `archive-check`, `access-test` | by hand | one step alone |

GitHub starts scheduled runs late at busy times, sometimes by many hours: a day's snapshot is taken when its run
starts.
