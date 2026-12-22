"""P2P_7 and P2P_8: an order line held to the price agreed with its vendor, and an item bought off contract.

There is no public purchase log with agreed prices (BPI 2019 carries none), so both rules are proven on
test data only: what fraction of a real log they mark is still to be measured on a client's export.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal, localcontext
from pathlib import Path

import pytest

from erp_control_seam.adapters.level0 import p2p_assertions
from erp_control_seam.adapters.level0.business_central import BusinessCentralExportNormalizer
from erp_control_seam.adapters.level0.canonical import open_canonical
from erp_control_seam.adapters.level0.contract import AGREED_PRICES_TEMPLATE, Level0Error, Level0Options
from erp_control_seam.adapters.level0.contract import Level0Sources
from erp_control_seam.adapters.level0.netsuite import NetSuiteSavedSearchNormalizer
from erp_control_seam.adapters.level0.quickbooks import QuickBooksReportNormalizer
from erp_control_seam.adapters.level0.xero import XeroBillExportNormalizer

P2P_7, P2P_8 = "P2P_7_PRICE_OVER_AGREEMENT", "P2P_8_OFF_CONTRACT_PURCHASE"
PO_HEADER = "Internal ID,Document Number,Date,Name: Internal ID,Item: Internal ID,Quantity,Item Rate,Amount,Currency"
AGREED_HEADER = "Document Number,Name: Internal ID,Item: Internal ID,Item Rate,Currency,Start Date,End Date"
TEMPLATE_HEADER = "agreement,vendor,sku,unit_price,currency,valid_from,valid_to"
YEAR = ("01/01/2026", "12/31/2026")
TWO_PERCENT = Decimal("0.02")
SALT = b"agreed-prices-level0-test-salt"


@pytest.fixture()
def seam(tmp_path: Path):
    """Runs the P2P assertions over NetSuite exports given as rows.

    Order lines are (po, vendor, MM/DD/YYYY, item, unit price[, currency]); agreed prices are
    (agreement, vendor, item, unit price, currency, start, end), a blank date written as "".
    `tolerance=None` leaves the agreed-price tolerance out of the call, as a caller would.
    """
    opened: list[sqlite3.Connection] = []

    def run(orders, agreements=None, *, tolerance=TWO_PERCENT, header=AGREED_HEADER):
        po_path = tmp_path / "po_lines.csv"
        po_path.write_text("\n".join([PO_HEADER, *(_po_row(*order) for order in orders)]) + "\n", encoding="utf-8")
        agreed_path = None
        if agreements is not None:
            agreed_path = tmp_path / "agreed_prices.csv"
            rows = [header, *(",".join(agreement) for agreement in agreements)]
            agreed_path.write_text("\n".join(rows) + "\n", encoding="utf-8")
        conn = open_canonical(":memory:")
        opened.append(conn)
        NetSuiteSavedSearchNormalizer(Level0Options(date_format="MDY")).normalize(
            Level0Sources(po_lines=po_path, agreed_prices=agreed_path), conn
        )
        declared = {} if tolerance is None else {"agreed_price_tolerance_pct": tolerance}
        return p2p_assertions.run_p2p_assertions(conn, in_scope_from="2026-11-01", **declared)

    yield run
    for conn in opened:
        conn.close()


def _po_row(po: str, vendor: str, day: str, item: str, price: str, currency: str = "USD") -> str:
    return f"{po},PO-{po},{day},{vendor},{item},1,{price},1.00,{currency}"  # the amount plays no part here


def _marks(result: p2p_assertions.AssertionResult) -> list[tuple[str, str]]:
    return [(reference, reason) for reference, reason, _ in result.rows]


def _detail(result: p2p_assertions.AssertionResult, reference: str) -> str:
    return next(detail for marked, _, detail in result.rows if marked == reference)


def test_an_order_line_above_its_agreed_price_is_marked_and_says_against_what(seam) -> None:
    results = seam(
        [
            ("101", "501", "11/02/2026", "901", "10.20"),  # exactly 2 % above: inside the tolerance
            ("102", "501", "11/03/2026", "901", "10.21"),
            ("103", "501", "11/04/2026", "901", "9.50"),  # below the agreed price: the rule looks only up
        ],
        [("PC-7", "501", "901", "10.00", "USD", *YEAR)],
    )
    assert _marks(results[P2P_7]) == [("po:102 line:1", "PRICE_OVER_AGREEMENT")]
    detail = _detail(results[P2P_7], "po:102 line:1")
    assert "10.210000 USD" in detail and "10.000000 USD" in detail and "'PC-7'" in detail and "0.02" in detail
    assert (results[P2P_7].status, results[P2P_7].evaluated) == ("VIOLATIONS", 3)
    assert results[P2P_8].status == "CLEAN"  # the vendor holds the agreement: on contract


def test_the_tolerance_has_no_default_and_without_it_p2p_7_says_so(seam) -> None:
    results = seam([("101", "501", "11/02/2026", "901", "12.00")], [("PC-7", "501", "901", "10.00", "USD", *YEAR)],
                   tolerance=None)  # fmt: skip
    p2p_7 = results[P2P_7]
    assert (p2p_7.status, p2p_7.reason, p2p_7.rows, p2p_7.evaluated) == ("NOT_EVALUABLE", "NO_PRICE_TOLERANCE", (), None)
    assert results[P2P_8].status == "CLEAN"  # off-contract buying needs no tolerance


def test_with_a_zero_tolerance_a_millionth_over_is_marked(seam) -> None:
    order = [("101", "501", "11/02/2026", "901", "10.00")]
    over = seam(order, [("PC-7", "501", "901", "9.999999", "USD", *YEAR)], tolerance=Decimal("0"))
    under = seam(order, [("PC-7", "501", "901", "10.000001", "USD", *YEAR)], tolerance=Decimal("0"))
    assert (_marks(over[P2P_7]), _marks(under[P2P_7])) == ([("po:101 line:1", "PRICE_OVER_AGREEMENT")], [])


def test_the_limit_is_computed_exactly_to_the_millionth(seam) -> None:
    results = seam(
        [("101", "501", "11/02/2026", "901", "10.00001"), ("102", "501", "11/02/2026", "901", "10.000011")],
        [("PC-7", "501", "901", "10.00", "USD", *YEAR)],
        tolerance=Decimal("0.000001"),  # 10.00 plus a millionth of it is exactly 10.00001
    )
    assert _marks(results[P2P_7]) == [("po:102 line:1", "PRICE_OVER_AGREEMENT")]
    same = seam([("101", "501", "11/02/2026", "901", "10.21")], [("PC-7", "501", "901", "10.00", "USD", *YEAR)],
                tolerance=Decimal("0.0200000"))  # trailing zeros are the same 2 %  # fmt: skip
    assert _marks(same[P2P_7]) == [("po:101 line:1", "PRICE_OVER_AGREEMENT")]


def test_two_agreements_in_force_mark_the_line_and_neither_is_chosen(seam) -> None:
    results = seam(
        [
            ("101", "501", "11/02/2026", "901", "11.00"),  # 10.00 and 12.00 both in force: neither is picked
            ("102", "501", "11/02/2026", "902", "20.00"),  # the same agreement exported twice is two rows
            ("103", "501", "11/02/2026", "903", "5.00"),  # one in USD and one in AUD are still two
        ],
        [
            ("PC-7", "501", "901", "10.00", "USD", *YEAR), ("PC-8", "501", "901", "12.00", "USD", "11/01/2026", ""),
            ("PC-9", "501", "902", "20.00", "USD", *YEAR), ("PC-9", "501", "902", "20.00", "USD", *YEAR),
            ("PC-10", "501", "903", "5.00", "USD", *YEAR), ("PC-11", "501", "903", "7.00", "AUD", *YEAR),
        ],
    )  # fmt: skip
    assert _marks(results[P2P_7]) == [
        ("po:101 line:1", "AMBIGUOUS_AGREEMENT"),
        ("po:102 line:1", "AMBIGUOUS_AGREEMENT"),
        ("po:103 line:1", "AMBIGUOUS_AGREEMENT"),
    ]
    detail = _detail(results[P2P_7], "po:101 line:1")
    assert "'PC-7'" in detail and "'PC-8'" in detail and "2 agreements" in detail
    assert results[P2P_8].status == "CLEAN"  # an ambiguous agreement is still an agreement with this vendor


def test_agreements_that_follow_one_another_price_each_order_by_its_own_date(seam) -> None:
    results = seam(
        [("101", "501", "11/15/2026", "901", "10.50"), ("102", "501", "11/16/2026", "901", "10.50")],
        [
            ("PC-7", "501", "901", "10.00", "USD", "01/01/2026", "11/15/2026"),  # its last day counts
            ("PC-8", "501", "901", "11.00", "USD", "11/16/2026", "12/31/2026"),  # and so does this one's first
        ],
    )
    assert _marks(results[P2P_7]) == [("po:101 line:1", "PRICE_OVER_AGREEMENT")]


def test_an_agreement_in_another_currency_cannot_price_the_line_and_says_so(seam) -> None:
    results = seam([("101", "501", "11/02/2026", "901", "10.00")], [("PC-7", "501", "901", "15.00", "AUD", *YEAR)])
    assert _marks(results[P2P_7]) == [("po:101 line:1", "AGREEMENT_IN_OTHER_CURRENCY")]
    detail = _detail(results[P2P_7], "po:101 line:1")
    assert "ordered in USD" in detail and "agreed in AUD" in detail


def test_an_expired_agreement_prices_nothing_and_a_blank_date_is_open_on_its_side(seam) -> None:
    results = seam(
        [
            ("101", "501", "11/02/2026", "901", "99.00"),  # its agreement ended in October
            ("102", "501", "11/02/2026", "902", "25.00"),  # no end date: still in force
            ("103", "501", "11/02/2026", "903", "25.00"),  # no start date: in force since the first day
        ],
        [
            ("PC-1", "501", "901", "10.00", "USD", "01/01/2026", "10/31/2026"),
            ("PC-2", "501", "902", "20.00", "USD", "01/01/2026", ""),
            ("PC-3", "501", "903", "20.00", "USD", "", "12/31/2026"),
        ],
    )
    assert _marks(results[P2P_7]) == [("po:102 line:1", "PRICE_OVER_AGREEMENT"), ("po:103 line:1", "PRICE_OVER_AGREEMENT")]


def test_buying_an_item_under_contract_from_another_vendor_is_off_contract(seam) -> None:
    results = seam(
        [
            ("101", "502", "11/02/2026", "901", "9.00"),  # 501 holds the agreement for 901; 502 has none
            ("102", "501", "11/02/2026", "901", "10.00"),  # the holder itself: on contract
            ("103", "502", "11/02/2026", "902", "9.00"),  # nobody holds one for 902: nothing to be off
            ("104", "503", "11/02/2026", "904", "9.00"),  # 503's own agreement for 904 ended; 501's is in force
        ],
        [
            ("PC-7", "501", "901", "10.00", "USD", *YEAR),
            ("PC-8", "503", "904", "9.00", "USD", "01/01/2026", "10/31/2026"),
            ("PC-9", "501", "904", "8.00", "USD", *YEAR),
        ],
    )
    p2p_8 = results[P2P_8]
    assert _marks(p2p_8) == [("po:101 line:1", "OFF_CONTRACT"), ("po:104 line:1", "OFF_CONTRACT")]
    detail = _detail(p2p_8, "po:101 line:1")
    assert "with vendor netsuite:501" in detail and "none with vendor netsuite:502" in detail
    assert p2p_8.evaluated == 3  # the lines for an item under contract: 103's item has none
    assert p2p_assertions.flag_summary(results)[P2P_8]["flagged"] == {"OFF_CONTRACT": 2}
    # only 102 is held to an agreement of its own vendor; 101 and 104 have none to be held to
    assert (results[P2P_7].status, results[P2P_7].evaluated) == ("CLEAN", 1)


def test_each_rule_counts_the_lines_under_an_agreement_not_every_line(seam) -> None:
    results = seam(
        [
            ("101", "501", "11/02/2026", "901", "10.00"),
            ("102", "501", "11/02/2026", "902", "10.00"),  # a spot buy: no agreement names 902
            ("103", "501", "11/02/2026", "903", "10.00"),
        ],
        [("PC-7", "501", "901", "10.00", "USD", *YEAR)],
    )
    assert [(results[name].status, results[name].evaluated) for name in (P2P_7, P2P_8)] == [("CLEAN", 1), ("CLEAN", 1)]


def test_keys_written_otherwise_join_nothing_and_never_read_as_clean(seam) -> None:
    other_case = seam([("101", "501", "11/02/2026", "ab-100", "12.00")], [("PC-7", "501", "AB-100", "10.00", "USD", *YEAR)])
    assert [(other_case[name].status, other_case[name].reason) for name in (P2P_7, P2P_8)] == [
        ("NOT_EVALUABLE", "NO_LINE_UNDER_AGREEMENT"),
        ("NOT_EVALUABLE", "NO_ITEM_UNDER_AGREEMENT"),
    ]
    other_vendor_key = seam([("101", "501", "11/02/2026", "901", "12.00")], [("PC-7", "V-501", "901", "10.00", "USD", *YEAR)])
    assert other_vendor_key[P2P_7].reason == "NO_LINE_UNDER_AGREEMENT"
    assert _marks(other_vendor_key[P2P_8]) == [("po:101 line:1", "OFF_CONTRACT")]  # loud, not quiet


def test_an_agreed_price_of_zero_takes_only_zero_and_a_negative_one_is_refused(seam) -> None:
    results = seam(
        [("101", "501", "11/02/2026", "901", "0.00"), ("102", "501", "11/02/2026", "901", "1.00")],
        [("PC-7", "501", "901", "0.00", "USD", *YEAR), ("PC-8", "501", "902", "-1.00", "USD", *YEAR)],
    )
    assert _marks(results[P2P_7]) == [
        ("po:102 line:1", "PRICE_OVER_AGREEMENT"),
        ("agreed_prices.csv:3", "UNREADABLE_ROW:NOT_POSITIVE"),
    ]


def test_the_tolerance_is_checked_exactly_whatever_the_callers_decimal_context(seam) -> None:
    order, agreement = [("101", "501", "11/02/2026", "901", "11.30")], [("PC-7", "501", "901", "10.00", "USD", *YEAR)]
    with localcontext() as narrow:
        narrow.prec = 2  # a caller's own context must neither round the limit nor break the check
        results = seam(order, agreement, tolerance=Decimal("0.123456"))
        with pytest.raises(Level0Error) as refusal:
            seam(order, agreement, tolerance=Decimal("0.1234567"))
    assert _marks(results[P2P_7]) == [("po:101 line:1", "PRICE_OVER_AGREEMENT")]  # 11.30 > 11.23456
    assert refusal.value.code == "TOLERANCE_OUT_OF_RANGE"


def test_without_the_agreed_price_export_both_are_not_evaluable_never_clean(seam) -> None:
    results = seam([("101", "501", "11/02/2026", "901", "10.00")])
    both = {name: (results[name].status, results[name].reason) for name in (P2P_7, P2P_8)}
    assert both == dict.fromkeys((P2P_7, P2P_8), ("NOT_EVALUABLE", "NO_SOURCE:agreed_prices"))


def test_an_agreed_price_export_with_no_row_compared_nothing_and_is_not_clean(seam) -> None:
    results = seam([("101", "501", "11/02/2026", "901", "10.00")], [])  # the header and nothing else
    both = {name: (results[name].status, results[name].reason) for name in (P2P_7, P2P_8)}
    assert both == dict.fromkeys((P2P_7, P2P_8), ("NOT_EVALUABLE", "NO_AGREED_PRICES"))


def test_agreed_prices_without_the_orders_are_not_evaluable(tmp_path: Path) -> None:
    prices = tmp_path / "agreed_prices.csv"
    prices.write_text(f"{AGREED_HEADER}\nPC-7,501,901,10.00,USD,01/01/2026,12/31/2026\n", encoding="utf-8")
    conn = open_canonical(":memory:")
    try:
        NetSuiteSavedSearchNormalizer(Level0Options(date_format="MDY")).normalize(Level0Sources(agreed_prices=prices), conn)
        results = p2p_assertions.run_p2p_assertions(conn, in_scope_from="2026-11-01", agreed_price_tolerance_pct=TWO_PERCENT)
        assert [results[name].reason for name in (P2P_7, P2P_8)] == ["NO_SOURCE:po_lines", "NO_SOURCE:po_lines"]
    finally:
        conn.close()


def test_an_export_without_its_validity_columns_is_not_evaluable(seam) -> None:
    results = seam(
        [("101", "501", "11/02/2026", "901", "12.00")],
        [("PC-7", "501", "901", "10.00", "USD", "01/01/2026")],
        header="Document Number,Name: Internal ID,Item: Internal ID,Item Rate,Currency,Start Date",
    )
    for name in (P2P_7, P2P_8):  # with no End Date column, a price is not known to be in force: not open
        assert (results[name].status, results[name].reason) == ("NOT_EVALUABLE", "NO_COLUMN:agreed_prices.valid_to")


def test_an_unreadable_agreed_price_is_a_violation_of_both_rules(seam) -> None:
    results = seam([("101", "501", "11/02/2026", "901", "10.00")],
                   [("PC-7", "501", "901", "10.0000001", "USD", *YEAR)])  # seven decimals: refused, not rounded  # fmt: skip
    for name in (P2P_7, P2P_8):
        marks = [("agreed_prices.csv:2", "UNREADABLE_ROW:PRICE_PRECISION_EXCEEDED")]
        assert (results[name].status, _marks(results[name])) == ("VIOLATIONS", marks)


def test_an_agreement_that_ends_before_it_starts_is_refused_as_unreadable(seam) -> None:
    results = seam([("101", "501", "11/02/2026", "901", "10.00")],
                   [("PC-7", "501", "901", "10.00", "USD", "12/31/2026", "01/01/2026")])  # fmt: skip
    assert _marks(results[P2P_7]) == [("agreed_prices.csv:2", "UNREADABLE_ROW:VALIDITY_ENDS_BEFORE_START")]
    assert _detail(results[P2P_7], "agreed_prices.csv:2").startswith("valid_to:")


def test_each_agreed_price_stands_alone_whatever_else_its_agreement_holds(seam) -> None:
    results = seam(
        [("101", "501", "11/02/2026", "901", "12.00"), ("102", "501", "11/02/2026", "902", "30.00")],
        [
            ("PC-7", "501", "901", "10.00", "USD", *YEAR),
            ("PC-7", "501", "903", "ten", "USD", *YEAR),  # one unreadable price does not void the others
            ("PC-7", "501", "902", "20.00", "AUD", *YEAR),  # nor does a line in another currency
        ],
    )
    assert _marks(results[P2P_7]) == [
        ("po:101 line:1", "PRICE_OVER_AGREEMENT"),
        ("po:102 line:1", "AGREEMENT_IN_OTHER_CURRENCY"),
        ("agreed_prices.csv:3", "UNREADABLE_ROW:NUMBER_UNREADABLE"),
    ]


def test_an_order_before_the_scope_is_not_reported_and_order_lines_are_what_is_counted(seam) -> None:
    results = seam(
        [
            ("101", "501", "10/30/2026", "901", "12.00"),
            ("102", "501", "11/02/2026", "901", "12.00"),
            ("102", "501", "11/02/2026", "902", "12.00"),
        ],
        [("PC-7", "501", "901", "10.00", "USD", *YEAR), ("PC-7", "501", "902", "10.00", "USD", *YEAR)],
    )
    assert _marks(results[P2P_7]) == [("po:102 line:1", "PRICE_OVER_AGREEMENT"), ("po:102 line:2", "PRICE_OVER_AGREEMENT")]
    assert results[P2P_7].evaluated == results[P2P_8].evaluated == 2  # order lines in scope, not agreements


@pytest.mark.parametrize("tolerance", [Decimal("-0.01"), 0.02, Decimal("NaN"), Decimal("Infinity")])
def test_a_tolerance_that_is_not_a_decimal_at_or_above_zero_is_refused(seam, tolerance) -> None:
    with pytest.raises(Level0Error) as refusal:
        seam([("101", "501", "11/02/2026", "901", "10.00")], [("PC-7", "501", "901", "10.00", "USD", *YEAR)],
             tolerance=tolerance)  # fmt: skip
    assert refusal.value.code == "TOLERANCE_NOT_DECIMAL"


@pytest.mark.parametrize("tolerance", [Decimal("2"), Decimal("1"), Decimal("0.0000001")])
def test_a_tolerance_that_can_only_be_a_slip_is_refused(seam, tolerance) -> None:
    with pytest.raises(Level0Error) as refusal:  # 2 is 200 %, not 2 %; finer than a millionth is noise
        seam([("101", "501", "11/02/2026", "901", "10.00")], [("PC-7", "501", "901", "10.00", "USD", *YEAR)],
             tolerance=tolerance)  # fmt: skip
    assert refusal.value.code == "TOLERANCE_OUT_OF_RANGE"


def test_the_canonical_table_refuses_a_float_and_a_validity_that_ends_before_it_starts() -> None:
    conn = open_canonical(":memory:")
    try:
        insert = (
            "INSERT INTO l0_agreed_prices (vendor_key, sku, unit_price_e6, currency, valid_from, valid_to, source, "
            "source_row) VALUES ('netsuite:501', '901', ?, 'USD', ?, ?, 'agreed_prices.csv', ?)"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, (10.5, None, None, 2))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, (10_000_000, "2026-12-31", "2026-01-01", 3))
    finally:
        conn.close()


def test_business_central_reads_its_purchase_price_list_lines(tmp_path: Path) -> None:
    orders = tmp_path / "po_lines.csv"
    orders.write_text(
        "Document No.,Buy-from Vendor No.,No.,Quantity,Direct Unit Cost,Line Amount,Currency Code,Order Date\n"
        "PO-1001,V10000,1896-S,10,10.50,105.00,,02/11/2026\n"  # a blank Currency Code: the company's own
        "PO-1002,V20000,1896-S,10,9.00,90.00,,02/11/2026\n",
        encoding="utf-8",
    )
    prices = tmp_path / "agreed_prices.csv"
    prices.write_text(
        "Price List Code,Assign-to No.,Product No.,Direct Unit Cost,Currency Code,Starting Date,Ending Date\n"
        "P00001,V10000,1896-S,10.00,,01/11/2026,\n",
        encoding="utf-8",
    )
    conn = open_canonical(":memory:")
    try:
        options = Level0Options(date_format="DMY", home_currency="GBP")
        BusinessCentralExportNormalizer(options).normalize(Level0Sources(po_lines=orders, agreed_prices=prices), conn)
        stored = conn.execute(
            "SELECT agreement_key, vendor_key, sku, unit_price_e6, currency, valid_from, valid_to FROM l0_agreed_prices"
        ).fetchall()
        assert stored == [("P00001", "business_central:V10000", "1896-S", 10_000_000, "GBP", "2026-11-01", None)]
        results = p2p_assertions.run_p2p_assertions(conn, in_scope_from="2026-11-01", agreed_price_tolerance_pct=TWO_PERCENT)
        assert _marks(results[P2P_7]) == [("po:PO-1001 line:1", "PRICE_OVER_AGREEMENT")]
        assert _marks(results[P2P_8]) == [("po:PO-1002 line:1", "OFF_CONTRACT")]
    finally:
        conn.close()


def test_quickbooks_reads_the_template_and_keys_vendor_names_as_its_orders_do(tmp_path: Path) -> None:
    assert QuickBooksReportNormalizer.DEFAULT_COLUMNS["agreed_prices"] == AGREED_PRICES_TEMPLATE
    orders = tmp_path / "po_lines.csv"
    orders.write_text(
        "Date,Num,Vendor,Product/Service,Qty,Rate,Amount,Currency\n11/02/2026,1001,Acme Supply Co,Widget A,10,10.00,100.00,USD\n",
        encoding="utf-8",
    )
    prices = tmp_path / "agreed_prices.csv"
    prices.write_text(
        f"{TEMPLATE_HEADER}\nC-9,ACME  supply co,Widget A,9.00,USD,01/01/2026,\n",  # the same name, typed otherwise
        encoding="utf-8",
    )
    names = Level0Options(date_format="MDY", vendor_column_holds="name", vendor_salt=SALT, person_column_holds="name")
    conn = open_canonical(":memory:")
    try:
        QuickBooksReportNormalizer(names).normalize(Level0Sources(po_lines=orders, agreed_prices=prices), conn)
        agreed = conn.execute("SELECT vendor_key FROM l0_agreed_prices").fetchone()[0]
        ordered = conn.execute("SELECT vendor_key FROM l0_po_lines").fetchone()[0]
        assert agreed == ordered and agreed.startswith("h:")
        stored = " ".join(str(cell) for row in conn.execute("SELECT * FROM l0_agreed_prices") for cell in row)
        assert "acme" not in stored.casefold()  # the name itself is never stored
        results = p2p_assertions.run_p2p_assertions(conn, in_scope_from="2026-11-01", agreed_price_tolerance_pct=TWO_PERCENT)
        assert _marks(results[P2P_7]) == [("po:1001 line:1", "PRICE_OVER_AGREEMENT")]
        assert "acme" not in _detail(results[P2P_7], "po:1001 line:1").casefold()
    finally:
        conn.close()


def test_quickbooks_will_not_keep_vendor_names_from_the_template_in_clear(tmp_path: Path) -> None:
    prices = tmp_path / "agreed_prices.csv"
    prices.write_text(f"{TEMPLATE_HEADER}\nC-9,Acme Supply Co,Widget A,9.00,USD,01/01/2026,\n", encoding="utf-8")
    ids = {"po_lines": {"vendor_key": "Vendor ID"}, "bill_lines": {"vendor_key": "Vendor ID"}}
    keyed_by_id = QuickBooksReportNormalizer(
        Level0Options(date_format="MDY", person_column_holds="name", vendor_salt=SALT, column_overrides=ids)
    )  # the reports are keyed by id; the template's vendor column is not said to be
    conn = open_canonical(":memory:")
    try:
        with pytest.raises(Level0Error) as refusal:
            keyed_by_id.normalize(Level0Sources(agreed_prices=prices), conn)
        assert refusal.value.code == "VENDOR_NAMES_IN_EXPORT" and "agreed_prices" in refusal.value.detail
        assert conn.execute("SELECT COUNT(*) FROM l0_agreed_prices").fetchone() == (0,)  # nothing was read
    finally:
        conn.close()


def test_xero_keeps_no_agreed_prices_and_has_no_orders_to_hold_to_them(tmp_path: Path) -> None:
    prices = tmp_path / "agreed_prices.csv"
    prices.write_text(f"{TEMPLATE_HEADER}\n", encoding="utf-8")
    options = Level0Options(date_format="DMY", vendor_column_holds="name", vendor_salt=SALT)
    conn = open_canonical(":memory:")
    try:
        with pytest.raises(Level0Error) as refusal:
            XeroBillExportNormalizer(options).normalize(Level0Sources(agreed_prices=prices), conn)
        assert refusal.value.code == "NOT_A_XERO_EXPORT"
    finally:
        conn.close()
