# Data card: refurbished iPhone offers on Getmobil

What the data of iPhone Price Radar are, how they are collected, what they cover and where to be careful. The
[model card](model_card.md) describes the model trained on them; [docs/pipeline.md](pipeline.md) the jobs that collect
and transform them. Figures as of 9.12.2026.

## Summary

| | |
|---|---|
| Content | Every seller's offer for every in-stock refurbished iPhone variant on Getmobil, once a day, with the TCMB USD/TRY rate |
| Unit | One offer (a variant sold by one seller) on one day it is in stock |
| Scope | iPhone X and newer; iPhone 8, 8 Plus and the first SE are left out (K21) |
| Period | Daily from 12.10.2026; one day missing (below) |
| Size | About 1,500–1,950 offers a day. 12.10–23.12.2026 (72 days, no data on 8.12): 6,952 offers, 17,219 offer-price pairs, 363 sellers, 105 models and storage sizes |
| Storage | Neon PostgreSQL (`raw`, `ref`, `ops`, `core`, `marts`, `ml` schemas); every complete week also as Parquet in a private DagsHub repository |
| Published | Aggregates only: the Streamlit app, the reports, the dbt documentation (no rows). Offer-level data stay private |

## Collection

- **Source pages.** Getmobil's model listings are read only to find the variants (model × storage × colour ×
  condition, × SIM type on some models). Each variant's own page names the selected seller and every other seller with
  price and stock; that page gives the offers. The JSON-LD of the page is not used: it lists at most the ten cheapest
  sellers and leaves out the selected one ([docs/feasibility.md](feasibility.md)).
- **Crawler.** One run a day, one request at a time with 2–3.5 seconds between requests, `robots.txt` read on every
  run, a fixed list of allowed URL forms, and a bot User-Agent (`IphonePriceRadar`). A run uses about 750–900 requests.
- **Time.** The `daily-pipeline` job is scheduled at 04:47 Turkey time, but GitHub starts scheduled jobs late at busy
  times, on some days in the afternoon or the evening (1.12.2026 at 21:05). `snapshot_date` is the Turkey date of the
  run and `fetched_at` the time of each page: a day's prices are those on sale when its run read them.
- **Exchange rate.** Prices of day D are converted with the TCMB USD forex selling rate announced on the last business
  day before D, so a weekend uses Friday's bulletin.

## Fields

An offer as the crawler writes it (`raw.offer_snapshots`, validated by `price_radar.ingest.schemas.RawOffer`):

| Field | Meaning |
|---|---|
| `offer_key` | `getmobil:{variant id}:{seller id}`: stable for an offer while it is listed |
| `snapshot_date`, `fetched_at` | The day of the run and the time the page was read |
| `model`, `storage_gb`, `color`, `sim_type` | The variant, read from the page's data, not the URL (`sim_type`: physical or eSIM only) |
| `condition_raw` | Getmobil's condition label: Premium+, Mükemmel, Premium, Çok İyi, İyi |
| `seller_id`, `is_buybox` | The seller's numeric id, and whether it is the seller the page selects |
| `price_tl` | What a buyer pays today for this offer |
| `list_price_tl`, `promo_pct` | A struck-through earlier price when the page shows one for this offer, else `price_tl`; the discount between the two |
| `stock_qty`, `in_stock` | Units in stock; an out-of-stock page yields no offer |
| `product_url`, `offer_url` | The variant's page, and the link that opens it with this seller selected |
| `payload`, `payload_hash`, `parser_version` | The offer's data as the page gives it (stored only when it changes), its hash, and the parser that read it |

`core.fct_offer_daily` adds the device facts from the seed (generation, series, release date, US launch price), the age
on the day, the segment (model + storage + condition) and the price in dollars. The
[dbt documentation](https://pnidatunca.github.io/iphone-price-radar/) describes every column of every table.

## Coverage and gaps

- **Missing day: 8.12.2026.** Getmobil changed the data its listing pages carry; both runs of the day stopped at the
  first page with no offers, and the crawler was fixed on 9.12. A page shows only today's prices, so the day cannot be
  collected later. Daily charts join 7.12 to 9.12.
- **15.10.2026** is complete: Getmobil moved its catalogue that morning and the scheduled run collected nothing, but a
  manual run after the fix collected 1,731 offers the same day.
- **Every other day** since 12.10.2026 has a complete run.
- **Listing drift.** The listings come from a search index that lags the variant pages and reorders while it is read:
  two or three variants a day are missing after a second reading. The crawler then also reads variants seen on recent
  days, so a variant still on sale is usually collected; a variant new that day can be missed until the listing shows
  it.
- **In stock only.** An offer that sells out is gone from the data until it returns; an offer that leaves the list is
  not necessarily sold.

## Quality checks

- **Validation.** Every offer is validated before loading; a rejected one is kept with its reason in
  `raw.rejected_offers`. An implausible struck-through price (below the paid price, or a discount above 50%) is not
  stored and is counted.
- **dbt tests** run on every build (unique keys, required columns, accepted values, value checks such as positive
  prices); a failure fails the nightly job.
- **Health checks** after every run and again in the afternoon: no complete run, fewer than half of the 7-day average
  offers, listing pages that flag the crawler as a bot, a request budget nearly spent, more than 5% rejected offers,
  stale exchange rates. Findings go to Telegram.
- **Device reference.** `dbt/seeds/devices.csv` gives a source for each row; a model on sale without a row fails the
  weekly check.
- **Outliers for the model:** a price below 0.1 or above 5 times the launch price, or below half or above twice the
  day's segment median. Five offer-price pairs of 17,219 in 12.10–23.12.2026.

## Privacy

- The data are public offers of businesses. Seller names, store links and slugs (which can contain personal names) are
  never stored; only the numeric seller id is, and it is never published.
- No report, chart, message or job summary names a seller; where sellers are compared they carry anonymous labels
  (K22).
- Offer-level extracts (Parquet) stay on the machine or runner that made them: never committed, never uploaded as
  artifacts. The archive is in a private repository, and the upload refuses a repository that is not private.
- A site can exclude the crawler in its `robots.txt` ([For site owners](../README.md#for-site-owners)).

## Caveats for analysis

- **Asking prices, not sale prices.** An offer that disappears may have sold, sold out or been withdrawn.
- **One platform.** Getmobil's own store sells about 18% of the offers, usually cheaper than other sellers; its share
  moves the medians ([pilot report](../reports/2026-11-pilot.md)).
- **Getmobil's own labels.** The conditions are not a common standard, and no page gives battery health per offer.
- **Medians move with the mix.** The day's median price changes when the models on sale change; the price index holds
  a basket fixed for a month, but it is not age adjusted.
- **Repricing.** An offer's price changes about 0.64 times a week, often by a small amount; a price change is not
  necessarily news.
- **Colour names** are given anew for most models, so a colour says which phone it is (see the
  [EDA notebook](../notebooks/eda.ipynb)).

## Retention and versions

- **Retention.** The detail (offers and the fact table) is kept 90 days in the database, rejected offers 30 days, run
  records 180 days; the marts keep their daily figures permanently. Deletion is on since 14.12.2026
  (`retention.delete`): the first offer rows (12-18.10.2026) go on 17.01.2027, then one week every Monday. Every
  complete week is in the archive and can be restored ([docs/reprocessing.md](reprocessing.md)).
- **Parser versions.** `parser_version` names the parser of each row (`getmobil-2` since list prices were added). The
  listing parser reads both layouts Getmobil has used (up to 7.12.2026 and from 8.12.2026).

## Uses

- **Intended:** market analysis of refurbished iPhones in Turkey, training and testing the price model, finding offers
  priced below the market.
- **Not for:** judging a seller, estimating what phones sell for, other platforms or private sales, or any use that
  republishes the catalogue.
