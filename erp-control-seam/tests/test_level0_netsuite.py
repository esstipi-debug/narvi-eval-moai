"""Level 0 over NetSuite saved-search exports: exact numbers, declared dates, hashed vendors, the P2P assertions.

The fixtures in tests/fixtures/level0/netsuite/ are a small US account (dates MDY) with what real
exports carry: a duplicate and a near-duplicate invoice number, a bill above what was received, a
price 5 % above its PO, three POs split under an approval threshold, a receipt with no PO and one on a
PO that does not exist, a PO in two currencies, an ISO date in an MDY file, an amount with a third
decimal, a blank currency, and adjustments with no reason and no poster.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from erp_control_seam.adapters.level0.canonical import open_canonical
from erp_control_seam.adapters.level0.contract import Level0Error, Level0Options, Level0Sources
from erp_control_seam.adapters.level0.netsuite import NetSuiteSavedSearchNormalizer
from erp_control_seam.adapters.level0.p2p_assertions import run_p2p_assertions
from erp_control_seam.adapters.level0.parsing import read_date
from erp_control_seam.sql_audit import run_fail_closed_sql_audit

FIXTURES = Path(__file__).parent / "fixtures" / "level0" / "netsuite"
ALL = Level0Sources(
    po_lines=FIXTURES / "po_lines.csv",
    receipt_lines=FIXTURES / "receipt_lines.csv",
    bill_lines=FIXTURES / "bill_lines.csv",
    adjustment_lines=FIXTURES / "adjustment_lines.csv",
)
US = Level0Options(date_format="MDY")
SPLIT = {"USD": 1_000_000}  # POs of 10,000.00 or more need approval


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
    report = NetSuiteSavedSearchNormalizer(US).normalize(ALL, conn)
    assert report.accepted == {"po_lines": 6, "receipt_lines": 5, "bill_lines": 6, "adjustment_lines": 3}
    assert report.rejected == {"po_lines": 2, "receipt_lines": 1, "bill_lines": 4, "adjustment_lines": 1}
    row = conn.execute(
        "SELECT vendor_key, qty_e4, unit_price_e6, amount_minor, currency, created_date FROM l0_po_lines "
        "WHERE po_key = '103'"
    ).fetchone()
    assert row == ("netsuite:502", 4_000_000, 10_000_000, 400_000, "USD", "2026-11-05")
    rejected = conn.execute("SELECT source, source_row, column_name, code FROM l0_rejections ORDER BY id").fetchall()
    assert rejected == [
        ("po_lines.csv", 7, "currency", "MIXED_CURRENCY_IN_DOCUMENT"),
        ("po_lines.csv", 8, "currency", "MIXED_CURRENCY_IN_DOCUMENT"),
        ("receipt_lines.csv", 7, "received_date", "DATE_UNREADABLE"),
        ("bill_lines.csv", 6, "bill_date", "DATE_UNREADABLE"),
        ("bill_lines.csv", 7, "amount_minor", "AMOUNT_PRECISION_EXCEEDED"),
        ("bill_lines.csv", 8, "currency", "FIELD_MISSING"),
        ("bill_lines.csv", 8, "amount_minor", "AMOUNT_WITHOUT_CURRENCY"),
        ("adjustment_lines.csv", 5, "qty_e4", "ZERO_QUANTITY"),
    ]
    assert conn.execute("SELECT typeof(qty_e4), typeof(amount_minor) FROM l0_bill_lines LIMIT 1").fetchone() == (
        "integer",
        "integer",
    )


def test_every_p2p_assertion_finds_what_the_exports_hide(conn: sqlite3.Connection) -> None:
    NetSuiteSavedSearchNormalizer(US).normalize(ALL, conn)
    results = run_p2p_assertions(conn, in_scope_from="2026-11-01", split_threshold_minor=SPLIT, split_window_days=7)
    unreadable_bills = [
        ("bill_lines.csv:6", "UNREADABLE_ROW:DATE_UNREADABLE"),
        ("bill_lines.csv:7", "UNREADABLE_ROW:AMOUNT_PRECISION_EXCEEDED"),
        ("bill_lines.csv:8", "UNREADABLE_ROW:FIELD_MISSING"),
        ("bill_lines.csv:8", "UNREADABLE_ROW:AMOUNT_WITHOUT_CURRENCY"),
    ]
    unreadable_pos = [("po_lines.csv:7", "UNREADABLE_ROW:MIXED_CURRENCY_IN_DOCUMENT")] + [
        ("po_lines.csv:8", "UNREADABLE_ROW:MIXED_CURRENCY_IN_DOCUMENT")
    ]
    unreadable_receipts = [("receipt_lines.csv:7", "UNREADABLE_ROW:DATE_UNREADABLE")]
    assert {name: result.status for name, result in results.items()} == {
        **dict.fromkeys(results, "VIOLATIONS"),
        "P2P_7_PRICE_OVER_AGREEMENT": "NOT_EVALUABLE",  # no agreed-price export here: never clean
        "P2P_8_OFF_CONTRACT_PURCHASE": "NOT_EVALUABLE",
        "P2P_9_APPROVAL_LATENCY": "NOT_EVALUABLE",
    }
    assert _reasons(results["P2P_1_DUPLICATE_VENDOR_INVOICE"]) == [
        ("bill:301", "DUPLICATE"),
        ("bill:302", "DUPLICATE"),
        ("bill:303", "NEAR_DUPLICATE"),
        ("bill:308", "NEAR_DUPLICATE"),
        *unreadable_bills,
    ]
    assert _reasons(results["P2P_2_BILLED_OVER_RECEIVED"]) == [
        ("po:101 item:901", "BILLED_OVER_RECEIVED"),
        ("po:102 item:902", "BILLED_OVER_RECEIVED"),
        ("bill:309", "NO_PO_REFERENCE"),
        *unreadable_bills,
        *unreadable_receipts,
    ]
    assert _reasons(results["P2P_3_PRICE_OVER_TOLERANCE"]) == [
        ("bill:303 line:1", "PRICE_OVER_TOLERANCE"),
        ("bill:309 line:1", "NO_PO_REFERENCE"),  # no PO to price it against: unchecked is not clean
        *unreadable_bills,
        *unreadable_pos,
    ]
    assert _reasons(results["P2P_4_SPLIT_ORDERS"]) == [
        ("po:103", "SPLIT_ORDER"),
        ("po:104", "SPLIT_ORDER"),
        ("po:105", "SPLIT_ORDER"),
        *unreadable_pos,
    ]
    assert _reasons(results["P2P_5_RECEIPT_WITHOUT_BACKING"]) == [
        ("receipt:203 line:1", "NO_PO_REFERENCE"),
        ("receipt:205 line:1", "PO_NOT_FOUND"),
        ("po:101 item:901", "RECEIVED_OVER_ORDERED"),
        *unreadable_pos,
        *unreadable_receipts,
    ]
    assert _reasons(results["P2P_6_ADJUSTMENT_WITHOUT_BACKING"]) == [
        ("adjustment:402 line:1", "NO_REASON"),
        ("adjustment:403 line:1", "NO_POSTER"),
        ("adjustment_lines.csv:5", "UNREADABLE_ROW:ZERO_QUANTITY"),
    ]
    split = dict((reference, detail) for reference, _, detail in results["P2P_4_SPLIT_ORDERS"].rows)
    assert "vendor netsuite:502" in split["po:103"]


def test_what_was_not_exported_is_not_evaluable_never_clean(conn: sqlite3.Connection) -> None:
    NetSuiteSavedSearchNormalizer(US).normalize(Level0Sources(bill_lines=FIXTURES / "bill_lines.csv"), conn)
    results = run_p2p_assertions(conn, in_scope_from="2026-11-01")
    assert {name: (result.status, result.reason) for name, result in results.items() if result.status != "VIOLATIONS"} == {
        "P2P_2_BILLED_OVER_RECEIVED": ("NOT_EVALUABLE", "NO_SOURCE:receipt_lines"),
        "P2P_3_PRICE_OVER_TOLERANCE": ("NOT_EVALUABLE", "NO_SOURCE:po_lines"),
        "P2P_4_SPLIT_ORDERS": ("NOT_EVALUABLE", "NO_SOURCE:po_lines"),
        "P2P_5_RECEIPT_WITHOUT_BACKING": ("NOT_EVALUABLE", "NO_SOURCE:receipt_lines,po_lines"),
        "P2P_6_ADJUSTMENT_WITHOUT_BACKING": ("NOT_EVALUABLE", "NO_SOURCE:adjustment_lines"),
        "P2P_7_PRICE_OVER_AGREEMENT": ("NOT_EVALUABLE", "NO_SOURCE:po_lines,agreed_prices"),
        "P2P_8_OFF_CONTRACT_PURCHASE": ("NOT_EVALUABLE", "NO_SOURCE:po_lines,agreed_prices"),
        "P2P_9_APPROVAL_LATENCY": ("NOT_EVALUABLE", "NO_SOURCE:approval_steps"),
    }


def test_clean_exports_are_clean_and_a_missing_threshold_is_said(tmp_path: Path, conn: sqlite3.Connection) -> None:
    clean = {
        "po_lines.csv": FIXTURES.joinpath("po_lines.csv").read_text().splitlines()[:3],
        "receipt_lines.csv": FIXTURES.joinpath("receipt_lines.csv").read_text().splitlines()[:2],
        "bill_lines.csv": FIXTURES.joinpath("bill_lines.csv").read_text().splitlines()[:2],
        "adjustment_lines.csv": FIXTURES.joinpath("adjustment_lines.csv").read_text().splitlines()[:2],
    }
    for name, lines in clean.items():
        tmp_path.joinpath(name).write_text("\n".join(lines) + "\n", encoding="utf-8")
    receipts = tmp_path / "receipt_lines.csv"
    receipts.write_text(receipts.read_text() + "202,11/06/2026,102,501,902,5,DC-1\n", encoding="utf-8")
    sources = Level0Sources(*(tmp_path / name for name in clean))
    NetSuiteSavedSearchNormalizer(US).normalize(sources, conn)
    results = run_p2p_assertions(conn, in_scope_from="2026-11-01")
    assert {name: result.status for name, result in results.items()} == {
        **dict.fromkeys(results, "CLEAN"),
        "P2P_4_SPLIT_ORDERS": "NOT_EVALUABLE",
        "P2P_7_PRICE_OVER_AGREEMENT": "NOT_EVALUABLE",
        "P2P_8_OFF_CONTRACT_PURCHASE": "NOT_EVALUABLE",
        "P2P_9_APPROVAL_LATENCY": "NOT_EVALUABLE",
    }
    assert results["P2P_4_SPLIT_ORDERS"].reason == "NO_APPROVAL_THRESHOLD"


def test_a_missing_critical_column_stops_the_run(conn: sqlite3.Connection) -> None:
    sources = Level0Sources(bill_lines=FIXTURES / "bill_lines_without_amount.csv")
    assert _code(lambda: NetSuiteSavedSearchNormalizer(US).normalize(sources, conn)) == "MISSING_CRITICAL_COLUMN"
    assert conn.execute("SELECT COUNT(*) FROM l0_meta").fetchone() == (0,)  # nothing half-written


def test_the_same_cell_is_another_day_in_another_country() -> None:
    assert (read_date("03/04/2026", "MDY"), read_date("03/04/2026", "DMY")) == ("2026-03-04", "2026-04-03")
    assert _code(lambda: Level0Options(date_format="AUTO")) == "DATE_FORMAT_UNDECLARED"


def test_vendor_names_are_hashed_and_never_stored(tmp_path: Path, conn: sqlite3.Connection) -> None:
    bills = tmp_path / "bills.csv"
    bills.write_text(
        "Internal ID,Date,Reference No.,Name,Amount,Currency\n"
        "1,19/11/2026,A-1,Acme Pty Ltd,10.00,AUD\n"
        "2,19/11/2026,A-1, acme pty ltd ,10.00,AUD\n"
        "3,31/11/2026,A-2,Acme Pty Ltd,10.00,AUD\n",
        encoding="utf-8",
    )
    options = Level0Options(
        date_format="DMY",
        vendor_column_holds="name",
        vendor_salt=b"0123456789abcdef-salt",
        column_overrides={"bill_lines": {"vendor_key": "Name"}},
    )
    NetSuiteSavedSearchNormalizer(options).normalize(Level0Sources(bill_lines=bills), conn)
    keys = {key for (key,) in conn.execute("SELECT vendor_key FROM l0_bill_lines")}
    assert len(keys) == 1 and next(iter(keys)).startswith("h:")
    dump = "\n".join(conn.iterdump())
    assert "acme" not in dump.casefold()
    assert _reasons(run_p2p_assertions(conn, in_scope_from="2026-11-01")["P2P_1_DUPLICATE_VENDOR_INVOICE"]) == [
        ("bill:1", "DUPLICATE"),
        ("bill:2", "DUPLICATE"),
        ("bills.csv:4", "UNREADABLE_ROW:DATE_UNREADABLE"),
    ]
    assert _code(lambda: Level0Options(date_format="DMY", vendor_column_holds="name")) == "ANONYMIZATION_SALT_REQUIRED"


def test_files_that_cannot_be_read_exactly_are_refused_whole(tmp_path: Path, conn: sqlite3.Connection) -> None:
    normalizer = NetSuiteSavedSearchNormalizer(US)
    excel = tmp_path / "bills.xlsx"
    excel.write_bytes(b"PK")
    latin = tmp_path / "bills.csv"
    latin.write_bytes("Internal ID\nCaf\xe9\n".encode("latin-1"))
    quoted = tmp_path / "quoted.csv"
    quoted.write_text('Internal ID,Amount\n"1,2\n', encoding="utf-8")
    for source, expected in ((excel, "EXCEL_NOT_READ"), (latin, "SOURCE_NOT_UTF8"), (quoted, "SOURCE_UNREADABLE")):
        assert _code(lambda source=source: normalizer.normalize(Level0Sources(bill_lines=source), conn)) == expected


def test_a_json_export_reads_like_a_csv(tmp_path: Path, conn: sqlite3.Connection) -> None:
    bills = tmp_path / "bills.json"
    bills.write_text(
        '[{"Internal ID": 1, "Date": "11/19/2026", "Reference No.": "J-1", "Name: Internal ID": 501, '
        '"Amount": 10.10, "Currency": "USD", "Status": null}]',
        encoding="utf-8",
    )
    NetSuiteSavedSearchNormalizer(US).normalize(Level0Sources(bill_lines=bills), conn)
    assert conn.execute("SELECT bill_key, amount_minor, status FROM l0_bill_lines").fetchall() == [("1", 1010, "LIVE")]
    nested = tmp_path / "nested.json"
    nested.write_text('[{"Internal ID": {"id": 1}}]', encoding="utf-8")
    other = open_canonical(":memory:")
    try:
        sources = Level0Sources(bill_lines=nested)
        assert _code(lambda: NetSuiteSavedSearchNormalizer(US).normalize(sources, other)) == "SOURCE_UNREADABLE"
    finally:
        other.close()


def test_one_run_per_database_and_an_iso_scope(conn: sqlite3.Connection) -> None:
    NetSuiteSavedSearchNormalizer(US).normalize(ALL, conn)
    assert _code(lambda: NetSuiteSavedSearchNormalizer(US).normalize(ALL, conn)) == "CANONICAL_DB_NOT_EMPTY"
    assert _code(lambda: run_p2p_assertions(conn, in_scope_from="11/01/2026")) == "SCOPE_DATE_NOT_ISO"
    assert _code(lambda: run_p2p_assertions(conn, in_scope_from="2026-02-30")) == "SCOPE_DATE_NOT_ISO"
    with pytest.raises(Level0Error, match="TOLERANCE_NOT_DECIMAL"):
        run_p2p_assertions(conn, in_scope_from="2026-11-01", price_tolerance_pct=0.02)
    empty = open_canonical(":memory:")
    try:
        assert _code(lambda: run_p2p_assertions(empty, in_scope_from="2026-11-01")) == "CANONICAL_DB_EMPTY"
    finally:
        empty.close()


def test_the_legacy_sap_assertions_run_over_a_normalized_export_and_fail_closed(conn: sqlite3.Connection) -> None:
    NetSuiteSavedSearchNormalizer(US).normalize(ALL, conn)
    results = run_fail_closed_sql_audit(conn, go_live_date="2026-11-01")
    adjustments = {"401:1", "402:1", "403:1"}
    assert {row[0] for row in results["ASSERTION_1_SCRAP_PROOF_FAIL_CLOSED"]} == adjustments  # no scale proof
    assert {row[0] for row in results["ASSERTION_2_BLIND_COUNT_SOD_FAIL_CLOSED"]} == adjustments  # no blind count
    assert {row[0] for row in results["ASSERTION_3_MOQ_BASELINE_FAIL_CLOSED"]} == {"101", "102", "103", "104", "105"}
