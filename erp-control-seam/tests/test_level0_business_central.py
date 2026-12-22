"""Level 0 over Business Central list-page exports: exact numbers, the user's dates, blank currency, the P2P assertions.

The fixtures in tests/fixtures/level0/business_central/ are a small UK company (dates DMY, GBP) with
what real exports carry: a duplicate and a near-duplicate vendor invoice number, bills above what was
received, a price 5 % above its PO, three POs split under an approval threshold, a receipt with no PO
and one on a PO that does not exist, a PO in two currencies, an ISO date and a US date in a DMY file, an
amount with a third decimal, a blank Currency Code (Business Central's way of saying "local currency"),
an adjustment with no reason, one with nobody who posted it, and one of zero.
"""

from __future__ import annotations

import dataclasses
import sqlite3
from pathlib import Path

import pytest

from erp_control_seam.adapters.level0.business_central import BusinessCentralExportNormalizer
from erp_control_seam.adapters.level0.canonical import open_canonical
from erp_control_seam.adapters.level0.contract import Level0Error, Level0Options, Level0Sources
from erp_control_seam.adapters.level0.p2p_assertions import run_p2p_assertions

FIXTURES = Path(__file__).parent / "fixtures" / "level0" / "business_central"
ALL = Level0Sources(
    po_lines=FIXTURES / "po_lines.csv",
    receipt_lines=FIXTURES / "receipt_lines.csv",
    bill_lines=FIXTURES / "bill_lines.csv",
    adjustment_lines=FIXTURES / "adjustment_lines.csv",
)
UK = Level0Options(date_format="DMY")
SPLIT = {"GBP": 1_000_000}  # POs of 10,000.00 or more need approval
UNREADABLE_BILLS = [
    ("bill_lines.csv:6", "UNREADABLE_ROW:DATE_UNREADABLE"),
    ("bill_lines.csv:7", "UNREADABLE_ROW:AMOUNT_PRECISION_EXCEEDED"),
    ("bill_lines.csv:8", "UNREADABLE_ROW:FIELD_MISSING"),
    ("bill_lines.csv:8", "UNREADABLE_ROW:AMOUNT_WITHOUT_CURRENCY"),
]
UNREADABLE_POS = [
    ("po_lines.csv:7", "UNREADABLE_ROW:MIXED_CURRENCY_IN_DOCUMENT"),
    ("po_lines.csv:8", "UNREADABLE_ROW:MIXED_CURRENCY_IN_DOCUMENT"),
]
UNREADABLE_RECEIPTS = [("receipt_lines.csv:7", "UNREADABLE_ROW:DATE_UNREADABLE")]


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


def test_the_exports_become_integers_and_rejections(conn: sqlite3.Connection) -> None:
    report = BusinessCentralExportNormalizer(UK).normalize(ALL, conn)
    assert report.accepted == {"po_lines": 6, "receipt_lines": 5, "bill_lines": 6, "adjustment_lines": 3}
    assert report.rejected == {"po_lines": 2, "receipt_lines": 1, "bill_lines": 4, "adjustment_lines": 1}
    row = conn.execute(
        "SELECT vendor_key, qty_e4, unit_price_e6, amount_minor, currency, created_date FROM l0_po_lines "
        "WHERE po_key = 'PO-1003'"
    ).fetchone()
    assert row == ("business_central:V20000", 4_000_000, 10_000_000, 400_000, "GBP", "2026-11-05")  # 05/11 is 5 Nov
    assert conn.execute("SELECT status FROM l0_bill_lines WHERE bill_key = 'PPI-3004'").fetchone() == ("VOIDED",)
    assert conn.execute("SELECT qty_e4 FROM l0_adjustment_lines WHERE adjustment_key = '401'").fetchone() == (-20_000,)
    rejected = conn.execute("SELECT source, source_row, column_name, code FROM l0_rejections ORDER BY id").fetchall()
    assert rejected == [
        ("po_lines.csv", 7, "currency", "MIXED_CURRENCY_IN_DOCUMENT"),
        ("po_lines.csv", 8, "currency", "MIXED_CURRENCY_IN_DOCUMENT"),
        ("receipt_lines.csv", 7, "received_date", "DATE_UNREADABLE"),  # an ISO date in a DMY file
        ("bill_lines.csv", 6, "bill_date", "DATE_UNREADABLE"),  # 11/13/2026: a US date in a DMY file
        ("bill_lines.csv", 7, "amount_minor", "AMOUNT_PRECISION_EXCEEDED"),
        ("bill_lines.csv", 8, "currency", "FIELD_MISSING"),  # blank: the local currency, but nobody said which
        ("bill_lines.csv", 8, "amount_minor", "AMOUNT_WITHOUT_CURRENCY"),
        ("adjustment_lines.csv", 5, "qty_e4", "ZERO_QUANTITY"),
    ]


def test_every_p2p_assertion_finds_what_the_exports_hide(conn: sqlite3.Connection) -> None:
    BusinessCentralExportNormalizer(UK).normalize(ALL, conn)
    results = run_p2p_assertions(conn, in_scope_from="2026-11-01", split_threshold_minor=SPLIT, split_window_days=7)
    assert {name: result.status for name, result in results.items()} == {
        **dict.fromkeys(results, "VIOLATIONS"),
        "P2P_7_PRICE_OVER_AGREEMENT": "NOT_EVALUABLE",  # no agreed-price export here: never clean
        "P2P_8_OFF_CONTRACT_PURCHASE": "NOT_EVALUABLE",
        "P2P_9_APPROVAL_LATENCY": "NOT_EVALUABLE",
    }
    assert _reasons(results["P2P_1_DUPLICATE_VENDOR_INVOICE"]) == [
        ("bill:PPI-3001", "DUPLICATE"),
        ("bill:PPI-3002", "DUPLICATE"),  # Paid is as live as Open
        ("bill:PPI-3003", "NEAR_DUPLICATE"),  # INV1002 and 0INV-1002; the Canceled inv-1002 is not live
        ("bill:PPI-3008", "NEAR_DUPLICATE"),
        *UNREADABLE_BILLS,
    ]
    assert _reasons(results["P2P_2_BILLED_OVER_RECEIVED"]) == [
        ("po:PO-1001 item:1896-S", "BILLED_OVER_RECEIVED"),
        ("po:PO-1002 item:1900-S", "BILLED_OVER_RECEIVED"),
        ("bill:PPI-3009", "NO_PO_REFERENCE"),
        *UNREADABLE_BILLS,
        *UNREADABLE_RECEIPTS,
    ]
    assert _reasons(results["P2P_3_PRICE_OVER_TOLERANCE"]) == [
        ("bill:PPI-3003 line:1", "PRICE_OVER_TOLERANCE"),
        ("bill:PPI-3009 line:1", "NO_PO_REFERENCE"),  # no PO to price it against: unchecked is not clean
        *UNREADABLE_BILLS,
        *UNREADABLE_POS,
    ]
    assert _reasons(results["P2P_4_SPLIT_ORDERS"]) == [
        ("po:PO-1003", "SPLIT_ORDER"),
        ("po:PO-1004", "SPLIT_ORDER"),
        ("po:PO-1005", "SPLIT_ORDER"),
        *UNREADABLE_POS,
    ]
    assert _reasons(results["P2P_5_RECEIPT_WITHOUT_BACKING"]) == [
        ("receipt:PR-2003 line:1", "NO_PO_REFERENCE"),
        ("receipt:PR-2005 line:1", "PO_NOT_FOUND"),
        ("po:PO-1001 item:1896-S", "RECEIVED_OVER_ORDERED"),
        *UNREADABLE_POS,
        *UNREADABLE_RECEIPTS,
    ]
    assert _reasons(results["P2P_6_ADJUSTMENT_WITHOUT_BACKING"]) == [
        ("adjustment:402 line:1", "NO_REASON"),
        ("adjustment:403 line:1", "NO_POSTER"),
        ("adjustment_lines.csv:5", "UNREADABLE_ROW:ZERO_QUANTITY"),
    ]


def test_a_blank_currency_is_the_local_one_only_when_it_is_declared(conn: sqlite3.Connection) -> None:
    normalizer = BusinessCentralExportNormalizer(dataclasses.replace(UK, home_currency=" gbp "))
    report = normalizer.normalize(Level0Sources(bill_lines=FIXTURES / "bill_lines.csv"), conn)
    assert (report.accepted, report.rejected) == ({"bill_lines": 7}, {"bill_lines": 2})
    assert conn.execute("SELECT currency, amount_minor FROM l0_bill_lines WHERE bill_key = 'PPI-3007'").fetchone() == (
        "GBP",
        1_000,
    )
    assert _code(lambda: dataclasses.replace(UK, home_currency="XYZ")) == "HOME_CURRENCY_UNKNOWN"


def test_the_same_export_read_with_the_wrong_date_format_is_rejected_not_guessed(conn: sqlite3.Connection) -> None:
    BusinessCentralExportNormalizer(Level0Options(date_format="MDY")).normalize(
        Level0Sources(bill_lines=FIXTURES / "bill_lines.csv"), conn
    )
    days = dict(conn.execute("SELECT bill_key, bill_date FROM l0_bill_lines").fetchall())
    assert days == {"PPI-3001": "2026-10-11", "PPI-3002": "2026-11-11", "PPI-3003": "2026-11-11",
                    "PPI-3004": "2026-12-11", "PPI-3005": "2026-11-13"}  # fmt: skip
    unreadable_days = conn.execute(
        "SELECT source_row FROM l0_rejections WHERE code = 'DATE_UNREADABLE' ORDER BY source_row"
    ).fetchall()
    assert unreadable_days == [(7,), (8,), (9,), (10,)]  # 13/11 and 14/11 have no month 13 or 14: none is swapped


def test_a_missing_critical_column_stops_the_run(conn: sqlite3.Connection) -> None:
    sources = Level0Sources(bill_lines=FIXTURES / "bill_lines_without_amount.csv")
    assert _code(lambda: BusinessCentralExportNormalizer(UK).normalize(sources, conn)) == "MISSING_CRITICAL_COLUMN"
    assert conn.execute("SELECT COUNT(*) FROM l0_meta").fetchone() == (0,)  # nothing half-written


def test_a_localized_caption_is_read_through_an_override(tmp_path: Path, conn: sqlite3.Connection) -> None:
    bills = tmp_path / "bills.csv"
    bills.write_text(
        "Document No.,Buy-from Vendor No.,Vendor Invoice No.,Line Amount Excl. VAT,Currency Code,Posting Date\n"
        "PPI-1,V10000,INV-1,10.00,,19/11/2026\n",
        encoding="utf-8",
    )
    options = Level0Options(
        date_format="DMY", column_overrides={"bill_lines": {"amount_minor": "Line Amount Excl. VAT"}}, home_currency="GBP"
    )
    BusinessCentralExportNormalizer(options).normalize(Level0Sources(bill_lines=bills), conn)
    assert conn.execute("SELECT bill_key, amount_minor, currency, status FROM l0_bill_lines").fetchall() == [
        ("PPI-1", 1_000, "GBP", "LIVE")
    ]
