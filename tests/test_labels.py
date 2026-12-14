"""Labelled deals and precision@20 (plan 11.8): the week's list, the file for Excel and the labels read back."""

from __future__ import annotations

import csv
import io
import os
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest
from helpers import fresh_database, page

from price_radar.ingest.sources.getmobil import VariantState
from price_radar.model import labels
from price_radar.storage.model_tables import SCORES_DDL

TEST_URL = os.environ.get("RADAR_TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not TEST_URL, reason="RADAR_TEST_DATABASE_URL is not set")
END = date(2026, 12, 13)


def deal(day: date, n: int, score: float, model: str = "iPhone Air") -> dict:
    return {
        "snapshot_date": day,
        "offer_key": f"getmobil:{900100 + n}:{7000 + n}",
        "deal_score": score,
        "model": model,
        "storage_gb": 256,
        "condition_raw": "Mükemmel",
        "model_version": "20261207-081658",
        "price_tl": 40000.4,
        "expected_price_tl": 50000.0,
        "low_95_tl": 44000.0,
        "thin_segment": n == 2,
        "offer_url": f"https://getmobil.com/satin-al/apple-iphone-air-256-gb-{900100 + n}/?merchantId={7000 + n}",
    }


def listed(rows: list[dict], end: date = END) -> list[labels.Listed]:
    return [
        labels.Listed(list_end=end, list_start=end - timedelta(days=6), last_seen=row["snapshot_date"], **row)
        for row in labels.review_list(rows)
    ]


def week() -> list[labels.Listed]:
    return listed(
        [deal(END, 1, 0.20), deal(END, 2, 0.15, "iPhone 13"), deal(END - timedelta(days=1), 3, 0.10, "iPhone 15")]
    )


def filled(text: str, marks: dict[int, tuple[str, str, str]], *, excel_dates: bool = True) -> str:
    """The exported text as the owner saves it from Excel: labels typed in, dates turned into day.month.year."""
    rows = list(csv.reader(io.StringIO(text), delimiter=";"))
    header = rows[0]
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";", lineterminator="\r\n")
    writer.writerow(header)
    for row in rows[1:]:
        cells = dict(zip(header, row, strict=True))
        if excel_dates:
            for name in ("list_end", "snapshot_date", "last_seen"):
                if cells[name]:
                    cells[name] = date.fromisoformat(cells[name]).strftime("%d.%m.%Y")
        cells["label"], cells["reason"], cells["note"] = marks.get(int(cells["rank"]), ("", "", ""))
        writer.writerow([cells[name] for name in header])
    return out.getvalue()


# -- the list ------------------------------------------------------------------------------------------------------


def test_each_offer_is_listed_once_on_its_best_day_and_ranked_by_its_score():
    deals = [
        deal(END - timedelta(days=2), 1, 0.12),
        deal(END - timedelta(days=1), 1, 0.15),
        deal(END, 1, 0.15),  # a tie: the later day is kept
        deal(END, 2, 0.20),
        deal(END - timedelta(days=1), 3, 0.09),
    ]

    ranked = labels.review_list(deals, top=2)

    assert [(r["rank"], r["offer_key"], r["snapshot_date"], r["days_flagged"]) for r in ranked] == [
        (1, "getmobil:900102:7002", END, 1),
        (2, "getmobil:900101:7001", END, 3),
    ]


def test_the_file_opens_in_excel_in_turkish_and_holds_no_offer_key(tmp_path):
    path = tmp_path / "deals.csv"
    labels.write_csv(week(), path)

    data = path.read_bytes()
    assert data.startswith(b"\xef\xbb\xbf")  # UTF-8 with a byte-order mark
    lines = data.decode("utf-8-sig").splitlines()
    assert lines[0] == ";".join(labels.COLUMNS)
    first = dict(zip(labels.COLUMNS, lines[1].split(";"), strict=True))
    assert first["rank"] == "1" and first["list_end"] == "2026-12-13"
    assert (first["price_tl"], first["expected_price_tl"], first["deal_score"]) == ("40000", "50000", "0,2000")
    assert first["condition_raw"] == "Mükemmel" and first["label"] == ""
    assert first["offer_url"].endswith("?merchantId=7001")  # the link opens the offer, as the Deal radar page does
    assert "getmobil:" not in data.decode("utf-8-sig")
    assert not {"offer_key", "seller_id", "seller_key"} & set(labels.COLUMNS)


def test_a_file_saved_by_excel_is_read_back():
    text = filled(
        labels.to_csv(week()),
        {1: ("GERÇEK FIRSAT", "", "Sayfadaki en ucuz"), 2: ("degil", "Piyasa", ""), 3: ("Belirsiz", "kalkmış", "")},
    )

    rows, problems = labels.parse(labels.decode(text.encode("cp1254")))  # a plain CSV of Excel in Turkish

    assert problems == []
    assert [(r.rank, r.list_end, r.label, r.reason, r.note) for r in rows] == [
        (1, END, "deal", None, "Sayfadaki en ucuz"),
        (2, END, "not_deal", "stale_expected", None),
        (3, END, "unsure", "gone", None),
    ]
    assert rows[0].condition_raw == "Mükemmel" and rows[0].line == 2


def test_a_comma_separated_file_with_iso_dates_is_read_too():
    semicolons = filled(labels.to_csv(week()), {1: ("deal", "", "")}, excel_dates=False)
    out = io.StringIO()
    csv.writer(out, lineterminator="\r\n").writerows(csv.reader(io.StringIO(semicolons), delimiter=";"))
    text = out.getvalue()
    assert text.splitlines()[1].count('"0,2000"') == 1  # a decimal comma is quoted

    rows, problems = labels.parse(text)

    assert problems == [] and rows[0].label == "deal" and rows[1].label is None


@pytest.mark.parametrize(
    ("typed", "code"),
    [
        ("gerçek fırsat", "deal"),
        ("Gercek Firsat", "deal"),
        ("deal", "deal"),
        ("DEĞİL", "not_deal"),
        ("fırsat değil", "not_deal"),
        ("not_deal", "not_deal"),
        ("belirsiz", "unsure"),
        ("unsure", "unsure"),
    ],
)
def test_the_labels_as_typed(typed, code):
    reason = {"deal": "", "not_deal": "diğer", "unsure": ""}[code]
    rows, problems = labels.parse(filled(labels.to_csv(week()), {1: (typed, reason, "")}))

    assert problems == [] and rows[0].label == code


@pytest.mark.parametrize(
    ("typed", "code"),
    [
        ("ayrıştırma", "parse_error"),
        ("Ayristirma hatasi", "parse_error"),
        ("kusur", "defect"),
        ("eksik parça", "defect"),
        ("pil", "battery"),
        ("piyasa", "stale_expected"),
        ("stale_expected", "stale_expected"),
        ("diğer", "other"),
    ],
)
def test_the_reasons_of_a_false_alarm_as_typed(typed, code):
    rows, problems = labels.parse(filled(labels.to_csv(week()), {1: ("değil", typed, "")}))

    assert problems == [] and rows[0].reason == code


def test_every_problem_is_reported_with_its_line_and_nothing_is_kept():
    text = filled(
        labels.to_csv(week()),
        {
            1: ("belki", "", ""),
            2: ("değil", "", "satıcı https://getmobil.com/magaza"),
            3: ("gerçek fırsat", "piyasa", ""),
        },
    )

    rows, problems = labels.parse(text)

    assert rows == []  # rows with a problem are left out
    assert "line 2: label 'belki' is not one of gerçek fırsat, değil, belirsiz" in problems
    assert "line 3: değil needs a reason: ayrıştırma, kusur, pil, piyasa, diğer" in problems
    assert "line 3: a note may not hold a link: a link can name the seller" in problems
    assert "line 4: a real deal takes no reason (write it in the note)" in problems


def test_a_reason_must_fit_its_label_and_a_week_and_rank_appear_once():
    text = filled(labels.to_csv(week()), {1: ("belirsiz", "pil", ""), 2: ("", "kusur", "")})
    lines = text.splitlines()
    text = "\r\n".join([*lines, lines[3], lines[3].replace("13.12.2026", "06.12.2026", 1)]) + "\r\n"

    _, problems = labels.parse(text)

    assert "line 2: reason 'pil' goes with değil, not belirsiz" in problems
    assert "line 3: a reason without a label" in problems
    assert "the file mixes weeks: 06.12.2026, 13.12.2026" in problems
    assert "rank 3 appears 3 times" in problems


def test_a_file_without_the_exported_header_is_refused():
    _, problems = labels.parse("rank;label\r\n1;değil\r\n")

    assert problems == [
        "the file has no list_end, model, storage_gb, condition_raw, reason, note column (the header must stay as"
        " exported)"
    ]


def test_the_file_must_name_the_devices_of_the_stored_list():
    stored = week()
    text = filled(labels.to_csv(stored), {}).replace("iPhone 13;", "iPhone 14;")
    rows, problems = labels.parse(text)
    assert problems == []

    assert labels.check(rows, stored) == [
        "line 3: rank 2 is iPhone 13 256 GB Mükemmel in the list, not iPhone 14 256 GB Mükemmel"
    ]
    assert labels.check(rows[:2], stored) == [
        "line 3: rank 2 is iPhone 13 256 GB Mükemmel in the list, not iPhone 14 256 GB Mükemmel",
        "ranks 3 of the list are missing from the file",
    ]
    assert labels.check(rows, []) == ["no list ends on 13.12.2026: export it first"]


# -- precision -----------------------------------------------------------------------------------------------------


def test_precision_leaves_the_unsure_out_and_names_the_reasons():
    rows = listed([deal(END, n, 0.30 - n / 100, "iPhone Air" if n < 4 else "iPhone 13") for n in range(1, 7)])
    marks = [
        ("deal", None),
        ("deal", None),
        ("not_deal", "stale_expected"),
        ("deal", None),
        ("unsure", "gone"),
        ("unsure", None),
    ]
    rows = [replace(row, label=label, reason=reason) for row, (label, reason) in zip(rows, marks, strict=True)]

    summary = labels.summarize(rows)
    text = labels.report(summary)

    assert (summary.listed, summary.labeled, summary.decided, summary.unsure) == (6, 6, 4, 2)
    assert summary.precision == pytest.approx(0.75)
    assert "precision@6: 75% (3 real deals of 4 decided; 2 unsure, left out)." in text
    assert "Not a deal: 1 (expected price above the market 1)." in text
    assert "Unsure: 2 (listing gone 1, no reason 1)." in text
    assert "  iPhone Air: 3 listed, 2 real, 1 not" in text
    assert "  iPhone 13: 3 listed, 1 real, 2 unsure" in text
    assert "getmobil" not in text and "http" not in text


def test_an_unlabelled_list_has_no_precision_yet():
    summary = labels.summarize(week())

    assert summary.precision is None and summary.labeled == 0
    assert "precision@3: not measured yet (no offer decided)." in labels.report(summary)


# -- evidence ------------------------------------------------------------------------------------------------------

CHECKED = date(2026, 12, 21)


def offer(price: float = 40000.0) -> labels.Listed:
    """An iPhone Air 256 GB Mükemmel of seller 7001, flagged on END."""
    return replace(week()[0], price_tl=price)


def on_sale(price: int = 39999, *, model: str = "iPhone Air", gb: int = 256, condition: str = "Mükemmel"):
    return labels.PageCheck(VariantState(model, gb, condition, True, {7001: Decimal(price)}))


def test_a_deal_well_below_the_other_sellers_and_still_on_sale_is_real():
    market = labels.Market((50000.0, 52000.0, 60000.0), same_seller_same_price=2)
    label, reason, note = labels.propose(offer(), market, on_sale(), CHECKED)

    assert (label, reason) == ("deal", None)
    assert note == (
        "İşaretlendiği gün aynı ürünün diğer satıcıları: 3 ilan, ortanca 52000, eşik 49400; fiyat ortancanın %23"
        " altında. Aynı satıcı 2 renkte daha aynı fiyatta. Sayfa cihazı doğru; ilan kontrolde (21.12) hâlâ satışta"
        " (39999)."
    )


def test_the_threshold_is_five_percent_below_the_median():
    market = labels.Market((42000.0,))
    assert labels.propose(offer(39900), market, on_sale(), CHECKED)[0] == "deal"  # exactly 5% below
    label, reason, note = labels.propose(offer(39901), market, on_sale(), CHECKED)
    assert (label, reason) == ("not_deal", "stale_expected")
    assert "fiyat ortancanın %5 altında" in note


def test_an_offer_above_the_median_is_no_deal_even_when_it_is_gone():
    market = labels.Market((38000.0, 39000.0), other_colours=True)
    label, reason, note = labels.propose(offer(), market, labels.PageCheck(removed=True), CHECKED)

    assert (label, reason) == ("not_deal", "stale_expected")
    assert note.startswith("İşaretlendiği gün aynı model/GB/kondisyonun başka renklerinin diğer satıcıları: 2 ilan")
    assert "fiyat ortancanın %4 üstünde" in note and note.endswith("Sayfa kontrolde (21.12) artık yok.")


@pytest.mark.parametrize(
    ("page", "ending"),
    [
        (labels.PageCheck(removed=True), "Sayfa kontrolde (21.12) artık yok."),
        (
            labels.PageCheck(VariantState("iPhone Air", 256, "Mükemmel", False, {})),
            "Sayfa cihazı doğru; kontrolde (21.12) ürün stokta yok.",
        ),
        (
            labels.PageCheck(VariantState("iPhone Air", 256, "Mükemmel", True, {7002: Decimal(45000)})),
            "Sayfa cihazı doğru; kontrolde (21.12) bu satıcının teklifi yok.",
        ),
    ],
)
def test_a_real_looking_deal_whose_listing_is_gone_stays_unsure(page, ending):
    label, reason, note = labels.propose(offer(), labels.Market((50000.0,)), page, CHECKED)
    assert (label, reason) == ("unsure", "gone") and note.endswith(ending)


def test_a_page_showing_another_device_is_a_parse_error():
    page = on_sale(gb=128)
    label, reason, note = labels.propose(offer(), labels.Market((50000.0,)), page, CHECKED)
    assert (label, reason) == ("not_deal", "parse_error")
    assert note.endswith("Sayfa iPhone Air 128 GB Mükemmel gösteriyor.")
    # Turkish letters and case do not make a device differ.
    assert labels.propose(offer(), labels.Market((50000.0,)), on_sale(condition="MÜKEMMEL"), CHECKED)[0] == "deal"


def test_without_other_sellers_or_a_readable_page_a_deal_is_unsure():
    label, reason, note = labels.propose(offer(), labels.Market(), on_sale(), CHECKED)
    assert (label, reason) == ("unsure", "unclear") and note.startswith("İşaretlendiği gün karşılaştırılacak başka")

    page = labels.PageCheck(problem="FetchFailed")
    label, reason, note = labels.propose(offer(), labels.Market((50000.0,)), page, CHECKED)
    assert (label, reason) == ("unsure", "unclear")
    assert note.endswith("Sayfa kontrolde (21.12) okunamadı (FetchFailed).")


def test_a_page_is_read_without_its_seller_and_its_failures_are_named_without_the_link():
    asked = []

    def fetch(url):
        asked.append(url)
        if "900101" in url:
            return 200, page("getmobil/variant_alternatives.html")
        if "900102" in url:
            return 404, ""
        if "900103" in url:
            return 200, "<html>no data</html>"
        raise RuntimeError(f"connection refused for {url}")

    base = "https://getmobil.com/satin-al/apple-iphone-13-128-gb-mavi-{}/?merchantId=7001"
    checks = [labels.read_page(fetch, base.format(n)) for n in (900101, 900102, 900103, 900104)]

    assert all("merchantId" not in url for url in asked)
    assert checks[0].state is not None and checks[0].state.prices[7001] == Decimal("24990")
    assert checks[1] == labels.PageCheck(removed=True)
    assert checks[2].problem == "sayfa ürün sayfası olarak okunamadı"
    assert checks[3].problem == "RuntimeError"


def test_a_note_stays_short_and_holds_no_link():
    note = labels.propose(offer(), labels.Market((50000.0,)), on_sale(model="iPhone " * 60), CHECKED)[2]
    assert len(note) == labels.NOTE_MAX and note.endswith("…")
    stored_row = replace(week()[0], label="not_deal", reason="parse_error", note=note)
    assert labels.parse(labels.to_csv([stored_row]))[1] == []


def test_proposals_fill_only_the_unlabelled_rows():
    listed_week = week()
    rows, problems = labels.parse(filled(labels.to_csv(listed_week), {2: ("değil", "kusur", "ekran çizik")}))
    assert problems == []
    found = {1: labels.Market((50000.0,)), 3: labels.Market()}
    pages = {1: on_sale(), 3: on_sale(model="iPhone 15", gb=128)}
    out, proposed = labels.proposals(listed_week, rows, found, pages, CHECKED)

    assert proposed == [1, 3]
    assert [(row.label, row.reason) for row in out] == [
        ("deal", None),
        ("not_deal", "defect"),
        ("not_deal", "parse_error"),
    ]
    assert out[1].note == "ekran çizik"
    summary = labels.evidence_summary(out, proposed, pages)
    assert summary.splitlines() == [
        "proposed for 2 rows: 1 gerçek fırsat, 1 değil (ayrıştırma 1).",
        "pages read 2 of 2.",
        "1 rows kept as labelled.",
    ]


# -- command line --------------------------------------------------------------------------------------------------


def test_the_offer_level_list_is_never_made_on_github_actions(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr("price_radar.config.database_url", lambda: pytest.fail("no connection on Actions"))

    assert labels.main(["export"]) == 2
    assert labels.main(["evidence", "data/labels/deals.csv"]) == 2
    assert labels.main(["load", "data/labels/deals.csv"]) == 2
    assert "local machine only" in capsys.readouterr().out


def test_a_wrong_file_is_refused_before_any_connection(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr("price_radar.config.database_url", lambda: pytest.fail("no connection for a wrong file"))
    path = tmp_path / "deals.csv"
    path.write_text(filled(labels.to_csv(week()), {1: ("değil", "", "")}), encoding="utf-8-sig")

    assert labels.main(["load", str(path)]) == 1
    assert "nothing stored:\n- line 2: değil needs a reason" in capsys.readouterr().out


# -- in the database -----------------------------------------------------------------------------------------------

FACT_DDL = """
create schema if not exists core;
create table core.fct_offer_daily (
    snapshot_date date, offer_key text, model text, storage_gb integer, condition_raw text, offer_url text,
    in_stock boolean, variant_id integer, device_id text, price_tl numeric
);
"""


def scored_market(conn) -> None:
    """Eight scored days up to END with no scoring on END-3 (a data gap), so the last seven scored days start on END-7.

    25 offers are deals on END-1 and END (higher on END-1); an offer that was a deal only on END-8 and an offer with a
    large discount that is not a deal stay out; one deal on END-7 is in the window."""
    days = [END - timedelta(days=n) for n in range(9) if n != 3]
    scores, facts = [], []

    def add(day: date, row: dict, is_deal: bool = True) -> None:
        scores.append((day, row["offer_key"], row["deal_score"], is_deal, row["thin_segment"]))
        facts.append((day, row["offer_key"], row["model"], row["offer_url"]))

    for n in range(25):
        for day, extra in ((END - timedelta(days=1), 0.01), (END, 0.0)):
            add(day, deal(day, n, 0.10 + n / 100 + extra))
    add(END - timedelta(days=8), deal(END, 90, 0.60))
    add(END, deal(END, 91, 0.70), is_deal=False)
    add(END - timedelta(days=7), deal(END, 92, 0.55, "iPhone 12"))
    facts.append((END - timedelta(days=2), deal(END, 24, 0)["offer_key"], "iPhone Air", ""))  # on sale before
    for day in days:  # every scored day has offers
        add(day, deal(day, 99, 0.01), is_deal=False)
    with conn.cursor() as cur:
        cur.executemany(
            "insert into ml.offer_scores (snapshot_date, offer_key, platform, model_version, price_tl,"
            " expected_price_tl, low_95_tl, deal_score, is_deal, thin_segment, outlier)"
            " values (%s, %s, 'getmobil', '20261207-081658', 40000, 50000, 44000, %s, %s, %s, false)",
            scores,
        )
        cur.executemany(
            "insert into core.fct_offer_daily values (%s, %s, %s, 256, 'Mükemmel', %s, true)",
            facts,
        )


def database_of(conn) -> str:
    assert TEST_URL
    return urlunsplit(urlsplit(TEST_URL)._replace(path=f"/{conn.info.dbname}"))


@needs_db
def test_a_week_is_listed_once_labelled_and_loaded_again(monkeypatch, tmp_path, capsys):
    import psycopg

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    with fresh_database(TEST_URL, "radar_labels_test") as conn:
        conn.execute(SCORES_DDL)
        conn.execute(FACT_DDL)
        scored_market(conn)
        monkeypatch.setenv("NEON_DATABASE_URL", database_of(conn))
        path = tmp_path / "deals.csv"

        assert labels.main(["export", "--out", str(path)]) == 0
        out = capsys.readouterr().out
        assert "stored: the list of 06.12–13.12.2026, 20 offers (0 labelled)" in out
        stored = labels.stored(conn, END)
        assert [item.rank for item in stored] == list(range(1, 21))
        assert stored[0].offer_key == deal(END, 92, 0)["offer_key"]  # the deal on the first day of the window
        assert stored[0].snapshot_date == END - timedelta(days=7) and stored[0].list_start == END - timedelta(days=7)
        top = stored[1]  # the largest of the 25: best on END-1, a deal on two days, last seen on END
        assert (top.offer_key, top.snapshot_date, top.days_flagged) == (
            deal(END, 24, 0)["offer_key"],
            END - timedelta(1),
            2,
        )
        assert top.deal_score == pytest.approx(0.35) and top.last_seen == END
        keys = {item.offer_key for item in stored}
        assert deal(END, 90, 0)["offer_key"] not in keys and deal(END, 91, 0)["offer_key"] not in keys
        text = path.read_bytes().decode("utf-8-sig")
        assert "getmobil:" not in text and text.count("\r\n") == 21

        # The week's list is fixed: a later scoring does not change it.
        conn.execute(
            "update ml.offer_scores set deal_score = 0.9 where offer_key = %s", (deal(END, 0, 0)["offer_key"],)
        )
        again, before = labels.make_list(conn, END)
        assert before and again == stored

        marks = {rank: ("gerçek fırsat", "", "") for rank in range(1, 15)}
        marks |= {15: ("değil", "piyasa", ""), 16: ("değil", "kusur", "ekran çizik"), 17: ("belirsiz", "kalkmış", "")}
        path.write_bytes(filled(text, marks).encode("cp1254"))
        assert labels.main(["load", str(path)]) == 0
        out = capsys.readouterr().out
        assert "17 rows changed." in out
        assert "precision@20: 88% (14 real deals of 16 decided; 1 unsure, left out)." in out
        assert "Not a deal: 2 (expected price above the market 1, disclosed defect or missing part 1)." in out
        assert "getmobil:" not in out and "http" not in out

        assert labels.main(["load", str(path)]) == 0  # loading the same file again changes nothing
        assert "0 rows changed." in capsys.readouterr().out
        marks[17] = ("", "", "")
        path.write_bytes(filled(text, marks).encode("cp1254"))
        assert labels.main(["load", str(path)]) == 0
        assert "1 rows changed." in capsys.readouterr().out
        assert conn.execute("select label, labeled_at from ml.deal_labels where rank = 17").fetchone() == (None, None)

        assert labels.main(["export", "--out", str(path)]) == 0  # the stored list, with its labels
        assert "stored before: the list of 06.12–13.12.2026, 20 offers (16 labelled)" in capsys.readouterr().out
        rows, problems = labels.read_csv(path)
        assert problems == [] and [r.reason for r in rows][14:16] == ["stale_expected", "defect"]

        assert labels.main(["report"]) == 0
        assert "precision@20: 88%" in capsys.readouterr().out

        for code, (label, _, _) in labels.REASONS.items():  # the table takes every code the file can give
            conn.execute("update ml.deal_labels set label = %s, reason = %s where rank = 20", (label, code))
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("update ml.deal_labels set label = 'maybe' where rank = 20")
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("update ml.deal_labels set label = null, reason = 'gone' where rank = 20")


@needs_db
def test_a_list_needs_a_scored_day_with_deals():
    with fresh_database(TEST_URL, "radar_labels_test") as conn:
        conn.execute(SCORES_DDL)
        conn.execute(FACT_DDL)
        with pytest.raises(labels.LabelError, match="no scored day in ml.offer_scores"):
            labels.make_list(conn)
        conn.execute(
            "insert into ml.offer_scores (snapshot_date, offer_key, platform, model_version, price_tl,"
            " expected_price_tl, deal_score, is_deal, thin_segment, outlier)"
            " values (%s, 'getmobil:1:1', 'getmobil', 'v1', 1, 1, 0, false, false, false)",
            (END,),
        )
        with pytest.raises(labels.LabelError, match="no deals on the scored days 13.12–13.12.2026"):
            labels.make_list(conn)


@needs_db
def test_evidence_compares_each_offer_with_its_day_and_fills_the_file(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    deals = [  # offer key, model, storage, condition, device, price, deal score
        ("getmobil:900101:7001", "iPhone 13", 128, "Mükemmel", "13-128", 24990, 0.40),
        ("getmobil:200:7001", "iPhone 12", 256, "İyi", "12-256", 30000, 0.30),
        ("getmobil:300:7004", "iPhone 14", 128, "İyi", "14-128", 30000, 0.20),
        ("getmobil:900102:7001", "iPhone 13", 128, "İyi", "13-128", 30000, 0.10),
    ]
    others = [  # offer key, condition, device, price, in stock
        ("getmobil:900101:7002", "Mükemmel", "13-128", 30000, True),
        ("getmobil:900101:7003", "Mükemmel", "13-128", 34000, True),
        ("getmobil:900101:7005", "Mükemmel", "13-128", 20000, False),  # out of stock: left out
        ("getmobil:900105:7001", "Mükemmel", "13-128", 24990, True),  # the same seller in another colour
        ("getmobil:201:7005", "İyi", "12-256", 31000, True),  # another colour, the only other seller
        ("getmobil:201:7001", "İyi", "12-256", 50000, True),  # the same seller in another colour: left out
        ("getmobil:900102:7002", "İyi", "13-128", 40000, True),
    ]
    answers = {
        "900101": (200, page("getmobil/variant_alternatives.html")),
        "200": (404, ""),
        "900102": (200, page("getmobil/variant_out_of_stock.html")),
    }
    asked: list[str] = []

    @contextmanager
    def reader():
        def fetch(url: str) -> tuple[int, str]:
            asked.append(url)
            variant = url.rstrip("/").rsplit("-", 1)[1]
            if variant in answers:
                return answers[variant]
            raise ConnectionError(f"no route to {url}")

        yield fetch

    def link(key: str) -> str:
        _, variant, vendor = key.split(":")
        return f"https://getmobil.com/satin-al/apple-iphone-{variant}/?merchantId={vendor}"

    with fresh_database(TEST_URL, "radar_labels_test") as conn:
        conn.execute(SCORES_DDL)
        conn.execute(FACT_DDL)
        with conn.cursor() as cur:
            for key, model, gb, condition, device, price, score in deals:
                cur.execute(
                    "insert into ml.offer_scores (snapshot_date, offer_key, platform, model_version, price_tl,"
                    " expected_price_tl, low_95_tl, deal_score, is_deal, thin_segment, outlier)"
                    " values (%s, %s, 'getmobil', 'v1', %s, 40000, 35000, %s, true, false, false)",
                    (END, key, price, score),
                )
                cur.execute(
                    "insert into core.fct_offer_daily values (%s, %s, %s, %s, %s, %s, true, %s, %s, %s)",
                    (END, key, model, gb, condition, link(key), int(key.split(":")[1]), device, price),
                )
            for key, condition, device, price, in_stock in others:
                cur.execute(
                    "insert into core.fct_offer_daily values (%s, %s, 'iPhone', 0, %s, %s, %s, %s, %s, %s)",
                    (END, key, condition, link(key), in_stock, int(key.split(":")[1]), device, price),
                )
        monkeypatch.setenv("NEON_DATABASE_URL", database_of(conn))
        monkeypatch.setattr(labels, "page_reader", reader)
        path = tmp_path / "deals.csv"
        assert labels.main(["export", "--out", str(path)]) == 0
        capsys.readouterr()

        assert labels.main(["evidence", str(path)]) == 0
        out = capsys.readouterr().out
        assert "proposed for 4 rows: 1 gerçek fırsat, 1 değil, 2 belirsiz (piyasa 1, yetersiz 1, kalkmış 1)." in out
        assert "pages read 2 of 4, 1 gone." in out and "http" not in out and "getmobil:" not in out
        assert len(asked) == 4 and not any("merchantId" in url for url in asked)
        rows, problems = labels.read_csv(path)
        assert problems == []
        assert [(row.label, row.reason) for row in rows] == [
            ("deal", None),
            ("not_deal", "stale_expected"),
            ("unsure", "unclear"),
            ("unsure", "gone"),
        ]
        when = f"kontrolde ({date.today():%d.%m})"
        assert [row.note for row in rows] == [
            "İşaretlendiği gün aynı ürünün diğer satıcıları: 2 ilan, ortanca 32000, eşik 30400; fiyat ortancanın %22"
            f" altında. Aynı satıcı 1 renkte daha aynı fiyatta. Sayfa cihazı doğru; ilan {when} hâlâ satışta (24990).",
            "İşaretlendiği gün aynı model/GB/kondisyonun başka renklerinin diğer satıcıları: 1 ilan, ortanca 31000,"
            f" eşik 29450; fiyat ortancanın %3 altında. Sayfa {when} artık yok.",
            "İşaretlendiği gün karşılaştırılacak başka satıcı yoktu (ne aynı ürünün ne başka renklerinin)."
            f" Sayfa {when} okunamadı (ConnectionError).",
            "İşaretlendiği gün aynı ürünün diğer satıcıları: 1 ilan, ortanca 40000, eşik 38000; fiyat ortancanın %25"
            f" altında. Sayfa cihazı doğru; {when} ürün stokta yok.",
        ]

        assert labels.main(["load", str(path)]) == 0
        assert "precision@4: 50% (1 real deals of 2 decided; 2 unsure, left out)." in capsys.readouterr().out
        assert labels.main(["evidence", str(path)]) == 0  # every row has a label: no page is opened
        assert "every row has a label: nothing proposed." in capsys.readouterr().out and len(asked) == 4


def test_the_default_file_is_under_the_ignored_data_folder():
    ignored = (Path(labels.REPO_ROOT) / ".gitignore").read_text(encoding="utf-8").splitlines()

    assert labels.DEFAULT_DIR.relative_to(labels.REPO_ROOT).parts[0] == "data" and "data/" in ignored
