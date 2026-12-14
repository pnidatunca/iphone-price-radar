# Rebuilding the permanent marts

The marts (`marts.daily_segment_prices`, `daily_market`, `offer_lifecycle`, `price_index`) are incremental dbt models
with `full_refresh: false`. The raw detail they summarise is deleted after 90 days (plan 8.3), so `dbt build
--full-refresh` must never rebuild them from what is left: dbt ignores the flag for these models. A rebuild is a
deliberate step and drops the table first.

## When a rebuild is needed

| Change | What to rebuild | Signal |
|---|---|---|
| Segment basis (`vars.segment_condition` in `dbt/dbt_project.yml`) | `core.fct_offer_daily` (a full refresh is fine), `daily_segment_prices`, `offer_lifecycle`, `price_index_basket`, `price_index` | test `segment_basis_unchanged` fails |
| Index base period, renewal start or basket rules (`vars.index_*`) | nothing: `price_index` writes all its days again when a basket changes | test `price_index_current_baskets` fails only if days from older baskets remain (a later base start) |
| A bug in a mart's SQL | that mart | — |
| A parser fix that corrects raw rows | the marts that read the changed columns | — |

## Retention

The `Retention` step of the nightly `daily-pipeline` runs after a clean dbt build (`price_radar.archive.retention`,
plan 8.3, K6). How long each table keeps its rows is set in `config/settings.yaml` (`retention`):

| Table | Keeps | First rows that go |
|---|---|---|
| `raw.offer_snapshots`, `core.fct_offer_daily` | 90 days | week 2026-W42, from 17.01.2027 |
| `raw.rejected_offers` | 30 days | every week older than that on the first night it deletes (on 3.12.2026: 12.10 to 1.11) |
| `ml.offer_scores` | 30 days | once the table exists (Phase 3) |
| `ops.pipeline_runs` | 180 days | from 17.04.2027, a run only once no kept row refers to it |

The marts, `ref.*`, `ops.archive_runs` and `ops.retention_runs` are permanent. Rows go in whole ISO weeks, so a table
holds between its days and six more. Nothing is deleted unless every check passes, and all deletions of a night are
one transaction:

- every week of an archived table (`raw.offer_snapshots`, `raw.rejected_offers`, `ops.pipeline_runs`) that loses rows
  has its file recorded in `ops.archive_runs`, the file is in the DagsHub storage with its recorded size, and the rows
  the database holds for the week are exactly the archived ones (the archive's SHA-256 over the rows);
- every mart has processed the detail days that go.

`raw.offer_snapshots` stores an offer's payload only on the day it changed. An offer still listed after the cut whose
first kept row has no payload keeps the latest payload row before the cut (its anchor); `stg_offer_snapshots` carries
the payload from it and leaves the rows before the latest cut (`ops.retention_runs.kept_from`) out. Each cut week is
recorded in `ops.retention_runs`; after its cut the archive refuses to rewrite the week with fewer rows.

With `retention.delete` set to `false` the step only reports what it would delete and the result of the checks (job
summary and an annotation). The owner switched it on on 14.12.2026, after `archive-check` run 49304714270 (Actions,
Run workflow) had restored the eight archived weeks (2026-W42 to W49), found every mart rebuilt from them equal to
production's, and reported no failed check. The step sends a Telegram message for every night it deletes a week and
for a failed check; a failed check deletes nothing and turns the job red.

## While raw holds every day (until 17.01.2027)

Collection started on 12.10.2026 and the first offer rows are deleted from 17.01.2027, so until then the raw tables
still hold the whole history and a rebuild is a drop and a build:

```sql
drop table marts.daily_segment_prices;  -- and every other table of the list above
```

Then run the `transform` workflow (Actions, Run workflow) with `select` empty, or locally from a network that reaches
Neon:

```bash
uv run python -m price_radar.transform.runner build
```

## After the retention step

Older rows exist only in the weekly Parquet archive. A rebuild loads the archive into a scratch database, builds the
models there and copies the mart over. The `archive-check` workflow does steps 1 to 3 on a throwaway server: it is the
test of this procedure.

1. **Restore** into an empty PostgreSQL 18 (a local server or a Neon branch). The command reads `ops.archive_runs`
   and the newer raw rows from production (`NEON_DATABASE_URL`) and the files from DagsHub (`DAGSHUB_USER_TOKEN`),
   checks each file against its record and loads it; then the raw rows newer than the last archived week and
   `ref.fx_rates`:

   ```bash
   uv run python -m price_radar.archive.restore load --target "$SCRATCH_URL"
   ```

2. **Build** every model on it:

   ```bash
   NEON_DATABASE_URL="$SCRATCH_URL" uv run python -m price_radar.transform.runner build
   ```

3. **Compare** its marts with production's, on the settled days (before the last three, which the nightly run
   still computes again), in counts and column names only:

   ```bash
   uv run python -m price_radar.archive.restore compare --target "$SCRATCH_URL"
   ```

4. **Replace** the production mart with the rebuilt one, a deliberate step taken after reading the comparison. The dump
   holds the mart's rows (seller keys for some marts): keep it out of the repository and delete it afterwards.

   ```bash
   pg_dump --table=marts.daily_segment_prices --no-owner --no-privileges "$SCRATCH_URL" > mart.sql
   psql "$NEON_DATABASE_URL" -c "drop table marts.daily_segment_prices"
   psql "$NEON_DATABASE_URL" -f mart.sql
   ```

   The next `transform` run grants the reader role access again and carries the mart on incrementally.

Neon cannot be reached from the corporate network (port 5432): run steps 1, 3 and 4 from home or in GitHub Actions.
