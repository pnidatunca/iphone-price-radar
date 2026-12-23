# iPhone Price Radar

Daily price intelligence for refurbished iPhones sold in Turkey (iPhone X and newer). Every night the system collects
the offers of all sellers on Getmobil, a refurbished-phone marketplace, together with the official TCMB exchange rate.
A price model estimates what each phone should cost, with an uncertainty interval, and flags offers priced clearly
below the market; the market's figures, the deals and the model's health are published every day.

**Live:** [Streamlit app](https://iphone-price-radar-v1.streamlit.app/) (market, deal radar, valuation, model health;
on the free tier it sleeps when nobody visits, and its wake-up button starts it in under a minute)
· [dbt documentation](https://pnidatunca.github.io/iphone-price-radar/) · [weekly model report](reports/model/weekly.md)
· [pilot market report](reports/2026-11-pilot.md) · [Power BI report](reports/power_bi.md) (export of 10.12.2026)

**Status (9.12.2026):** in production end to end. Nightly collection since 12.10.2026, dbt marts with tests, a price
model retrained every week and scoring every offer every night, monitoring with Telegram alerts, and the Streamlit app.
It runs at no cost: GitHub Actions, Neon's free PostgreSQL, DagsHub and Streamlit Community Cloud.

## At a glance

| | |
|---|---|
| Data | One row per offer and day: about 1,800 offers a day in December 2026; 363 sellers and 105 models and storage sizes seen from 12.10 to 23.12.2026 ([data card](docs/data_card.md)) |
| Model | LightGBM with monotonic constraints and conformal intervals (M2-ns). On new prices it misses by 6.9% on average against 7.8% for segment medians; its 95% interval covered 92-96% of them every test week ([model card](docs/model_card.md)) |
| Deals | An offer below the 95% interval and at least 8% below the expected price, with the model's reasons (SHAP) |
| Operations | 15 GitHub Actions workflows; over 600 tests; dbt tests on every build; a weekly Parquet archive and a tested restore |

## First findings

From the [pilot market report](reports/2026-11-pilot.md), 12 October – 4 November 2026:

- **A model one year older sells for about 22% less in dollars**, from 1-year-old to 8-year-old models and for Pro and
  non-Pro models alike.
- **Comparing sellers pays.** Where ten or more sellers offer the same phone in the same condition, the cheapest offer
  is typically 18% (about 8,800 TL) below the median.
- **Condition labels cost less than they appear to.** Within the same seller, Premium is priced like Mükemmel; segment
  medians suggest a 10% discount only because the platform's own, cheaper store sells most Premium offers.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="reports/figures/2026-11/depreciation-dark.svg">
  <img src="reports/figures/2026-11/depreciation-light.svg" alt="On a log scale, the price over the US launch price falls from 2.3 for one-year-old models to 0.4 for eight-year-old ones, close to a straight line of 22.1% a year.">
</picture>

The [EDA notebook](notebooks/eda.ipynb) takes the data apart further: the device (model and storage) explains 96% of
the variance of the log price, and the seller more than half of what the device, condition and week leave.

## Architecture

```mermaid
flowchart LR
    GM["Getmobil<br/>public pages"] --> CR["Crawler<br/>robots.txt, one request at a time"]
    TCMB["TCMB<br/>exchange rates"] --> FX["fx-rates"]
    subgraph neon["Neon PostgreSQL"]
        RAW[("raw, ref, ops")]
        CORE[("core")]
        MARTS[("marts")]
        ML[("ml")]
    end
    CR --> RAW
    FX --> RAW
    RAW -->|"dbt build + tests"| CORE
    CORE --> MARTS
    CORE -->|"weekly retrain"| TRAIN["Champion / challenger"]
    TRAIN -->|"model files"| DH[("DagsHub storage<br/>private")]
    TRAIN -->|"runs, metrics, SHAP"| MLF["MLflow on DagsHub"]
    TRAIN --> ML
    CORE -->|"nightly scoring"| ML
    ML -->|"views"| MARTS
    RAW -->|"weekly archive"| DH
    MARTS --> APP["Streamlit app"]
    MARTS --> PBI["Power BI"]
    MARTS --> REP["Reports, analyses"]
    RAW -.->|"health checks"| TG["Telegram alerts"]
    ML -.->|"error, deals, drift"| TG
```

The crawl, the rate download, the dbt build, the training, the scoring, the archive and the checks run as scheduled
GitHub Actions jobs ([docs/pipeline.md](docs/pipeline.md) describes each one and the schedule). The app and Power BI
read the marts only, through a read-only role. No published output names a seller: the app shows offers with a link to
the platform, the reports and the dashboard show aggregates or anonymous labels.

| Layer | What runs | Read more |
|---|---|---|
| Collection | A polite crawler for Getmobil's variant pages (every seller of every in-stock variant), validation, a nightly load into PostgreSQL, a weekly Parquet archive, health checks | [pipeline](docs/pipeline.md), [feasibility](docs/feasibility.md), [data card](docs/data_card.md) |
| Analytics | dbt staging, core and marts; a refurbished-iPhone price index; SQL analyses; market reports; a four-page Power BI report | [dbt docs](https://pnidatunca.github.io/iphone-price-radar/), [analyses](docs/analyses.md), [Power BI report](reports/power_bi.md) and [model](docs/power_bi.md) |
| Model | Offer-price pairs, a rolling backtest, LightGBM with monotonic constraints, conformalised quantile intervals, the deal rule, SHAP explanations | [model](docs/model.md), [model card](docs/model_card.md), [EDA](notebooks/eda.ipynb) |
| MLOps | Weekly champion/challenger training with a fixed promotion rule, MLflow, nightly scoring and error tracking, PSI drift, rollback by a flag | [model in production](docs/model.md#in-production-plan-121-124), [weekly report](reports/model/weekly.md) |
| App | Streamlit: Market, Deal radar, Valuation, Model health | [streamlit](docs/streamlit.md) |

## Data sources

| Source | Role |
|---|---|
| Getmobil | Refurbished-device marketplace (multiple sellers) |
| TCMB | Official daily USD/TRY rates, used to normalise prices |
| Trendyol | Not collected: dropped on 19.10.2026 because it blocks requests from GitHub Actions. The adapter (refurbished and new iPhones) stays in the code, disabled |

## Data collection policy

- Only public product and category pages are requested; paths disallowed by `robots.txt` are never requested.
- Each source requests only a fixed list of URL forms; sorting, filters, search, seller pages and internal APIs are
  refused in code.
- One connection per site, 2–3.5 seconds between requests, one run per day.
- The crawler identifies itself as a bot by name (`IphonePriceRadar`), never as a browser; see
  [For site owners](#for-site-owners).
- No personal data is collected.
- Prices mean the same on every platform: `price_tl` is what a buyer pays today for the offer, `list_price_tl` the
  price before a temporary discount that the page itself shows for that offer (Trendyol's sticker price before the
  automatic basket promotion, Getmobil's struck-through price), or `price_tl` when the page shows
  none, and `promo_pct` the discount between the two. An implausible earlier price is not stored and is reported;
  per-user coupons are ignored.
- Raw catalogue data (images, descriptions, product lists) is not republished. Only aggregated analyses and model
  outputs are shown, with links to the original product pages.

## For site owners

The crawler of this project identifies itself as:

```text
IphonePriceRadar/<version>
```

- It runs once a day, sends one request at a time with 2–3.5 seconds between requests, and follows `robots.txt`,
  including groups addressed to `IphonePriceRadar`. `robots.txt` is read again on every run.
- It reads public product and category pages only and stores prices, stock and product attributes (model, storage,
  colour, condition, battery range where the page shows one) with the seller's numeric id. It does not store seller
  names, store links, legal details (official names, tax and registration numbers, e-mail addresses, addresses) or
  any other personal data.
- It does not republish your catalogue: only aggregated statistics and model outputs are shown, with links back to
  your product pages.

To exclude your site, add a `User-agent: IphonePriceRadar` group with `Disallow: /` to your `robots.txt`; it is read
on every run. For anything else, please [open an issue](https://github.com/pnidatunca/iphone-price-radar/issues).
Exclusion requests are honoured from the next run on.

## Repository

| Path | Contents |
|---|---|
| `src/price_radar/ingest` | Polite HTTP client, robots.txt, URL allowlists, the RSC (React flight) decoder, the source adapters |
| `src/price_radar/fx`, `storage`, `archive` | TCMB rates, loading into PostgreSQL, the Parquet archive, retention and restore |
| `src/price_radar/transform`, `dbt/` | The dbt runner; staging, core and mart models, tests, analyses and the device seed |
| `src/price_radar/model` | Dataset, backtest, models, conformal intervals, production training and scoring, SHAP, drift |
| `src/price_radar/analysis`, `notebooks/` | Analysis runner, report charts, EDA tables and the notebook |
| `src/price_radar/monitoring`, `notify` | Health checks and Telegram |
| `app/` | The Streamlit app |
| `reports/` | Market reports, the weekly model report, the Power BI export, figures |
| `docs/` | Method and operations |
| `tests/` | The pytest suite, with page fixtures and synthetic offers |

## Development

Requires [uv](https://docs.astral.sh/uv/).

```bash
uv sync               # create the environment (Python 3.12)
uv run pytest         # run the tests
uv run ruff check .   # lint
```

The dbt, retention and model-table tests need a local PostgreSQL they may wipe:
`RADAR_TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/postgres uv run pytest`.

Configuration lives in `config/settings.yaml`. Secrets (database URL, tokens) are read from environment variables;
copy `.env.example` to `.env` for local runs. [docs/pipeline.md](docs/pipeline.md) lists the commands of each step.

## Limitations

- **One platform.** The other Turkish sources checked, in Phase 0 ([docs/feasibility.md](docs/feasibility.md)) and in a
  wider scan on 19.10.2026, block automated requests, forbid them in their terms or had no refurbished iPhone in stock;
  prices elsewhere may differ.
- **The data depend on Getmobil's pages.** A site change stops collection until the adapter is fixed; it happened on
  15.10.2026 and on 8.12.2026, which is a missing day.
- **Deals are leads, not verdicts.** The listing may show what the features do not (a battery, a scratch); the share of
  real deals among the top 20 is not measured yet. The [model card](docs/model_card.md) lists the model's limits.
