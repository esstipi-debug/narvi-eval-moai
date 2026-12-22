"""Level 0 over QuickBooks Online report exports: vendors by name (salted), bills keyed by creation time, no receipts.

The fixtures in tests/fixtures/level0/quickbooks/ are a small US company (dates MDY, multicurrency on, so
reports carry a Currency column): a duplicate and two near-duplicates of one vendor's invoice number, an
ISO date and a day-first date in an MDY file, an amount with a third decimal, a blank currency, an amount
written with a currency symbol on one line of a two-line bill, a PO in two currencies, three POs split
under an approval threshold, an adjustment with no reason and one with no poster, and an export missing
its Amount column.
"""

from __future__ import annotations

import dataclasses
import sqlite3
from pathlib import Path

import pytest

from erp_control_seam.adapters.level0.canonical import open_canonical
from erp_control_seam.adapters.level0.contract import Level0Error, Level0Options, Level0Sources
from erp_control_seam.adapters.level0.p2p_assertions import run_p2p_assertions
from erp_control_seam.adapters.level0.quickbooks import QuickBooksReportNormalizer

FIXTURES = Path(__file__).parent / "fixtures" / "level0" / "quickbooks"
SALT = b"quickbooks-level0-test-salt"
NAMES = Level0Options(date_format="MDY", vendor_column_holds="name", vendor_salt=SALT, person_column_holds="name")
ALL = Level0Sources(
    po_lines=FIXTURES / "po_lines.csv",
    bill_lines=FIXTURES / "bill_lines.csv",
    adjustment_lines=FIXTURES / "adjustment_lines.csv",
)
SPLIT = {"USD": 1_000_000}  # POs of 10,000.00 or more need approval
UNREADABLE_BILLS = [
    ("bill_lines.csv:6", "UNREADABLE_ROW:DATE_UNREADABLE"),
    ("bill_lines.csv:7", "UNREADABLE_ROW:AMOUNT_PRECISION_EXCEEDED"),
    ("bill_lines.csv:8", "UNREADABLE_ROW:FIELD_MISSING"),
    ("bill_lines.csv:8", "UNREADABLE_ROW:AMOUNT_WITHOUT_CURRENCY"),
    ("bill_lines.csv:10", "UNREADABLE_ROW:DOCUMENT_PARTLY_UNREADABLE"),
    ("bill_lines.csv:11", "UNREADABLE_ROW:NUMBER_UNREADABLE"),
]
UNREADABLE_POS = [
    ("po_lines.csv:7", "UNREADABLE_ROW:MIXED_CURRENCY_IN_DOCUMENT"),
    ("po_lines.csv:8", "UNREADABLE_ROW:MIXED_CURRENCY_IN_DOCUMENT"),
]


@pytest.fixture()
def conn():
    connection = open_canonical(":memory:")
    try:
        yield connection
    finally:
        connection.close()


def _reasons(result) -> list[tuple[str, str]]:
    return [(reference, reason) for reference, reason, _ in result.rows]


def _code(action) -> str:
    with pytest.raises(Level0Error) as refusal:
        action()
    return refusal.value.code


def test_the_reports_become_integers_and_rejections(conn: sqlite3.Connection) -> None:
    report = QuickBooksReportNormalizer(NAMES).normalize(ALL, conn)
    assert report.accepted == {"po_lines": 6, "bill_lines": 5, "adjustment_lines": 3}
    assert report.rejected == {"po_lines": 2, "bill_lines": 6, "adjustment_lines": 1}
    row = conn.execute(
        "SELECT qty_e4, unit_price_e6, amount_minor, currency, created_date, site_id FROM l0_po_lines WHERE po_key = '1003'"
    ).fetchone()
    assert row == (4_000_000, 10_000_000, 400_000, "USD", "2026-11-05", "Main DC")
    rejected = conn.execute("SELECT source, source_row, column_name, code FROM l0_rejections ORDER BY id").fetchall()
    assert rejected == [
        ("po_lines.csv", 7, "currency", "MIXED_CURRENCY_IN_DOCUMENT"),
        ("po_lines.csv", 8, "currency", "MIXED_CURRENCY_IN_DOCUMENT"),
        ("bill_lines.csv", 6, "bill_date", "DATE_UNREADABLE"),  # an ISO date in an MDY export
        ("bill_lines.csv", 7, "amount_minor", "AMOUNT_PRECISION_EXCEEDED"),
        ("bill_lines.csv", 8, "currency", "FIELD_MISSING"),
        ("bill_lines.csv", 8, "amount_minor", "AMOUNT_WITHOUT_CURRENCY"),
        ("bill_lines.csv", 11, "amount_minor", "NUMBER_UNREADABLE"),  # "$20.00"
        ("bill_lines.csv", 10, "*", "DOCUMENT_PARTLY_UNREADABLE"),  # the other line of that bill
        ("adjustment_lines.csv", 5, "adjusted_date", "DATE_UNREADABLE"),  # 13/11/2026 is day-first
    ]
    keys = conn.execute("SELECT DISTINCT bill_key FROM l0_bill_lines ORDER BY bill_key").fetchall()
    assert keys[:2] == [("11/10/2026 09:14:33 AM",), ("11/11/2026 10:02:10 AM",)]  # one bill per creation time


def test_the_p2p_assertions_find_what_the_reports_hide_and_say_what_they_cannot_see(conn: sqlite3.Connection) -> None:
    QuickBooksReportNormalizer(NAMES).normalize(ALL, conn)
    results = run_p2p_assertions(conn, in_scope_from="2026-11-01", split_threshold_minor=SPLIT, split_window_days=7)
    assert _reasons(results["P2P_1_DUPLICATE_VENDOR_INVOICE"]) == [
        ("bill:11/10/2026 09:14:33 AM", "DUPLICATE"),
        ("bill:11/11/2026 10:02:10 AM", "DUPLICATE"),
        ("bill:11/11/2026 10:30:00 AM", "NEAR_DUPLICATE"),
        ("bill:11/12/2026 08:00:00 AM", "NEAR_DUPLICATE"),
        ("bill:11/14/2026 08:00:00 AM", "NEAR_DUPLICATE"),
        *UNREADABLE_BILLS,
    ]
    no_receipts = ("NOT_EVALUABLE", "NO_SOURCE:receipt_lines")
    assert (results["P2P_2_BILLED_OVER_RECEIVED"].status, results["P2P_2_BILLED_OVER_RECEIVED"].reason) == no_receipts
    assert (results["P2P_5_RECEIPT_WITHOUT_BACKING"].status, results["P2P_5_RECEIPT_WITHOUT_BACKING"].reason) == no_receipts
    # no PO column in a bill report: nothing can be priced against a PO, which is not the same as clean
    price = results["P2P_3_PRICE_OVER_TOLERANCE"]
    assert (price.status, price.reason, price.rows) == ("NOT_EVALUABLE", "NO_COLUMN:bill_lines.po_key", ())
    assert _reasons(results["P2P_4_SPLIT_ORDERS"]) == [
        ("po:1003", "SPLIT_ORDER"),
        ("po:1004", "SPLIT_ORDER"),
        ("po:1005", "SPLIT_ORDER"),
        *UNREADABLE_POS,
    ]
    assert _reasons(results["P2P_6_ADJUSTMENT_WITHOUT_BACKING"]) == [
        ("adjustment:ADJ-2 line:1", "NO_REASON"),
        ("adjustment:ADJ-3 line:1", "NO_POSTER"),
        ("adjustment_lines.csv:5", "UNREADABLE_ROW:DATE_UNREADABLE"),
    ]


def test_a_po_column_mapped_from_a_custom_field_lets_prices_be_compared(conn: sqlite3.Connection) -> None:
    options = Level0Options(
        date_format="MDY",
        vendor_column_holds="name",
        vendor_salt=SALT,
        person_column_holds="name",
        column_overrides={"bill_lines": {"po_key": "P.O. Number"}},
    )
    sources = Level0Sources(po_lines=FIXTURES / "po_lines.csv", bill_lines=FIXTURES / "bill_lines_with_po_number.csv")
    QuickBooksReportNormalizer(options).normalize(sources, conn)
    results = run_p2p_assertions(conn, in_scope_from="2026-11-01")
    assert _reasons(results["P2P_3_PRICE_OVER_TOLERANCE"]) == [
        ("bill:11/11/2026 10:30:00 AM line:1", "PRICE_OVER_TOLERANCE"),  # 21.00 against the PO's 20.00
        ("bill:11/14/2026 09:00:00 AM line:1", "PO_NOT_FOUND"),
        *UNREADABLE_POS,
    ]


def test_vendor_names_are_hashed_never_stored_and_an_id_keying_needs_id_columns(conn: sqlite3.Connection) -> None:
    QuickBooksReportNormalizer(NAMES).normalize(ALL, conn)
    keys = {key for (key,) in conn.execute("SELECT vendor_key FROM l0_bill_lines UNION SELECT vendor_key FROM l0_po_lines")}
    assert len(keys) == 2 and all(key.startswith("h:") for key in keys)
    dump = "\n".join(conn.iterdump()).casefold()
    assert "acme" not in dump and "brightline" not in dump
    assert _code(lambda: QuickBooksReportNormalizer(Level0Options(date_format="MDY"))) == "VENDOR_NAMES_IN_EXPORT"
    ids = {"po_lines": {"vendor_key": "Vendor ID"}, "bill_lines": {"vendor_key": "Vendor ID"}}
    assert _code(lambda: QuickBooksReportNormalizer(Level0Options(date_format="MDY", column_overrides=ids))) == (
        "PERSON_NAMES_IN_EXPORT"
    )
    ids["adjustment_lines"] = {"posted_by": "Created By ID"}
    assert QuickBooksReportNormalizer(Level0Options(date_format="MDY", column_overrides=ids)).erp == "quickbooks"


def test_who_posted_an_adjustment_is_hashed_never_stored(conn: sqlite3.Connection) -> None:
    QuickBooksReportNormalizer(NAMES).normalize(ALL, conn)
    posters = [poster for (poster,) in conn.execute("SELECT posted_by FROM l0_adjustment_lines ORDER BY line_no")]
    assert posters and all(poster is None or poster.startswith("h:") for poster in posters)
    assert "warehouse lead" not in "\n".join(conn.iterdump()).casefold()  # the fixture's Created By


def test_a_single_currency_company_declares_its_currency(conn: sqlite3.Connection, tmp_path: Path) -> None:
    bills = tmp_path / "bills.csv"
    bills.write_text(
        "Create Date,Date,Num,Vendor,Product/Service,Qty,Rate,Amount\n"
        "11/10/2026 09:14:33 AM,11/10/2026,INV-9,Acme,Widget,1,10.00,10.00\n",
        encoding="utf-8",
    )
    sources = Level0Sources(bill_lines=bills)
    assert _code(lambda: QuickBooksReportNormalizer(NAMES).normalize(sources, conn)) == "MISSING_CRITICAL_COLUMN"
    QuickBooksReportNormalizer(dataclasses.replace(NAMES, home_currency="usd")).normalize(sources, conn)
    assert conn.execute("SELECT currency, amount_minor FROM l0_bill_lines").fetchall() == [("USD", 1_000)]


def test_a_missing_critical_column_stops_the_run_and_receipts_are_refused(tmp_path: Path, conn: sqlite3.Connection) -> None:
    normalizer = QuickBooksReportNormalizer(NAMES)
    without_amount = Level0Sources(bill_lines=FIXTURES / "bill_lines_without_amount.csv")
    assert _code(lambda: normalizer.normalize(without_amount, conn)) == "MISSING_CRITICAL_COLUMN"
    receipts = tmp_path / "receipts.csv"
    receipts.write_text("Date,Num\n11/02/2026,1\n", encoding="utf-8")
    sources = Level0Sources(bill_lines=FIXTURES / "bill_lines.csv", receipt_lines=receipts)
    assert _code(lambda: normalizer.normalize(sources, conn)) == "NO_RECEIPT_EXPORT"
    assert conn.execute("SELECT COUNT(*) FROM l0_meta").fetchone() == (0,)  # nothing half-written
