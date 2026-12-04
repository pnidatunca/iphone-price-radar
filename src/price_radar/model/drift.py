"""The weekly drift report (plan 12.4, K18): how far this week's offers, their prices and the champion's predictions
have moved from the four weeks before, as a Population Stability Index (PSI) per column.

    python -m price_radar.model.drift [DATA] [--run-id ID] [--summary FILE] [--annotate]
                                      [--notify always|problems|never] [--no-mlflow]

DATA is the extract of python -m price_radar.model.dataset extract (default data/model/offer_daily.parquet). The
compared rows are the offer-price pairs the model trains and is tested on (outliers left out): those first seen in the
7 days up to the extract's last day against those first seen in the 28 days before. The columns are the model's
features, the dollar price and the champion's expected dollar price.

A numeric column with more than 20 distinct values in the reference weeks is cut at their deciles; the others
(generation, storage and the text columns) are compared value by value. The device's age grows every day by
construction, so it is compared in whole years: the deciles of four weeks are a few days wide and a week later every
offer has aged out of its bin (the first run gave age a PSI of 2.4 with the same mix of models).

PSI = sum over the bins of (this week's share - the reference share) x ln(this week's share / the reference share). A
share of zero counts as 0.0001, so a value new this week (a new model) raises the PSI without making it infinite.
Below 0.1 is stable, 0.1-0.2 moderate and above 0.2 drift, which is reported (plan 12.4).

The figures go to ops.drift_reports, one row per column and week (the plan puts the weekly summary in
ops.model_monitoring, whose row per day the nightly scoring replaces, so the weekly figures have a table of their own),
to the MLflow run of the training that tested on the same week (metrics psi_<column> and psi_max), to the job summary
and, when a column drifts, to Telegram. Only shares are shown, never an offer or a seller (K12, K22). Drift is a
warning: the command exits 0 unless it fails.
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from price_radar.model import dataset
from price_radar.model.models import CATEGORICAL, NUMERIC

log = logging.getLogger(__name__)

CURRENT_DAYS = 7
REFERENCE_DAYS = 28  # plan 12.4: the four weeks before
PREDICTION = "predicted_usd"
COLUMNS = (*NUMERIC, *CATEGORICAL, "price_usd", PREDICTION)
MAX_VALUES = 20  # a numeric column with more distinct values in the reference is cut at its deciles
WHOLE_YEARS = ("age_years",)  # grows every day by construction: compared in whole years
BINS = 10
FLOOR = 1e-4  # the share a bin without rows counts as
MODERATE, DRIFT = 0.1, 0.2  # plan 12.4: above 0.2 is reported
MIN_ROWS = 100  # pairs in each window for a PSI worth reading

DRIFT_DDL = """
create schema if not exists ops;
create table if not exists ops.drift_reports (
    week_end        date not null,
    column_name     text not null,
    psi             double precision not null,
    status          text not null,
    method          text not null,
    largest_change  text not null,
    reference_share double precision not null,
    current_share   double precision not null,
    week_start      date not null,
    reference_start date not null,
    current_rows    integer not null,
    reference_rows  integer not null,
    model_version   text,
    run_id          text,
    computed_at     timestamptz not null default now(),
    primary key (week_end, column_name)
);
"""


@dataclass(frozen=True)
class ColumnDrift:
    column: str
    psi: float
    method: str  # "deciles" or "values"
    largest: str  # the bin or value that adds most to the PSI
    reference_share: float
    current_share: float

    @property
    def status(self) -> str:
        return "drift" if self.psi > DRIFT else "moderate" if self.psi > MODERATE else "stable"

    @property
    def change(self) -> str:
        return f"{self.largest}: {100 * self.reference_share:.1f}% → {100 * self.current_share:.1f}%"


def _bin_labels(edges: np.ndarray) -> list[str]:
    labels = [f"< {edges[0]:,.4g}"]
    labels += [f"{low:,.4g}–{high:,.4g}" for low, high in zip(edges[:-1], edges[1:], strict=True)]
    return [*labels, f"≥ {edges[-1]:,.4g}"]


def shares(reference: pd.Series, current: pd.Series) -> tuple[pd.Series, pd.Series, str]:
    """Both windows' shares over the same bins, labelled for a reader: the reference deciles for a numeric column with
    many values, the values themselves otherwise."""
    reference, current = reference.dropna(), current.dropna()
    if pd.api.types.is_numeric_dtype(reference) and reference.nunique() > MAX_VALUES:
        values = reference.to_numpy(dtype="float64")
        edges = np.unique(np.quantile(values, np.linspace(0, 1, BINS + 1)[1:-1]))
        labels = _bin_labels(edges)

        def binned(column: pd.Series) -> pd.Series:
            codes = np.searchsorted(edges, column.to_numpy(dtype="float64"), side="right")
            return pd.Series(codes).value_counts(normalize=True)

        ref, cur = binned(reference), binned(current)
        index = range(len(labels))
        ref, cur = ref.reindex(index, fill_value=0.0), cur.reindex(index, fill_value=0.0)
        ref.index = cur.index = labels
        return ref, cur, "deciles"
    ref = reference.astype(str).value_counts(normalize=True)
    cur = current.astype(str).value_counts(normalize=True)
    index = ref.index.union(cur.index)
    return ref.reindex(index, fill_value=0.0), cur.reindex(index, fill_value=0.0), "values"


def whole_years(ages: pd.Series) -> pd.Series:
    years = np.floor(ages.dropna().to_numpy(dtype="float64")).astype(int)
    return pd.Series([f"{y}–{y + 1} years" for y in years], dtype="object")


def column_drift(column: str, reference: pd.Series, current: pd.Series) -> ColumnDrift:
    if column in WHOLE_YEARS:
        reference, current = whole_years(reference), whole_years(current)
    ref, cur, method = shares(reference, current)
    method = "whole years" if column in WHOLE_YEARS else method
    r, c = np.maximum(ref.to_numpy(), FLOOR), np.maximum(cur.to_numpy(), FLOOR)
    parts = (c - r) * np.log(c / r)
    k = int(np.argmax(parts))
    return ColumnDrift(column, float(parts.sum()), method, str(ref.index[k]), float(ref.iloc[k]), float(cur.iloc[k]))


@dataclass
class Report:
    week_start: date
    week_end: date
    reference_start: date
    current_rows: int
    reference_rows: int
    model_version: str | None
    columns: list[ColumnDrift] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    mlflow_run_id: str | None = None

    @property
    def drifted(self) -> list[ColumnDrift]:
        return [c for c in self.columns if c.status == "drift"]


def report(
    pairs: pd.DataFrame,
    predict: Callable[[pd.DataFrame], np.ndarray] | None = None,
    *,
    model_version: str | None = None,
    min_rows: int = MIN_ROWS,
) -> Report:
    """This week's pairs against the four weeks before; `predict` gives the champion's expected dollar prices."""
    clean = pairs[~pairs["outlier"]]
    end = pairs["last_seen"].max().normalize()
    start = end - pd.Timedelta(days=CURRENT_DAYS - 1)
    reference_start = start - pd.Timedelta(days=REFERENCE_DAYS)
    seen = clean["first_seen"]
    current = clean[(seen >= start) & (seen <= end)].copy()
    reference = clean[(seen >= reference_start) & (seen < start)].copy()
    result = Report(start.date(), end.date(), reference_start.date(), len(current), len(reference), model_version)
    if min(len(current), len(reference)) < min_rows:
        result.notes.append(
            f"too few pairs for a PSI: {len(current):,} this week and {len(reference):,} in the four weeks before"
            f" (at least {min_rows} each)"
        )
        return result
    columns = [c for c in COLUMNS if c != PREDICTION]
    if predict is None:
        result.notes.append("no champion yet: its predictions are not compared")
    else:
        current[PREDICTION], reference[PREDICTION] = predict(current), predict(reference)
        columns.append(PREDICTION)
    result.columns = [column_drift(c, reference[c], current[c]) for c in columns]
    return result


def write(conn: Any, report: Report, run_id: str | None = None) -> None:
    """The week's rows replace any earlier report of it."""
    rows = [
        (
            report.week_end,
            c.column,
            c.psi,
            c.status,
            c.method,
            c.largest,
            c.reference_share,
            c.current_share,
            report.week_start,
            report.reference_start,
            report.current_rows,
            report.reference_rows,
            report.model_version,
            run_id,
        )
        for c in report.columns
    ]
    with conn.transaction():
        conn.execute(DRIFT_DDL)
        conn.execute("delete from ops.drift_reports where week_end = %s", (report.week_end,))
        with conn.cursor() as cur:
            cur.executemany(
                "insert into ops.drift_reports (week_end, column_name, psi, status, method, largest_change,"
                " reference_share, current_share, week_start, reference_start, current_rows, reference_rows,"
                " model_version, run_id) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                rows,
            )


def training_run(conn: Any, week_end: date) -> str | None:
    """The MLflow run of the latest training tested on the week that ends on `week_end`."""
    if conn.execute("select to_regclass('ml.model_versions')").fetchone()[0] is None:
        return None
    row = conn.execute(
        "select mlflow_run_id from ml.model_versions where test_end = %s and mlflow_run_id is not null"
        " order by trained_at desc limit 1",
        (week_end,),
    ).fetchone()
    return None if row is None else row[0]


def mlflow_metrics(report: Report) -> dict[str, float]:
    metrics = {f"psi_{c.column}": c.psi for c in report.columns}
    if report.columns:
        metrics["psi_max"] = max(c.psi for c in report.columns)
    return metrics


def markdown(report: Report) -> str:
    before = report.week_start - timedelta(days=1)
    model = f"; predictions of the champion {report.model_version}" if report.model_version else ""
    lines = [
        "### Drift (PSI)",
        "",
        f"Pairs first seen {report.week_start:%d.%m}–{report.week_end:%d.%m.%Y} ({report.current_rows:,}) against the"
        f" four weeks before, {report.reference_start:%d.%m}–{before:%d.%m} ({report.reference_rows:,}){model}."
        f" Above {DRIFT} is drift, {MODERATE}–{DRIFT} moderate.",
    ]
    if report.columns:
        lines += ["", "| Column | PSI | Status | Largest change |", "|---|---:|---|---|"]
        for c in sorted(report.columns, key=lambda c: -c.psi):
            lines.append(f"| {c.column} | {c.psi:.3f} | {c.status} | {c.change} |")
    if report.notes:
        lines += ["", *(f"- {note}" for note in report.notes)]
    if report.mlflow_run_id:
        lines.append(f"\nAdded to MLflow run `{report.mlflow_run_id}`.")
    return "\n".join(lines) + "\n"


def headline(report: Report) -> str:
    if not report.columns:
        return f"week {report.week_start:%d.%m}–{report.week_end:%d.%m.%Y}: no PSI ({'; '.join(report.notes)})"
    if report.drifted:
        names = ", ".join(f"{c.column} {c.psi:.2f}" for c in report.drifted)
        return f"week {report.week_start:%d.%m}–{report.week_end:%d.%m.%Y}: drift in {names}"
    top = max(report.columns, key=lambda c: c.psi)
    return (
        f"week {report.week_start:%d.%m}–{report.week_end:%d.%m.%Y}: no column above {DRIFT}"
        f" (largest {top.column} {top.psi:.2f})"
    )


def message(report: Report) -> str:
    head = "[WARN]" if report.drifted else "[OK]"
    lines = [f"{head} iPhone Price Radar, drift", headline(report)]
    lines += [f"- {c.column}: {c.change}" for c in report.drifted]
    return "\n".join(lines)


def main(argv: Iterable[str] | None = None) -> int:
    from price_radar.archive.parquet_export import TOKEN_NAME, DagsHubStore, describe, quiet_clients, secret_parts
    from price_radar.config import database_url, load_settings, secret
    from price_radar.model.production import MlflowTracker, Versions, load_champion
    from price_radar.notify import telegram

    parser = argparse.ArgumentParser(prog="python -m price_radar.model.drift")
    parser.add_argument("data", nargs="?", type=Path, default=dataset.DEFAULT_OUT)
    parser.add_argument("--run-id", help="recorded with the rows")
    parser.add_argument("--summary", type=Path, help="append a Markdown summary to this file (the job summary)")
    parser.add_argument("--annotate", action="store_true", help="print GitHub Actions annotations")
    parser.add_argument("--notify", choices=["always", "problems", "never"], default="problems")
    parser.add_argument("--no-mlflow", action="store_true", help="do not add the figures to the MLflow run")
    args = parser.parse_args(list(argv) if argv is not None else None)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")
    quiet_clients()

    settings = load_settings()
    url, token = database_url(), secret(TOKEN_NAME)
    if settings.archive is None or not url or not token:
        print(f"the drift report needs settings.archive, NEON_DATABASE_URL and {TOKEN_NAME} (environment or .env)")
        return 2
    try:
        import psycopg

        pairs = dataset.offer_price_pairs(dataset.load(args.data))
        with psycopg.connect(url, connect_timeout=30, autocommit=True) as conn:
            champion = load_champion(Versions(conn), DagsHubStore(settings.archive, token))
            predict = None if champion is None else (lambda rows: np.exp(champion.model.predict(rows)))
            result = report(pairs, predict, model_version=champion.version if champion else None)
            write(conn, result, args.run_id)
            run = None if args.no_mlflow else training_run(conn, result.week_end)
        if run and result.columns:
            MlflowTracker(settings.archive.repository, token).add(
                run, mlflow_metrics(result), {"drift": "yes" if result.drifted else "no"}
            )
            result.mlflow_run_id = run
        elif not args.no_mlflow:
            result.notes.append("no training tested on this week in MLflow: the figures are in ops.drift_reports only")
    except Exception as error:  # reported the same way, without secrets
        text = describe(error, secret_parts(token, url))
        print(f"drift report failed: {text}")
        if args.annotate:
            print(f"::error title=Drift::{text}")
        if args.notify != "never":
            telegram.send(f"[ALERT] iPhone Price Radar, drift report\n{text}")
        return 1
    summary = markdown(result)
    print(summary)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as f:
            f.write(summary)
    if args.annotate:
        print(f"::{'warning' if result.drifted else 'notice'} title=Drift::{headline(result)}")
    if args.notify == "always" or (args.notify == "problems" and result.drifted):
        telegram.send(message(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
