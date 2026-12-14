"""Labelled deals and precision@20 (plan 11.8): is a deal the model flags really one?

    python -m price_radar.model.labels export [--days 7] [--top 20] [--end YYYY-MM-DD] [--out FILE]
    python -m price_radar.model.labels evidence FILE
    python -m price_radar.model.labels load FILE
    python -m price_radar.model.labels report

**export** takes the deals (K10) of the last `--days` scored days in ml.offer_scores, keeps each offer once, on the day
of its highest deal score, and ranks the offers by that score. The first `--top` are stored in ml.deal_labels without
a label: the week's list, named by its last scored day and fixed from then on (exporting the same week again writes
the stored list with the labels loaded so far). The list is written to a CSV for Excel in Turkish: `;` between
fields, UTF-8 with a byte-order mark, whole lira and a decimal comma. Its rows carry the offer's device, condition,
prices, deal score, the day it was flagged and its link, which opens the offer with its seller selected, as the Deal
radar page does. It has no offer key, seller id or seller name column (K22).

**evidence** proposes a label, reason and note for every row of the file that has no label yet, by the rules below,
and writes them into the file for the owner to review before loading it. It compares each offer with the other
sellers' prices of the same phone on the day it was flagged (core.fct_offer_daily: the same variant, else the same
model, storage and condition in other colours, the offer's own seller left out), then opens the offer's page once,
as the nightly crawl does (robots.txt, the gap between requests, the honest user agent), to see that it is the device
it was parsed as and whether the offer is still on sale. A row that has a label keeps it. The note gives the
evidence in Turkish: the day's offers, their median, the 5% threshold, the offer's gap to the median, the offers of
the same seller at the same price in other colours, and the page when checked. A page that cannot be read leaves a
deal belirsiz, yetersiz.

**load** reads the file back as Excel saves it (`;` or `,`, UTF-8 or Windows-1254, ISO or day.month.year dates),
finds each row in the stored list by its rank, checks that the row names the same device, and stores label, reason
and note. Nothing is stored if any row is wrong; every problem is printed with its line. The database mirrors the
file: a row without a label is unlabelled, so loading the same file again changes nothing. It prints precision@20 and
the reasons of the false alarms.

**report** prints the same figures for every stored week.

Labels (as typed in the file, with or without Turkish letters, or the English code):

- **gerçek fırsat** (`deal`): the page is the device it was parsed as (model, storage, condition); on the day it was
  flagged the offer was at least 5% below the median of the other sellers of the same phone (the same variant, else
  the same model, storage and condition in other colours); no disclosed defect or missing part explains the price.
- **değil** (`not_deal`): not a deal; needs a reason.
- **belirsiz** (`unsure`): cannot be told; a reason is optional.

Reasons:

| In the file | Code | For | Meaning |
|---|---|---|---|
| ayrıştırma | parse_error | değil | The page is another model, storage or condition than the parsed one. |
| kusur | defect | değil | A disclosed defect or missing part explains the price. |
| pil | battery | değil | Low battery health explains the price. |
| piyasa | stale_expected | değil | Other sellers of the same phone ask as little: the expected price lags the market. |
| diğer | other | değil | Anything else (say what in the note). |
| kalkmış | gone | belirsiz | The listing is gone (sold or withdrawn). |
| yetersiz | unclear | belirsiz | Too little to compare with. |

Precision@20 is the share of real deals among the decided ones: real / (real + not), the unsure left out and reported
next to it (owner's decision, 14.12.2026). A real deal may sell within days, so the listings gone are counted too.
An offer gone when checked is still compared with its day's prices: one that was not 5% below the others was no deal
(değil, piyasa); one that was stays belirsiz, kalkmış, since a listing withdrawn within days may have sold or may have
been a pricing error (owner's decision, 14.12.2026).

Privacy (K12, K22): the file is offer-level and stays under the git-ignored `data/`; export and load refuse to run on
GitHub Actions, whose logs are public, and print counts only. A note may not hold a link, and must not name a seller.
"""

from __future__ import annotations

import argparse
import csv
import io
import os
import statistics
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from price_radar.config import REPO_ROOT
from price_radar.storage.model_tables import LABELS_DDL

if TYPE_CHECKING:
    from price_radar.ingest.sources.getmobil import VariantState

LIST_DAYS = 7
TOP = 20
DEFAULT_DIR = REPO_ROOT / "data" / "labels"
NOTE_MAX = 300
THRESHOLD = 0.95  # a real deal is at least 5% below the other sellers' median (owner's decision, 14.12.2026)

LABELS = {"deal": "gerçek fırsat", "not_deal": "değil", "unsure": "belirsiz"}
# code: (the label it explains, the word in the file, its meaning in a report)
REASONS = {
    "parse_error": ("not_deal", "ayrıştırma", "parsed as another device"),
    "defect": ("not_deal", "kusur", "disclosed defect or missing part"),
    "battery": ("not_deal", "pil", "low battery health"),
    "stale_expected": ("not_deal", "piyasa", "expected price above the market"),
    "other": ("not_deal", "diğer", "other"),
    "gone": ("unsure", "kalkmış", "listing gone"),
    "unclear": ("unsure", "yetersiz", "too little information"),
}
LABEL_EXTRA = {"fırsat": "deal", "gerçek": "deal", "fırsat değil": "not_deal"}
REASON_EXTRA = {
    "ayrıştırma hatası": "parse_error",
    "eksik": "defect",
    "eksik parça": "defect",
    "düşük pil": "battery",
    "beklenen fiyat": "stale_expected",
    "ilan kalkmış": "gone",
    "satılmış": "gone",
    "bilgi yetersiz": "unclear",
}
COLUMNS = (
    "list_end",
    "rank",
    "snapshot_date",
    "model",
    "storage_gb",
    "condition_raw",
    "price_tl",
    "expected_price_tl",
    "low_95_tl",
    "deal_score",
    "thin_segment",
    "days_flagged",
    "last_seen",
    "model_version",
    "offer_url",
    "label",
    "reason",
    "note",
)
READ_COLUMNS = ("list_end", "rank", "model", "storage_gb", "condition_raw", "label", "reason", "note")
DATE_FORMATS = ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%d.%m.%y", "%d/%m/%y")
LINK_MARKS = ("http", "www.", "merchantid", ".com")

TURKISH = str.maketrans("çğıöşüâîû", "cgiosuaiu")


def fold(text: str) -> str:
    """Lower case without Turkish letters, `_` and `-` read as spaces, one space between words."""
    text = text.replace("İ", "i").replace("I", "ı").lower().translate(TURKISH)
    return " ".join(text.replace("_", " ").replace("-", " ").split())


LABEL_WORDS = (
    {fold(word): code for code, word in LABELS.items()}
    | {fold(code): code for code in LABELS}
    | {fold(word): code for word, code in LABEL_EXTRA.items()}
)
REASON_WORDS = (
    {fold(word): code for code, (_, word, _) in REASONS.items()}
    | {fold(code): code for code in REASONS}
    | {fold(word): code for word, code in REASON_EXTRA.items()}
)


class LabelError(RuntimeError):
    """A failure whose message is safe to show."""


@dataclass(frozen=True)
class Listed:
    """One offer of a week's list, as stored in ml.deal_labels."""

    list_end: date
    list_start: date
    rank: int
    offer_key: str
    snapshot_date: date
    model_version: str
    model: str
    storage_gb: int
    condition_raw: str
    price_tl: float
    expected_price_tl: float
    low_95_tl: float | None
    deal_score: float
    thin_segment: bool
    days_flagged: int
    last_seen: date | None
    offer_url: str
    label: str | None = None
    reason: str | None = None
    note: str | None = None


@dataclass(frozen=True)
class Row:
    """One row of a labelled file."""

    line: int
    list_end: date
    rank: int
    model: str
    storage_gb: int
    condition_raw: str
    label: str | None
    reason: str | None
    note: str | None


# -- the list ------------------------------------------------------------------------------------------------------


def review_list(deals: Iterable[Mapping[str, Any]], top: int = TOP) -> list[dict[str, Any]]:
    """Each offer of `deals` (rows of ml.offer_scores with the offer's device and link) once, on the day of its highest
    deal score (the later day on a tie), with the days it was a deal; ranked by that score, then the later day, then
    the key, and cut to `top`."""
    by_offer: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in deals:
        by_offer[row["offer_key"]].append(row)
    picked = []
    for rows in by_offer.values():
        best = max(rows, key=lambda r: (r["deal_score"], r["snapshot_date"]))
        picked.append({**best, "days_flagged": len({r["snapshot_date"] for r in rows})})
    picked.sort(key=lambda r: (-r["deal_score"], -r["snapshot_date"].toordinal(), r["offer_key"]))
    return [{**row, "rank": rank} for rank, row in enumerate(picked[:top], start=1)]


SCORED_DAYS_SQL = """
select distinct snapshot_date from ml.offer_scores
where %(end)s::date is null or snapshot_date <= %(end)s::date
order by snapshot_date desc
limit %(days)s
"""
DEALS_SQL = """
select s.snapshot_date, s.offer_key, s.model_version, f.model, f.storage_gb, f.condition_raw,
       s.price_tl::float8, s.expected_price_tl::float8, s.low_95_tl::float8, s.deal_score::float8, s.thin_segment,
       f.offer_url
from ml.offer_scores s
join core.fct_offer_daily f on f.snapshot_date = s.snapshot_date and f.offer_key = s.offer_key
where s.is_deal and s.snapshot_date = any(%(days)s)
"""
LAST_SEEN_SQL = """
select offer_key, max(snapshot_date) from core.fct_offer_daily
where in_stock and offer_key = any(%(keys)s)
group by offer_key
"""
LISTED_COLUMNS = tuple(Listed.__dataclass_fields__)
INSERT_SQL = (
    f"insert into ml.deal_labels ({', '.join(LISTED_COLUMNS[:-3])})"
    f" values ({', '.join(f'%({c})s' for c in LISTED_COLUMNS[:-3])})"
)


def stored(conn: Any, list_end: date) -> list[Listed]:
    """The stored list of the week ending on `list_end`, by rank (empty if there is none)."""
    rows = conn.execute(
        f"select {', '.join(LISTED_COLUMNS)} from ml.deal_labels where list_end = %s order by rank", (list_end,)
    ).fetchall()
    return [_listed(row) for row in rows]


def _listed(row: Sequence[Any]) -> Listed:
    values = dict(zip(LISTED_COLUMNS, row, strict=True))
    for name in ("price_tl", "expected_price_tl", "low_95_tl", "deal_score"):
        values[name] = None if values[name] is None else float(values[name])
    return Listed(**values)


def make_list(conn: Any, end: date | None = None, days: int = LIST_DAYS, top: int = TOP) -> tuple[list[Listed], bool]:
    """The list of the `days` scored days up to `end` (default: the latest), stored on its first export. Returns the
    list and whether it was stored before."""
    conn.execute(LABELS_DDL)
    scored = [row[0] for row in conn.execute(SCORED_DAYS_SQL, {"end": end, "days": days}).fetchall()]
    if not scored:
        raise LabelError("no scored day in ml.offer_scores" + (f" up to {end:%d.%m.%Y}" if end else ""))
    list_end, list_start = scored[0], scored[-1]
    earlier = stored(conn, list_end)
    if earlier:
        return earlier, True
    cursor = conn.execute(DEALS_SQL, {"days": scored})
    names = [column.name for column in cursor.description]
    deals = [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
    if not deals:
        raise LabelError(f"no deals on the scored days {list_start:%d.%m}–{list_end:%d.%m.%Y}")
    ranked = review_list(deals, top)
    keys = [row["offer_key"] for row in ranked]
    last_seen = dict(conn.execute(LAST_SEEN_SQL, {"keys": keys}).fetchall())
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(
            INSERT_SQL,
            [
                {
                    **row,
                    "list_end": list_end,
                    "list_start": list_start,
                    "last_seen": last_seen.get(row["offer_key"]),
                }
                for row in ranked
            ],
        )
    return stored(conn, list_end), False


# -- the file ------------------------------------------------------------------------------------------------------


def to_csv(rows: Sequence[Listed]) -> str:
    """The list as Excel in Turkish reads it: `;` between fields, whole lira, a decimal comma, ISO dates."""
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";", lineterminator="\r\n")
    writer.writerow(COLUMNS)
    for row in rows:
        writer.writerow(
            [
                row.list_end.isoformat(),
                row.rank,
                row.snapshot_date.isoformat(),
                row.model,
                row.storage_gb,
                row.condition_raw,
                _lira(row.price_tl),
                _lira(row.expected_price_tl),
                _lira(row.low_95_tl),
                f"{row.deal_score:.4f}".replace(".", ","),
                "yes" if row.thin_segment else "no",
                row.days_flagged,
                row.last_seen.isoformat() if row.last_seen else "",
                row.model_version,
                row.offer_url,
                LABELS.get(row.label or "", ""),
                REASONS[row.reason][1] if row.reason else "",
                row.note or "",
            ]
        )
    return out.getvalue()


def _lira(value: float | None) -> str:
    return "" if value is None else str(round(value))


def write_csv(rows: Sequence[Listed], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        f.write(to_csv(rows))


def decode(data: bytes) -> str:
    """UTF-8 (with or without a byte-order mark), else Windows-1254, which Excel in Turkish saves a plain CSV in."""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1254")


def parse(text: str) -> tuple[list[Row], list[str]]:
    """The rows of a labelled file and the problems found in it (one line each, with the file's line number)."""
    lines = text.splitlines()
    first = next((line for line in lines if line.strip()), "")
    delimiter = max(";,\t", key=first.count)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    header = next(reader, [])
    index = {fold(name): i for i, name in enumerate(header)}
    missing = [name for name in READ_COLUMNS if fold(name) not in index]
    if missing:
        return [], [f"the file has no {', '.join(missing)} column (the header must stay as exported)"]
    rows: list[Row] = []
    problems: list[str] = []
    for cells in reader:
        if not any(cell.strip() for cell in cells):
            continue
        line = reader.line_num
        value = _values(cells, index)
        found: list[str] = []
        list_end = _date(value["list_end"])
        if list_end is None:
            found.append(f"list_end {value['list_end']!r} is not a date")
        rank = _integer(value["rank"])
        if rank is None:
            found.append(f"rank {value['rank']!r} is not a whole number")
        storage = _integer(value["storage_gb"])
        if storage is None:
            found.append(f"storage_gb {value['storage_gb']!r} is not a whole number")
        label, reason, note = _label(value["label"], value["reason"], value["note"], found)
        problems += [f"line {line}: {problem}" for problem in found]
        if not found:
            rows.append(Row(line, list_end, rank, value["model"], storage, value["condition_raw"], label, reason, note))
    if not rows and not problems:
        problems.append("the file has no rows")
    ends = sorted({row.list_end for row in rows})
    if len(ends) > 1:
        problems.append(f"the file mixes weeks: {', '.join(f'{d:%d.%m.%Y}' for d in ends)}")
    ranks = Counter(row.rank for row in rows)
    problems += [f"rank {rank} appears {n} times" for rank, n in sorted(ranks.items()) if n > 1]
    return rows, problems


def _values(cells: Sequence[str], index: Mapping[str, int]) -> dict[str, str]:
    positions = {name: index[fold(name)] for name in READ_COLUMNS}
    return {name: cells[i].strip() if i < len(cells) else "" for name, i in positions.items()}


def _label(label: str, reason: str, note: str, found: list[str]) -> tuple[str | None, str | None, str | None]:
    code = LABEL_WORDS.get(fold(label)) if label else None
    if label and code is None:
        found.append(f"label {label!r} is not one of {', '.join(LABELS.values())}")
    cause = REASON_WORDS.get(fold(reason)) if reason else None
    if reason and cause is None:
        found.append(f"reason {reason!r} is not one of {', '.join(word for _, word, _ in REASONS.values())}")
    if code == "deal" and reason:
        found.append("a real deal takes no reason (write it in the note)")
    elif code == "not_deal" and not reason:
        words = ", ".join(word for owner, word, _ in REASONS.values() if owner == "not_deal")
        found.append(f"değil needs a reason: {words}")
    elif code and cause and REASONS[cause][0] != code:
        found.append(f"reason {reason!r} goes with {LABELS[REASONS[cause][0]]}, not {LABELS[code]}")
    elif not label and reason:
        found.append("a reason without a label")
    folded = note.lower()
    if any(mark in folded for mark in LINK_MARKS):
        found.append("a note may not hold a link: a link can name the seller")
    if len(note) > NOTE_MAX:
        found.append(f"the note is longer than {NOTE_MAX} characters")
    return code, cause, note or None


def _date(text: str) -> date | None:
    for form in DATE_FORMATS:
        try:
            return datetime.strptime(text, form).date()
        except ValueError:
            continue
    return None


def _integer(text: str) -> int | None:
    cleaned = text.replace(" ", "")
    for tail in (",0", ".0"):
        cleaned = cleaned.removesuffix(tail)
    return int(cleaned) if cleaned.isdigit() else None


def read_csv(path: Path) -> tuple[list[Row], list[str]]:
    return parse(decode(path.read_bytes()))


def check(rows: Sequence[Row], listed: Sequence[Listed]) -> list[str]:
    """Problems between a file's rows and the stored list: each rank must be in it, name the same device, and appear."""
    if not rows:
        return []
    if not listed:
        return [f"no list ends on {rows[0].list_end:%d.%m.%Y}: export it first"]
    by_rank = {item.rank: item for item in listed}
    problems = []
    for row in rows:
        item = by_rank.get(row.rank)
        if item is None:
            problems.append(f"line {row.line}: the list has no rank {row.rank}")
        elif (fold(row.model), row.storage_gb, fold(row.condition_raw)) != (
            fold(item.model),
            item.storage_gb,
            fold(item.condition_raw),
        ):
            problems.append(
                f"line {row.line}: rank {row.rank} is {item.model} {item.storage_gb} GB {item.condition_raw} in the"
                f" list, not {row.model} {row.storage_gb} GB {row.condition_raw}"
            )
    absent = sorted(set(by_rank) - {row.rank for row in rows})
    if absent:
        problems.append(f"ranks {', '.join(map(str, absent))} of the list are missing from the file")
    return problems


UPDATE_SQL = """
update ml.deal_labels
set label = %(label)s, reason = %(reason)s, note = %(note)s,
    labeled_at = case when %(label)s::text is null then null else now() end
where list_end = %(list_end)s and rank = %(rank)s
  and (label, reason, note) is distinct from (%(label)s::text, %(reason)s::text, %(note)s::text)
"""


def apply(conn: Any, rows: Sequence[Row]) -> int:
    """Store the rows' labels in one transaction; returns the rows that changed."""
    changed = 0
    with conn.transaction(), conn.cursor() as cur:
        for row in rows:
            cur.execute(
                UPDATE_SQL,
                {
                    "label": row.label,
                    "reason": row.reason,
                    "note": row.note,
                    "list_end": row.list_end,
                    "rank": row.rank,
                },
            )
            changed += cur.rowcount
    return changed


# -- precision -----------------------------------------------------------------------------------------------------


@dataclass
class Summary:
    list_start: date
    list_end: date
    listed: int
    labeled: int
    deals: int
    not_deals: int
    unsure: int
    reasons: Counter[str] = field(default_factory=Counter)
    by_model: dict[str, Counter[str]] = field(default_factory=dict)
    versions: list[str] = field(default_factory=list)

    @property
    def decided(self) -> int:
        return self.deals + self.not_deals

    @property
    def precision(self) -> float | None:
        """Real deals among the decided ones, the unsure left out."""
        return self.deals / self.decided if self.decided else None


def summarize(rows: Sequence[Listed]) -> Summary:
    labels = Counter(row.label for row in rows if row.label)
    by_model: dict[str, Counter[str]] = defaultdict(Counter)
    for row in rows:
        by_model[row.model][row.label or "unlabelled"] += 1
    return Summary(
        list_start=rows[0].list_start,
        list_end=rows[0].list_end,
        listed=len(rows),
        labeled=sum(labels.values()),
        deals=labels["deal"],
        not_deals=labels["not_deal"],
        unsure=labels["unsure"],
        reasons=Counter(row.reason for row in rows if row.reason),
        by_model=dict(sorted(by_model.items(), key=lambda item: (-sum(item[1].values()), item[0]))),
        versions=sorted({row.model_version for row in rows}),
    )


def report(summary: Summary) -> str:
    """The week's figures, counts only (no offer, link or seller)."""
    s = summary
    lines = [
        f"Deal list {s.list_start:%d.%m}–{s.list_end:%d.%m.%Y}: {s.listed} offers, {s.labeled} labelled.",
    ]
    if s.precision is None:
        lines.append(f"precision@{s.listed}: not measured yet (no offer decided).")
    else:
        lines.append(
            f"precision@{s.listed}: {100 * s.precision:.0f}% ({s.deals} real deals of {s.decided} decided;"
            f" {s.unsure} unsure, left out)."
        )
    for label, title in (("not_deal", "Not a deal"), ("unsure", "Unsure")):
        count = {"not_deal": s.not_deals, "unsure": s.unsure}[label]
        if count:
            given = [(code, n) for code, n in s.reasons.most_common() if REASONS[code][0] == label]
            parts = [f"{REASONS[code][2]} {n}" for code, n in given]
            if sum(n for _, n in given) < count:
                parts.append(f"no reason {count - sum(n for _, n in given)}")
            lines.append(f"{title}: {count} ({', '.join(parts)}).")
    lines.append("By model:")
    for model, counts in s.by_model.items():
        parts = [
            f"{counts[k]} {name}"
            for k, name in (("deal", "real"), ("not_deal", "not"), ("unsure", "unsure"), ("unlabelled", "unlabelled"))
            if counts[k]
        ]
        lines.append(f"  {model}: {sum(counts.values())} listed, {', '.join(parts)}")
    lines.append(f"Model versions: {', '.join(s.versions)}.")
    return "\n".join(lines)


def weeks(conn: Any) -> list[date]:
    conn.execute(LABELS_DDL)
    return [row[0] for row in conn.execute("select distinct list_end from ml.deal_labels order by 1").fetchall()]


# -- evidence ------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Market:
    """The other sellers' in-stock prices of an offer's phone on the day it was flagged."""

    prices: tuple[float, ...] = ()
    other_colours: bool = False  # the variant had no other seller: the same model, storage and condition instead
    same_seller_same_price: int = 0  # the offer's seller at the same price in other colours that day

    @property
    def median(self) -> float | None:
        return statistics.median(self.prices) if self.prices else None


@dataclass(frozen=True)
class PageCheck:
    """The offer's page when checked: what it shows, or that it is gone or could not be read."""

    state: VariantState | None = None
    removed: bool = False  # the page answers 404 or 410
    problem: str | None = None  # why it could not be read (no link: the note may not hold one)


MARKET_SQL = """
select l.rank,
       array(select o.price_tl::float8 from core.fct_offer_daily o
             where o.snapshot_date = l.snapshot_date and o.variant_id = f.variant_id and o.in_stock
               and o.offer_key <> l.offer_key
             order by 1) as same_variant,
       array(select o.price_tl::float8 from core.fct_offer_daily o
             where o.snapshot_date = l.snapshot_date and o.device_id = f.device_id
               and o.condition_raw = l.condition_raw and o.in_stock
               and split_part(o.offer_key, ':', 3) <> split_part(l.offer_key, ':', 3)
             order by 1) as other_colours,
       (select count(*) from core.fct_offer_daily o
        where o.snapshot_date = l.snapshot_date and o.device_id = f.device_id
          and o.condition_raw = l.condition_raw and o.in_stock and o.offer_key <> l.offer_key
          and split_part(o.offer_key, ':', 3) = split_part(l.offer_key, ':', 3)
          and o.price_tl = l.price_tl) as same_seller_same_price
from ml.deal_labels l
left join core.fct_offer_daily f on f.snapshot_date = l.snapshot_date and f.offer_key = l.offer_key
where l.list_end = %s
order by l.rank
"""


def markets(conn: Any, list_end: date) -> dict[int, Market]:
    """The day's market of every offer of a stored list, by rank."""
    out = {}
    for rank, same_variant, other_colours, twins in conn.execute(MARKET_SQL, (list_end,)).fetchall():
        if same_variant:
            out[rank] = Market(tuple(same_variant), False, twins)
        else:
            out[rank] = Market(tuple(other_colours or ()), True, twins)
    return out


def vendor_of(offer_key: str) -> int:
    return int(offer_key.rsplit(":", 1)[1])


def read_page(fetch: Callable[[str], tuple[int, str]], url: str) -> PageCheck:
    """The variant page of an offer link (without its seller), read with `fetch`, which returns status and text."""
    from price_radar.ingest.sources import getmobil

    try:
        status, text = fetch(url.split("?", 1)[0])
    except Exception as error:  # the crawl's own errors and the network's; named, never with the URL
        return PageCheck(problem=type(error).__name__)
    if status in (404, 410):
        return PageCheck(removed=True)
    if status != 200:
        return PageCheck(problem=f"HTTP {status}")
    try:
        return PageCheck(state=getmobil.variant_state(text))
    except getmobil.ParseError:
        return PageCheck(problem="sayfa ürün sayfası olarak okunamadı")


def propose(item: Listed, market: Market, page: PageCheck, checked: date) -> tuple[str, str | None, str]:
    """A label, reason and note for one offer from its day's market and its page, by the rules of the module."""
    when = f"kontrolde ({checked:%d.%m})"
    state = page.state if _readable(page) else None
    if state is not None and (fold(state.model or ""), state.storage_gb, fold(state.condition or "")) != (
        fold(item.model),
        item.storage_gb,
        fold(item.condition_raw),
    ):
        shown = f"Sayfa {state.model} {state.storage_gb} GB {state.condition} gösteriyor."
        return "not_deal", "parse_error", _note(_market_text(item, market), shown)
    median = market.median
    if median is None:
        text = "İşaretlendiği gün karşılaştırılacak başka satıcı yoktu (ne aynı ürünün ne başka renklerinin)."
        return "unsure", "unclear", _note(text, _page_text(page, item, when))
    if item.price_tl > THRESHOLD * median:
        return "not_deal", "stale_expected", _note(_market_text(item, market), _page_text(page, item, when))
    if page.removed:
        return "unsure", "gone", _note(_market_text(item, market), _page_text(page, item, when))
    if state is None:
        return "unsure", "unclear", _note(_market_text(item, market), _page_text(page, item, when))
    if not state.in_stock or vendor_of(item.offer_key) not in state.prices:
        return "unsure", "gone", _note(_market_text(item, market), _page_text(page, item, when))
    return "deal", None, _note(_market_text(item, market), _page_text(page, item, when))


def _readable(page: PageCheck) -> bool:
    """The page names the device it sells."""
    state = page.state
    return state is not None and None not in (state.model, state.storage_gb, state.condition)


def _market_text(item: Listed, market: Market) -> str:
    median = market.median
    if median is None:
        return "İşaretlendiği gün karşılaştırılacak başka satıcı yoktu."
    basis = "aynı model/GB/kondisyonun başka renklerinin" if market.other_colours else "aynı ürünün"
    gap = 1 - item.price_tl / median
    side = f"%{100 * gap:.0f} altında" if gap >= 0 else f"%{-100 * gap:.0f} üstünde"
    text = (
        f"İşaretlendiği gün {basis} diğer satıcıları: {len(market.prices)} ilan, ortanca {median:.0f},"
        f" eşik {THRESHOLD * median:.0f}; fiyat ortancanın {side}."
    )
    if market.same_seller_same_price:
        text += f" Aynı satıcı {market.same_seller_same_price} renkte daha aynı fiyatta."
    return text


def _page_text(page: PageCheck, item: Listed, when: str) -> str:
    if page.removed:
        return f"Sayfa {when} artık yok."
    state = page.state
    if state is None or not _readable(page):
        return f"Sayfa {when} okunamadı ({page.problem or 'cihaz bilgisi yok'})."
    if not state.in_stock:
        return f"Sayfa cihazı doğru; {when} ürün stokta yok."
    now = state.prices.get(vendor_of(item.offer_key))
    if now is None:
        return f"Sayfa cihazı doğru; {when} bu satıcının teklifi yok."
    return f"Sayfa cihazı doğru; ilan {when} hâlâ satışta ({now:.0f})."


def _note(*parts: str) -> str:
    note = " ".join(part for part in parts if part)
    return note if len(note) <= NOTE_MAX else note[: NOTE_MAX - 1] + "…"


def proposals(
    listed: Sequence[Listed],
    rows: Sequence[Row],
    found: Mapping[int, Market],
    pages: Mapping[int, PageCheck],
    checked: date,
) -> tuple[list[Listed], list[int]]:
    """The list with the file's labels, and a proposal for every row the file leaves unlabelled; the ranks proposed."""
    by_rank = {row.rank: row for row in rows}
    out, proposed = [], []
    for item in listed:
        row = by_rank[item.rank]
        if row.label:
            out.append(replace(item, label=row.label, reason=row.reason, note=row.note))
            continue
        label, reason, note = propose(item, found.get(item.rank, Market()), pages.get(item.rank, PageCheck()), checked)
        out.append(replace(item, label=label, reason=reason, note=note))
        proposed.append(item.rank)
    return out, proposed


@contextmanager
def page_reader() -> Iterator[Callable[[str], tuple[int, str]]]:
    """Getmobil pages through the crawler's polite client and settings."""
    from price_radar.config import load_settings
    from price_radar.ingest.http_client import PoliteClient
    from price_radar.ingest.sources import getmobil

    with PoliteClient(getmobil.BASE_URL, load_settings().crawler.policy()) as client:

        def fetch(url: str) -> tuple[int, str]:
            response = client.get(url)
            return response.status_code, response.text

        yield fetch


def evidence_summary(rows: Sequence[Listed], proposed: Sequence[int], pages: Mapping[int, PageCheck]) -> str:
    """What was proposed, counts only."""
    chosen = [row for row in rows if row.rank in set(proposed)]
    if not chosen:
        return "every row has a label: nothing proposed."
    counts = Counter(row.label for row in chosen)
    reasons = Counter(row.reason for row in chosen if row.reason)
    parts = [f"{counts[code]} {word}" for code, word in LABELS.items() if counts[code]]
    given = ", ".join(f"{REASONS[code][1]} {n}" for code, n in reasons.most_common())
    read = sum(1 for rank in proposed if pages.get(rank, PageCheck()).state is not None)
    gone = sum(1 for rank in proposed if pages.get(rank, PageCheck()).removed)
    lines = [
        f"proposed for {len(chosen)} rows: {', '.join(parts)}" + (f" ({given})" if given else "") + ".",
        f"pages read {read} of {len(chosen)}" + (f", {gone} gone" if gone else "") + ".",
    ]
    if len(chosen) < len(rows):
        lines.append(f"{len(rows) - len(chosen)} rows kept as labelled.")
    return "\n".join(lines)


# -- command line --------------------------------------------------------------------------------------------------


def main(argv: Iterable[str] | None = None) -> int:
    from price_radar.config import database_url

    parser = argparse.ArgumentParser(prog="python -m price_radar.model.labels")
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export", help="store and write the week's list of the top deals")
    export.add_argument("--days", type=int, default=LIST_DAYS, help="scored days to take the deals from")
    export.add_argument("--top", type=int, default=TOP, help="offers in the list")
    export.add_argument("--end", type=date.fromisoformat, help="the week's last day (default: the latest scored)")
    export.add_argument("--out", type=Path, help="the CSV (default: data/labels/deals_<last day>.csv)")
    evidence = commands.add_parser("evidence", help="propose labels for the unlabelled rows of a list file")
    evidence.add_argument("file", type=Path)
    load = commands.add_parser("load", help="store the labels of a filled-in list and print precision@20")
    load.add_argument("file", type=Path)
    commands.add_parser("report", help="print precision@20 of every stored week")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command != "report" and os.environ.get("GITHUB_ACTIONS") == "true":
        print("the list is offer-level: export, evidence and load run on a local machine only (logs are public)")
        return 2
    rows: list[Row] = []
    if args.command in ("evidence", "load"):
        if not args.file.exists():
            print(f"no file {args.file}")
            return 2
        rows, problems = read_csv(args.file)
        if problems:
            print("nothing stored:\n" + "\n".join(f"- {p}" for p in problems))
            return 1
    url = database_url()
    if not url:
        print("labels need NEON_DATABASE_URL (environment or .env)")
        return 2
    try:
        import psycopg

        with psycopg.connect(url, connect_timeout=30, autocommit=True) as conn:
            if args.command == "export":
                listed, before = make_list(conn, args.end, args.days, args.top)
                out = args.out or DEFAULT_DIR / f"deals_{listed[0].list_end:%Y-%m-%d}.csv"
                write_csv(listed, out)
                done = sum(1 for item in listed if item.label)
                print(
                    f"{'stored before' if before else 'stored'}: the list of {listed[0].list_start:%d.%m}–"
                    f"{listed[0].list_end:%d.%m.%Y}, {len(listed)} offers ({done} labelled), written to {out}"
                )
            elif args.command == "evidence":
                conn.execute(LABELS_DDL)
                listed = stored(conn, rows[0].list_end)
                problems = check(rows, listed)
                if problems:
                    print("nothing proposed:\n" + "\n".join(f"- {p}" for p in problems))
                    return 1
                found = markets(conn, rows[0].list_end)
                open_rows = {row.rank for row in rows if not row.label}
                pages: dict[int, PageCheck] = {}
                if open_rows:
                    with page_reader() as fetch:
                        for item in listed:
                            if item.rank in open_rows:
                                pages[item.rank] = read_page(fetch, item.offer_url)
                proposed_list, proposed = proposals(listed, rows, found, pages, date.today())
                write_csv(proposed_list, args.file)
                print(evidence_summary(proposed_list, proposed, pages))
                print(f"written to {args.file}: review the proposals in it, then load it.")
            elif args.command == "load":
                conn.execute(LABELS_DDL)
                listed = stored(conn, rows[0].list_end)
                problems = check(rows, listed)
                if problems:
                    print("nothing stored:\n" + "\n".join(f"- {p}" for p in problems))
                    return 1
                changed = apply(conn, rows)
                print(f"{changed} rows changed.")
                print(report(summarize(stored(conn, rows[0].list_end))))
            else:
                ends = weeks(conn)
                if not ends:
                    print("no list stored yet")
                for end in ends:
                    print(report(summarize(stored(conn, end))), end="\n\n")
    except LabelError as error:
        print(error)
        return 1
    except Exception as error:  # reported without the connection string
        from price_radar.archive.parquet_export import describe, secret_parts

        print(f"labels {args.command} failed: {describe(error, secret_parts(None, url))}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
