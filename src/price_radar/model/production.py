"""The production model's week (plan 12.1-12.3): train a challenger, compare it with the champion, promote it or not,
and keep both where the nightly scoring finds them.

    python -m price_radar.model.production train [DATA] [--run-id ID] [--summary FILE] [--annotate]
                                                 [--notify always|problems|never] [--no-mlflow]

DATA is the extract of python -m price_radar.model.dataset extract (default data/model/offer_daily.parquet). The last
7 days are the test week. The challenger, M2-ns (K16) with its conformal intervals for 80% and 95% of new pairs, trains
on the pairs first seen in the 83 days before it, and both it and the champion are scored on the pairs first seen in
the test week (K15). The champion trained a week earlier, so neither has seen them. The challenger is promoted when
its MAPE is at least `model.promote_min_improvement` (2%) lower than the champion's and its 95% interval covers 92-97%
of the new pairs; the first model is promoted as there is no champion yet. A promoted model is the model that was
measured: it is not trained again with the test week (plan 12.3).

The 80% interval's coverage is reported but does not decide: in the backtest it fell to 70% in the weeks around Black
Friday while the 95% interval, which the deal rule uses, held (docs/model.md).

Every challenger is kept: its trees and intervals as JSON (LightGBM's text format, no pickle) in the private DagsHub
storage, and a row in ml.model_versions with its metrics, the champion's on the same week, the decision and the file's
SHA-256. At most one row is the champion; rolling back is setting that flag on an earlier version. Each training is
also an MLflow run on the DagsHub repository's tracking server (parameters, metrics, the model file), registered as a
version of the model "m2-ns" with the alias "champion" when promoted, with the challenger's SHAP values on the test
week (price_radar.model.explain: a chart, a table and shap_<feature> metrics). M2, the model with the seller, is
trained on the same week for its metrics only (A3); its file, which holds seller ids, is not kept.

The job summary and messages hold aggregates only (K12, K22).
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import logging
import os
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Protocol

import numpy as np
import pandas as pd

from price_radar.model import dataset, explain
from price_radar.model.backtest import IntervalSettings, errors, interval_settings, make_folds, split_calibration
from price_radar.model.models import Boosted, ConformalInterval

log = logging.getLogger(__name__)

MODEL_NAME = "m2-ns"  # in the MLflow registry and the storage
COVERAGE_BANDS = {0.80: (75.0, 85.0), 0.95: (92.0, 97.0)}  # plan 11.7: acceptable coverage on new pairs, in %
PROMOTE_COVERAGE = 0.95  # the interval whose coverage decides a promotion (the deal rule's)

VERSIONS_DDL = """
create schema if not exists ml;
create table if not exists ml.model_versions (
    version          text primary key,
    model            text not null,
    trained_at       timestamptz not null,
    train_start      date not null,
    train_end        date not null,
    test_start       date not null,
    test_end         date not null,
    train_pairs      integer not null,
    test_pairs       integer not null,
    metrics          jsonb not null,
    champion_metrics jsonb,
    champion_before  text,
    decision         text not null,
    reason           text not null,
    path             text not null,
    file_sha256      text not null,
    size_bytes       bigint not null,
    mlflow_run_id    text,
    run_id           text,
    champion         boolean not null default false,
    promoted_at      timestamptz
);
create unique index if not exists model_versions_one_champion on ml.model_versions (champion) where champion;
"""


class ProductionError(RuntimeError):
    """A failure whose message is safe to show."""


@dataclass
class Bundle:
    """A trained M2-ns with its intervals, and what it was trained and tested on."""

    version: str
    trained_at: datetime
    train_start: date
    train_end: date
    test_start: date
    test_end: date
    train_pairs: int
    model: Boosted
    intervals: dict[float, ConformalInterval]

    def to_json(self) -> bytes:
        data = {
            "format": 1,
            "version": self.version,
            "trained_at": self.trained_at.isoformat(),
            "train_start": self.train_start.isoformat(),
            "train_end": self.train_end.isoformat(),
            "test_start": self.test_start.isoformat(),
            "test_end": self.test_end.isoformat(),
            "train_pairs": self.train_pairs,
            "model": self.model.to_dict(),
            "intervals": [interval.to_dict() for interval in self.intervals.values()],
        }
        return json.dumps(data, ensure_ascii=False).encode()

    @classmethod
    def from_json(cls, body: bytes) -> Bundle:
        data = json.loads(body)
        if data.get("format") != 1:
            raise ProductionError(f"unknown model file format {data.get('format')!r}")
        intervals = [ConformalInterval.from_dict(item) for item in data["intervals"]]
        return cls(
            version=data["version"],
            trained_at=datetime.fromisoformat(data["trained_at"]),
            train_start=date.fromisoformat(data["train_start"]),
            train_end=date.fromisoformat(data["train_end"]),
            test_start=date.fromisoformat(data["test_start"]),
            test_end=date.fromisoformat(data["test_end"]),
            train_pairs=int(data["train_pairs"]),
            model=Boosted.from_dict(data["model"]),
            intervals={interval.coverage: interval for interval in intervals},
        )

    def predict(self, rows: pd.DataFrame) -> pd.DataFrame:
        """The expected log dollar price and the bounds of each interval, one row per input row."""
        out = pd.DataFrame({"expected": self.model.predict(rows)}, index=rows.index)
        for coverage, interval in sorted(self.intervals.items()):
            lower, upper = interval.predict(rows)
            out[f"lower_{round(100 * coverage)}"], out[f"upper_{round(100 * coverage)}"] = lower, upper
        return out


def evaluate(bundle: Bundle, test: pd.DataFrame, rule: IntervalSettings) -> dict[str, float]:
    """A bundle's errors on new pairs, its intervals' coverage and the deals its rule flags (aggregates only)."""
    predicted = bundle.predict(test)
    metrics: dict[str, float] = errors(test["price_usd"], np.exp(predicted["expected"]), test["usd_try"])
    actual = test["log_price"].to_numpy(dtype="float64")
    for coverage in bundle.intervals:
        key = round(100 * coverage)
        lower, upper = predicted[f"lower_{key}"].to_numpy(), predicted[f"upper_{key}"].to_numpy()
        metrics[f"coverage_{key}_pct"] = 100 * float(((lower <= actual) & (actual <= upper)).mean())
        width = (np.exp(upper) - np.exp(lower)) / np.exp(predicted["expected"].to_numpy())
        metrics[f"width_{key}_pct"] = 100 * float(np.median(width))
    deal_key = round(100 * rule.deal_coverage)
    if f"lower_{deal_key}" in predicted:
        expected = np.exp(predicted["expected"].to_numpy())
        price = test["price_usd"].to_numpy(dtype="float64")
        deal = (price < np.exp(predicted[f"lower_{deal_key}"].to_numpy())) & (
            (expected - price) / expected >= rule.deal_min_discount
        )
        metrics["deals"] = float(deal.sum())
        metrics["deal_share_pct"] = 100 * float(deal.mean())
    metrics["pairs"] = float(len(test))
    return metrics


def train(pairs: pd.DataFrame, rule: IntervalSettings, *, now: datetime) -> tuple[Bundle, pd.DataFrame]:
    """The challenger, trained on the 83 days before the last 7, and the test week's new pairs."""
    folds = make_folds(pairs, 1)
    if not folds:
        raise ProductionError("too little data for a test week with 10 days of training before it")
    fold = folds[0]
    if fold.new.empty:
        raise ProductionError("no new pairs in the test week")
    model = Boosted().fit(fold.train, fold.test_start)
    fit_part, calibration = split_calibration(fold.train, fold.test_start, rule.calibration_share)
    intervals = {c: ConformalInterval(c).fit(fit_part, calibration) for c in rule.coverages}
    bundle = Bundle(
        version=f"{fold.test_end:%Y%m%d}-{now:%H%M%S}",
        trained_at=now,
        train_start=fold.train["first_seen"].min().date(),
        train_end=fold.train["first_seen"].max().date(),
        test_start=fold.test_start.date(),
        test_end=fold.test_end.date(),
        train_pairs=len(fold.train),
        model=model,
        intervals=intervals,
    )
    return bundle, fold.new


def seller_metrics(pairs: pd.DataFrame) -> dict[str, float]:
    """M2's errors on the same test week (A3); the model itself is not kept."""
    fold = make_folds(pairs, 1)[0]
    m2 = Boosted(seller=True, name="M2").fit(fold.train, fold.test_start)
    return errors(fold.new["price_usd"], np.exp(m2.predict(fold.new)), fold.new["usd_try"])


@dataclass(frozen=True)
class Decision:
    promote: bool
    kind: str  # "first", "promoted" or "kept"
    reason: str


def decide(challenger: dict[str, float], champion: dict[str, float] | None, min_improvement: float) -> Decision:
    """Plan 12.3, with the 95% interval's coverage as the coverage condition (see the module docstring)."""
    key = f"coverage_{round(100 * PROMOTE_COVERAGE)}_pct"
    low, high = COVERAGE_BANDS[PROMOTE_COVERAGE]
    covered = low <= challenger[key] <= high
    coverage = f"95% coverage {challenger[key]:.1f}%"
    if champion is None:
        return Decision(True, "first", f"no champion yet; MAPE {challenger['mape_pct']:.2f}%, {coverage}")
    target = champion["mape_pct"] * (1 - min_improvement)
    better = challenger["mape_pct"] <= target
    text = (
        f"MAPE {challenger['mape_pct']:.2f}% against the champion's {champion['mape_pct']:.2f}% (needs {target:.2f}%)"
    )
    if better and covered:
        return Decision(True, "promoted", f"{text}; {coverage}")
    why = [] if better else ["not 2% better"]
    why += [] if covered else [f"{coverage} outside {low:.0f}-{high:.0f}%"]
    return Decision(False, "kept", f"{text}; {coverage}; kept the champion: {', '.join(why)}")


class Store(Protocol):
    def ensure_private(self) -> None: ...
    def put(self, path: str, body: bytes) -> None: ...
    def get(self, path: str) -> bytes: ...


class Tracker(Protocol):
    def record(
        self,
        bundle: Bundle,
        body: bytes,
        params: dict[str, Any],
        metrics: dict[str, float],
        promote: bool,
        files: dict[str, bytes],
    ) -> str | None: ...


class NoTracker:
    def record(self, bundle, body, params, metrics, promote, files) -> None:
        return None


@dataclass
class Versions:
    """ml.model_versions in Neon."""

    conn: Any

    def champion(self) -> tuple[str, str, str] | None:
        """The champion's version, path and file SHA-256."""
        if self.conn.execute("select to_regclass('ml.model_versions')").fetchone()[0] is None:
            return None
        return self.conn.execute("select version, path, file_sha256 from ml.model_versions where champion").fetchone()

    def record(self, row: dict[str, Any], promote: bool) -> None:
        with self.conn.transaction():
            self.conn.execute(VERSIONS_DDL)
            if promote:
                self.conn.execute("update ml.model_versions set champion = false where champion")
            columns = list(row)
            self.conn.execute(
                f"insert into ml.model_versions ({', '.join(columns)}, champion, promoted_at)"
                f" values ({', '.join(['%s'] * len(columns))}, %s, case when %s then now() end)",
                [*(row[c] for c in columns), promote, promote],
            )


def load_champion(versions: Versions, store: Store) -> Bundle | None:
    """The champion's bundle, after checking the file against its recorded SHA-256."""
    found = versions.champion()
    if found is None:
        return None
    version, path, sha = found
    body = store.get(path)
    if hashlib.sha256(body).hexdigest() != sha:
        raise ProductionError(f"the champion's file {path} is not the one recorded")
    bundle = Bundle.from_json(body)
    if bundle.version != version:
        raise ProductionError(f"{path} holds version {bundle.version}, not {version}")
    return bundle


@dataclass
class Outcome:
    bundle: Bundle
    metrics: dict[str, float]
    champion_version: str | None
    champion_metrics: dict[str, float] | None
    seller_metrics: dict[str, float]
    decision: Decision
    path: str
    explanation: explain.Summary | None = None
    mlflow_run_id: str | None = None
    notes: list[str] = field(default_factory=list)


def week(
    pairs: pd.DataFrame,
    versions: Versions,
    store: Store,
    tracker: Tracker,
    *,
    rule: IntervalSettings,
    min_improvement: float,
    now: datetime,
    run_id: str | None = None,
) -> Outcome:
    """Train, compare, keep and maybe promote (see the module docstring)."""
    store.ensure_private()
    bundle, test = train(pairs, rule, now=now)
    metrics = evaluate(bundle, test, rule)
    champion = load_champion(versions, store)
    champion_metrics = evaluate(champion, test, rule) if champion is not None else None
    decision = decide(metrics, champion_metrics, min_improvement)
    shap = explain.summary(bundle.model, test)
    body = bundle.to_json()
    path = f"models/{MODEL_NAME}/{bundle.version}.json"
    store.put(path, body)
    if hashlib.sha256(store.get(path)).hexdigest() != hashlib.sha256(body).hexdigest():
        raise ProductionError(f"{path}: the stored file differs from the upload")
    m2 = seller_metrics(pairs)
    params = {
        "model": "M2-ns",
        "features": "generation, storage_gb, age_years, us_launch_price_usd, series, condition_raw, sim_type, color",
        "rounds": bundle.model.rounds,
        "train_start": bundle.train_start.isoformat(),
        "train_end": bundle.train_end.isoformat(),
        "test_start": bundle.test_start.isoformat(),
        "test_end": bundle.test_end.isoformat(),
        "train_pairs": bundle.train_pairs,
        "calibration_share": rule.calibration_share,
        "decision": decision.kind,
    }
    tracked = {**metrics, **{f"champion_{k}": v for k, v in (champion_metrics or {}).items()}}
    tracked |= {f"m2_{k}": v for k, v in m2.items() if k != "pairs"}
    tracked |= shap.metrics()
    files = {"shap/importance.png": explain.chart(shap), "shap/summary.md": explain.markdown(shap).encode()}
    mlflow_run_id = tracker.record(bundle, body, params, tracked, decision.promote, files)
    versions.record(
        {
            "version": bundle.version,
            "model": "M2-ns",
            "trained_at": bundle.trained_at,
            "train_start": bundle.train_start,
            "train_end": bundle.train_end,
            "test_start": bundle.test_start,
            "test_end": bundle.test_end,
            "train_pairs": bundle.train_pairs,
            "test_pairs": int(metrics["pairs"]),
            "metrics": json.dumps(_rounded(metrics)),
            "champion_metrics": json.dumps(_rounded(champion_metrics)) if champion_metrics else None,
            "champion_before": champion.version if champion else None,
            "decision": decision.kind,
            "reason": decision.reason,
            "path": path,
            "file_sha256": hashlib.sha256(body).hexdigest(),
            "size_bytes": len(body),
            "mlflow_run_id": mlflow_run_id,
            "run_id": run_id,
        },
        decision.promote,
    )
    return Outcome(
        bundle,
        metrics,
        champion.version if champion else None,
        champion_metrics,
        m2,
        decision,
        path,
        shap,
        mlflow_run_id,
    )


def _rounded(metrics: dict[str, float] | None) -> dict[str, float] | None:
    return None if metrics is None else {k: round(float(v), 4) for k, v in metrics.items()}


def markdown(outcome: Outcome) -> str:
    b, m, c = outcome.bundle, outcome.metrics, outcome.champion_metrics
    lines = [
        "### Weekly training (M2-ns)",
        "",
        f"Challenger {b.version}: trained on {b.train_pairs:,} pairs first seen"
        f" {b.train_start:%d.%m}–{b.train_end:%d.%m}, tested on {int(m['pairs']):,} pairs first seen"
        f" {b.test_start:%d.%m}–{b.test_end:%d.%m.%Y}.",
        "",
        "| Model | MAPE | MdAPE | MAE (TL) | Bias | 80% coverage | 95% coverage | Deals |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
        _row(f"challenger {b.version}", m),
    ]
    if c is not None:
        lines.append(_row(f"champion {outcome.champion_version}", c))
    seller = outcome.seller_metrics
    lines += [
        "",
        f"M2 (with the seller, analysis only) on the same week: MAPE {seller['mape_pct']:.1f}%.",
        "",
        f"**Decision: {outcome.decision.kind}.** {outcome.decision.reason}.",
    ]
    if outcome.mlflow_run_id:
        lines.append(f"MLflow run `{outcome.mlflow_run_id}`.")
    text = "\n".join(lines) + "\n"
    if outcome.explanation is not None:
        text += "\n" + explain.markdown(
            outcome.explanation, title="What drives the challenger's prices (SHAP)", subject="On the test week's "
        )
    return text


def _row(name: str, m: dict[str, float]) -> str:
    return (
        f"| {name} | {m['mape_pct']:.1f}% | {m['mdape_pct']:.1f}% | {m['mae_tl']:,.0f} | {m['bias_pct']:+.1f}%"
        f" | {m.get('coverage_80_pct', float('nan')):.1f}% | {m.get('coverage_95_pct', float('nan')):.1f}%"
        f" | {int(m.get('deals', 0))} |"
    )


def message(outcome: Outcome) -> str:
    m = outcome.metrics
    lines = [
        "[OK] iPhone Price Radar, weekly training",
        f"Challenger {outcome.bundle.version}: MAPE {m['mape_pct']:.1f}%, 95% coverage {m['coverage_95_pct']:.1f}%",
        f"Decision: {outcome.decision.kind}. {outcome.decision.reason}",
    ]
    return "\n".join(lines)


def main(argv: Iterable[str] | None = None) -> int:
    from price_radar.archive.parquet_export import TOKEN_NAME, DagsHubStore, describe, quiet_clients, secret_parts
    from price_radar.config import database_url, load_settings, secret
    from price_radar.notify import telegram

    parser = argparse.ArgumentParser(prog="python -m price_radar.model.production")
    commands = parser.add_subparsers(dest="command", required=True)
    train_cmd = commands.add_parser("train", help="train a challenger, compare it with the champion, maybe promote it")
    train_cmd.add_argument("data", nargs="?", type=Path, default=dataset.DEFAULT_OUT)
    train_cmd.add_argument("--run-id", help="recorded with the version")
    train_cmd.add_argument("--summary", type=Path, help="append a Markdown summary to this file (the job summary)")
    train_cmd.add_argument("--annotate", action="store_true", help="print GitHub Actions annotations")
    train_cmd.add_argument("--notify", choices=["always", "problems", "never"], default="problems")
    train_cmd.add_argument("--no-mlflow", action="store_true", help="do not record the run in MLflow")
    args = parser.parse_args(list(argv) if argv is not None else None)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")
    quiet_clients()

    settings = load_settings()
    url, token = database_url(), secret(TOKEN_NAME)
    if settings.archive is None or not url or not token:
        print(f"training needs settings.archive, NEON_DATABASE_URL and {TOKEN_NAME} (environment or .env)")
        return 2
    try:
        import psycopg

        pairs = dataset.offer_price_pairs(dataset.load(args.data))
        store = DagsHubStore(settings.archive, token)
        tracker: Tracker = NoTracker() if args.no_mlflow else MlflowTracker(settings.archive.repository, token)
        with psycopg.connect(url, connect_timeout=30, autocommit=True) as conn:
            outcome = week(
                pairs,
                Versions(conn),
                store,
                tracker,
                rule=interval_settings(),
                min_improvement=float(settings.model["promote_min_improvement"]),
                now=datetime.now(UTC),
                run_id=args.run_id,
            )
    except Exception as error:  # reported the same way, without secrets
        text = describe(error, secret_parts(token, url))
        print(f"weekly training failed: {text}")
        if args.annotate:
            print(f"::error title=Weekly training::{text}")
        if args.notify != "never":
            telegram.send(f"[ALERT] iPhone Price Radar, weekly training\n{text}")
        return 1
    summary = markdown(outcome)
    print(summary)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as f:
            f.write(summary)
    if args.annotate:
        print(f"::notice title=Weekly training::{outcome.decision.kind}: {outcome.decision.reason}")
    if args.notify == "always" or (args.notify == "problems" and not outcome.decision.promote):
        telegram.send(message(outcome))
    return 0


class MlflowTracker:
    """The MLflow tracking server of the DagsHub repository (https://dagshub.com/<owner>/<repo>.mlflow). The token is
    the password; it goes to MLflow through its environment variables and is never printed."""

    def __init__(self, repository: str, token: str) -> None:
        self.uri = f"https://dagshub.com/{repository}.mlflow"
        self.owner = repository.split("/")[0]
        self._token = token

    def _connect(self):
        import mlflow

        os.environ["MLFLOW_TRACKING_USERNAME"] = self.owner
        os.environ["MLFLOW_TRACKING_PASSWORD"] = self._token
        mlflow.set_tracking_uri(self.uri)
        return mlflow

    def add(self, run_id: str, metrics: dict[str, float], tags: dict[str, str]) -> None:
        """Metrics and tags added to an earlier run (the weekly drift report to the week's training)."""
        from mlflow import MlflowClient

        self._connect()
        client = MlflowClient()
        for key, value in metrics.items():
            client.log_metric(run_id, key, float(value))
        for key, value in tags.items():
            client.set_tag(run_id, key, value)

    def record(self, bundle, body, params, metrics, promote, files) -> str | None:
        import tempfile

        from mlflow import MlflowClient

        mlflow = self._connect()
        mlflow.set_experiment("iphone-price-radar")
        with mlflow.start_run(run_name=f"M2-ns {bundle.version}") as run:
            mlflow.log_params(params)
            mlflow.log_metrics({k: float(v) for k, v in metrics.items() if np.isfinite(v)})
            mlflow.set_tags({"version": bundle.version, "promoted": str(promote).lower()})
            mlflow.log_text(body.decode(), f"model/{bundle.version}.json")
            with tempfile.TemporaryDirectory() as folder:
                for name, content in files.items():  # aggregates only: the SHAP chart and table
                    local = Path(folder) / Path(name).name
                    local.write_bytes(content)
                    mlflow.log_artifact(str(local), Path(name).parent.as_posix())
            run_id = run.info.run_id
        client = MlflowClient()
        with contextlib.suppress(Exception):  # already registered
            client.create_registered_model(MODEL_NAME)
        registered = client.create_model_version(MODEL_NAME, f"runs:/{run_id}/model", run_id=run_id)
        client.set_model_version_tag(MODEL_NAME, registered.version, "version", bundle.version)
        if promote:
            try:
                client.set_registered_model_alias(MODEL_NAME, "champion", registered.version)
            except Exception as err:  # an MLflow server without aliases (plan 12.2): a tag instead
                log.warning("alias not set (%s); tagging the version instead", type(err).__name__)
                client.set_model_version_tag(MODEL_NAME, registered.version, "stage", "champion")
        return run_id


if __name__ == "__main__":
    raise SystemExit(main())
