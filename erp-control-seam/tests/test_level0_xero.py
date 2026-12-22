"""Level 0 over a Xero bill export: hashed contacts, declared dates, bills told apart without an id, P2P_1 only.

The fixture in tests/fixtures/level0/xero/ is a small Australian organisation (dates DMY, AUD) with what a real
export carries: a duplicate and a near-duplicate invoice number from one contact, a voided bill re-entered under
the same number, an ISO date in a DMY file, an amount with a third decimal (the other line of its bill goes with
it), a blank currency and one bill in two currencies. Xero exports no receipts, adjustments or (as far as any
source read says) purchase orders, so every assertion but P2P_1 is NOT_EVALUABLE.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from erp_control_seam.adapters.level0.canonical import open_canonical
from erp_control_seam.adapters.level0.contract import Level0Error, Level0Options, Level0Sources
from erp_control_seam.adapters.level0.p2p_assertions import run_p2p_assertions
from erp_control_seam.adapters.level0.xero import XeroBillExportNormalizer

FIXTURES = Path(__file__).parent / "fixtures" / "level0" / "xero"
BILLS = Level0Sources(bill_lines=FIXTURES / "bill_lines.csv")
SALT = b"0123456789abcdef-xero-salt"
AU = Level0Options(date_format="DMY", vendor_column_holds="name", vendor_salt=SALT)
UNREADABLE = [
    ("bill_lines.csv:8", "UNREADABLE_ROW:DATE_UNREADABLE"),
    ("bill_lines.csv:9", "UNREADABLE_ROW:AMOUNT_PRECISION_EXCEEDED"),
    ("bill_lines.csv:10", "UNREADABLE_ROW:DOCUMENT_PARTLY_UNREADABLE"),
    ("bill_lines.csv:11", "UNREADABLE_ROW:FIELD_MISSING"),
    ("bill_lines.csv:11", "UNREADABLE_ROW:AMOUNT_WITHOUT_CURRENCY"),
    ("bill_lines.csv:12", "UNREADABLE_ROW:MIXED_CURRENCY_IN_DOCUMENT"),
    ("bill_lines.csv:13", "UNREADABLE_ROW:MIXED_CURRENCY_IN_DOCUMENT"),
]


@pytest.fixture()
def conn():
    connection = open_canonical(":memory:")
    try:
        yield connection
    finally:
        connection.close()


def _code(action) -> str:
    with pytest.raises(Level0Error) as refusal:
        action()
    return refusal.value.code


def _write(folder: Path, name: str, *lines: str) -> Path:
    path = folder / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_the_export_becomes_integers_and_rejections(conn: sqlite3.Connection) -> None:
    report = XeroBillExportNormalizer(AU).normalize(BILLS, conn)
    assert (report.erp, report.accepted, report.rejected) == ("xero", {"bill_lines": 9}, {"bill_lines": 7})
    row = conn.execute(
        "SELECT bill_number, sku, qty_e4, unit_price_e6, amount_minor, currency, bill_date, status FROM l0_bill_lines "
        "WHERE source_row = 16"
    ).fetchone()
    assert row == ("INV-5001", "WIDGET-2", 250_000, 22_000_000, 55_000, "AUD", "2026-11-16", "LIVE")
    assert conn.execute("SELECT source_row, column_name, code FROM l0_rejections ORDER BY id").fetchall() == [
        (8, "bill_date", "DATE_UNREADABLE"),  # an ISO date in a file declared DMY
        (9, "amount_minor", "AMOUNT_PRECISION_EXCEEDED"),
        (11, "currency", "FIELD_MISSING"),
        (11, "amount_minor", "AMOUNT_WITHOUT_CURRENCY"),
        (10, "*", "DOCUMENT_PARTLY_UNREADABLE"),  # the other line of row 9's bill
        (12, "currency", "MIXED_CURRENCY_IN_DOCUMENT"),
        (13, "currency", "MIXED_CURRENCY_IN_DOCUMENT"),
    ]


def test_a_bill_is_its_contact_number_date_and_status(conn: sqlite3.Connection) -> None:
    XeroBillExportNormalizer(AU).normalize(BILLS, conn)
    bills = {key: count for key, count in conn.execute("SELECT bill_key, COUNT(*) FROM l0_bill_lines GROUP BY bill_key")}
    assert len(bills) == 8 and sorted(bills.values()) == [1, 1, 1, 1, 1, 1, 1, 2]  # the Delta bill has two lines
    reentered, voided = (
        key for (key,) in conn.execute("SELECT bill_key FROM l0_bill_lines WHERE bill_number = 'INV-2001' ORDER BY status")
    )  # fmt: skip
    assert reentered.split("|")[1:] == ["INV-2001", "03/11/2026", "awaiting payment"]
    assert voided.split("|")[1:] == ["INV-2001", "03/11/2026", "voided"]  # same number and day: two bills


def test_p2p_1_finds_the_duplicates_and_nothing_else_is_evaluable(conn: sqlite3.Connection) -> None:
    XeroBillExportNormalizer(AU).normalize(BILLS, conn)
    results = run_p2p_assertions(conn, in_scope_from="2026-11-01", split_threshold_minor={"AUD": 1_000_000})
    assert {name: (result.status, result.reason) for name, result in results.items()} == {
        "P2P_1_DUPLICATE_VENDOR_INVOICE": ("VIOLATIONS", None),
        "P2P_2_BILLED_OVER_RECEIVED": ("NOT_EVALUABLE", "NO_SOURCE:receipt_lines"),
        "P2P_3_PRICE_OVER_TOLERANCE": ("NOT_EVALUABLE", "NO_SOURCE:po_lines"),
        "P2P_4_SPLIT_ORDERS": ("NOT_EVALUABLE", "NO_SOURCE:po_lines"),
        "P2P_5_RECEIPT_WITHOUT_BACKING": ("NOT_EVALUABLE", "NO_SOURCE:receipt_lines,po_lines"),
        "P2P_6_ADJUSTMENT_WITHOUT_BACKING": ("NOT_EVALUABLE", "NO_SOURCE:adjustment_lines"),
        "P2P_7_PRICE_OVER_AGREEMENT": ("NOT_EVALUABLE", "NO_SOURCE:po_lines,agreed_prices"),
        "P2P_8_OFF_CONTRACT_PURCHASE": ("NOT_EVALUABLE", "NO_SOURCE:po_lines,agreed_prices"),
        "P2P_9_APPROVAL_LATENCY": ("NOT_EVALUABLE", "NO_SOURCE:approval_steps"),
    }
    rows = results["P2P_1_DUPLICATE_VENDOR_INVOICE"].rows
    found = [(ref.split("|")[1], ref.split("|")[2], reason) for ref, reason, _ in rows if "|" in ref]
    assert found == [
        ("INV-1001", "10/11/2026", "DUPLICATE"),
        ("INV-1001", "11/11/2026", "DUPLICATE"),
        ("INV1002", "11/11/2026", "NEAR_DUPLICATE"),
        ("inv-1002", "12/11/2026", "NEAR_DUPLICATE"),  # the same contact written another way, hashed alike
    ]  # INV-2001 is not here: its first bill was voided before it was entered again
    assert [(ref, reason) for ref, reason, _ in rows if "|" not in ref] == UNREADABLE


def test_contact_names_are_hashed_and_never_stored(conn: sqlite3.Connection) -> None:
    XeroBillExportNormalizer(AU).normalize(BILLS, conn)
    vendors = {key for (key,) in conn.execute("SELECT DISTINCT vendor_key FROM l0_bill_lines")}
    assert len(vendors) == 3 and all(key.startswith("h:") for key in vendors)  # Acme, Beta, Delta
    dump = "\n".join(conn.iterdump()).casefold()
    assert not [name for name in ("acme", "traders", "logistics", "packaging") if name in dump]
    assert _code(lambda: XeroBillExportNormalizer(Level0Options(date_format="DMY"))) == "VENDOR_NAMES_MUST_BE_HASHED"
    assert _code(lambda: Level0Options(date_format="DMY", vendor_column_holds="name")) == "ANONYMIZATION_SALT_REQUIRED"


def test_what_xero_does_not_export_is_refused_not_assumed(conn: sqlite3.Connection, tmp_path: Path) -> None:
    for kind in ("po_lines", "receipt_lines", "adjustment_lines"):
        sources = Level0Sources(bill_lines=FIXTURES / "bill_lines.csv", **{kind: tmp_path / f"{kind}.csv"})
        assert _code(lambda sources=sources: XeroBillExportNormalizer(AU).normalize(sources, conn)) == "NOT_A_XERO_EXPORT"
    assert conn.execute("SELECT COUNT(*) FROM l0_meta").fetchone() == (0,)  # nothing half-written


def test_a_missing_critical_column_stops_the_run(conn: sqlite3.Connection) -> None:
    sources = Level0Sources(bill_lines=FIXTURES / "bill_lines_without_amount.csv")
    assert _code(lambda: XeroBillExportNormalizer(AU).normalize(sources, conn)) == "MISSING_CRITICAL_COLUMN"
    assert conn.execute("SELECT COUNT(*) FROM l0_meta").fetchone() == (0,)


def test_two_bills_that_agree_on_all_four_read_as_one_whose_lines_repeat(conn: sqlite3.Connection, tmp_path: Path) -> None:
    same = "Acme Supplies Pty Ltd,INV-7001,19/11/2026,WIDGET-1,1,10.00,10.00,AUD,Awaiting Payment"
    bills = _write(tmp_path, "bills.csv", "ContactName,InvoiceNumber,InvoiceDate,InventoryItemCode,Quantity,UnitAmount,"
                   "LineAmount,Currency,Status", same, same)  # fmt: skip
    XeroBillExportNormalizer(AU).normalize(Level0Sources(bill_lines=bills), conn)
    assert conn.execute("SELECT COUNT(DISTINCT bill_key), COUNT(*) FROM l0_bill_lines").fetchone() == (1, 2)
    duplicates = run_p2p_assertions(conn, in_scope_from="2026-11-01")["P2P_1_DUPLICATE_VENDOR_INVOICE"]
    assert duplicates.status == "VIOLATIONS" and [reason for _, reason, _ in duplicates.rows] == ["REPEATED_LINES"]


def test_a_file_that_carries_a_bill_id_keeps_it_and_sees_that_duplicate(conn: sqlite3.Connection, tmp_path: Path) -> None:
    same = "Acme Supplies Pty Ltd,INV-7001,19/11/2026,10.00,AUD,Awaiting Payment"
    bills = _write(tmp_path, "bills.csv", "BillID,ContactName,InvoiceNumber,InvoiceDate,LineAmount,Currency,Status",
                   f"B-1,{same}", f"B-2,{same}")  # fmt: skip
    options = Level0Options(date_format="DMY", vendor_column_holds="name", vendor_salt=SALT,
                            column_overrides={"bill_lines": {"bill_key": "BillID"}})  # fmt: skip
    XeroBillExportNormalizer(options).normalize(Level0Sources(bill_lines=bills), conn)
    results = run_p2p_assertions(conn, in_scope_from="2026-11-01")
    assert [(ref, reason) for ref, reason, _ in results["P2P_1_DUPLICATE_VENDOR_INVOICE"].rows] == [
        ("bill:B-1", "DUPLICATE"),
        ("bill:B-2", "DUPLICATE"),
    ]


def test_a_short_row_is_a_rejection_and_a_file_without_status_still_keys_its_bills(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    bills = _write(tmp_path, "bills.csv", "ContactName,InvoiceNumber,InvoiceDate,LineAmount,Currency",
                   "Acme Supplies Pty Ltd,INV-1,19/11/2026,10.00,AUD", "Acme Supplies Pty Ltd,INV-1,20/11/2026,10.00,AUD",
                   "Acme Supplies Pty Ltd,INV-2")  # fmt: skip
    report = XeroBillExportNormalizer(AU).normalize(Level0Sources(bill_lines=bills), conn)
    assert (report.accepted, report.rejected) == ({"bill_lines": 2}, {"bill_lines": 1})
    keys = [key for (key,) in conn.execute("SELECT bill_key FROM l0_bill_lines ORDER BY source_row")]
    assert [key.split("|")[1:] for key in keys] == [["INV-1", "19/11/2026", ""], ["INV-1", "20/11/2026", ""]]
    assert conn.execute("SELECT source_row, code, document_key FROM l0_rejections").fetchall() == [(4, "ROW_SHAPE", None)]
