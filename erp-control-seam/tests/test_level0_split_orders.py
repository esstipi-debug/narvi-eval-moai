"""P2P_4: one purchase just over the approval threshold, cut into orders that each stay under it.

Measured on a public purchase log (BPI Challenge 2019 dry run): summing any two orders
under the threshold inside 30 days marked 36% of the vendors with two or more orders and 64% of
the orders, which is recurring buying, not splitting.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest

from erp_control_seam.adapters.level0 import p2p_assertions
from erp_control_seam.adapters.level0.canonical import open_canonical
from erp_control_seam.adapters.level0.contract import Level0Error, Level0Options, Level0Sources
from erp_control_seam.adapters.level0.netsuite import NetSuiteSavedSearchNormalizer

HEADER = "Internal ID,Document Number,Date,Name: Internal ID,Item: Internal ID,Quantity,Item Rate,Amount,Currency"
THRESHOLD = {"USD": 500_000}  # POs of 5,000.00 or more need approval
P2P_4 = "P2P_4_SPLIT_ORDERS"


@pytest.fixture()
def orders(tmp_path: Path):
    """Builds a canonical database from PO lines given as (po, vendor, MM/DD/YYYY, amount[, currency])."""
    opened: list[sqlite3.Connection] = []

    def build(*rows: tuple[str, ...]) -> sqlite3.Connection:
        lines = [
            HEADER,
            *(
                f"{po},PO-{po},{day},{vendor},901,1,{amount},{amount},{currency[0] if currency else 'USD'}"
                for po, vendor, day, amount, *currency in rows
            ),
        ]
        path = tmp_path / "po_lines.csv"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        conn = open_canonical(":memory:")
        opened.append(conn)
        NetSuiteSavedSearchNormalizer(Level0Options(date_format="MDY")).normalize(Level0Sources(po_lines=path), conn)
        return conn

    yield build
    for conn in opened:
        conn.close()


def _split(conn: sqlite3.Connection, **parameters: object) -> p2p_assertions.AssertionResult:
    parameters.setdefault("split_threshold_minor", THRESHOLD)
    return p2p_assertions.run_p2p_assertions(conn, in_scope_from="2026-11-01", **parameters)[P2P_4]


def _marked(result: p2p_assertions.AssertionResult) -> list[str]:
    return [reference for reference, reason, _ in result.rows if reason == "SPLIT_ORDER"]


def test_recurring_orders_under_the_threshold_are_not_a_split(orders) -> None:
    weekly = orders(("1", "501", "11/02/2026", "3000.00"), ("2", "501", "11/09/2026", "3000.00"),
                    ("3", "501", "11/16/2026", "3000.00"))  # fmt: skip
    result = _split(weekly)
    assert (result.status, _marked(result)) == ("CLEAN", [])
    assert _marked(_split(weekly, split_window_days=30)) == []  # one run of 9,000.00: over the ceiling, volume


def test_one_purchase_cut_in_two_on_one_day_is_a_split_and_says_what_it_added_up(orders) -> None:
    cut = orders(("1", "501", "11/02/2026", "3000.00"), ("2", "501", "11/02/2026", "3000.00"),
                 ("3", "502", "11/02/2026", "3000.00"))  # fmt: skip
    result = _split(cut)
    assert _marked(result) == ["po:1", "po:2"]
    detail = dict((reference, detail) for reference, _, detail in result.rows)["po:1"]
    assert "vendor netsuite:501" in detail and "2 POs" in detail and "600000" in detail and "1.5" in detail


def test_orders_that_together_pass_the_ceiling_are_volume_not_a_split(orders) -> None:
    busy = orders(*((str(n), "501", "11/02/2026", "3000.00") for n in range(1, 5)))  # 12,000.00 against 7,500.00
    assert _marked(_split(busy)) == []
    assert _marked(_split(busy, split_ceiling=Decimal("3"))) == ["po:1", "po:2", "po:3", "po:4"]


def test_a_split_across_days_is_seen_only_inside_the_declared_window(orders) -> None:
    two_days = orders(("1", "501", "11/02/2026", "3000.00"), ("2", "501", "11/03/2026", "3000.00"))
    assert _marked(_split(two_days)) == []
    assert _marked(_split(two_days, split_window_days=1)) == ["po:1", "po:2"]


def test_orders_chained_inside_the_window_are_one_run(orders) -> None:
    chained = orders(("1", "501", "11/02/2026", "3000.00"), ("2", "501", "11/04/2026", "3000.00"),
                     ("3", "501", "11/06/2026", "3000.00"))  # fmt: skip
    assert _marked(_split(chained, split_window_days=2)) == []  # 9,000.00 together: not two of them picked out
    assert _marked(_split(chained, split_window_days=2, split_ceiling=Decimal("2"))) == ["po:1", "po:2", "po:3"]


def test_an_earlier_small_order_does_not_hide_a_split(orders) -> None:
    hidden = orders(("1", "501", "11/01/2026", "100.00"), ("2", "501", "11/03/2026", "3000.00"),
                    ("3", "501", "11/08/2026", "3000.00"))  # fmt: skip
    assert _marked(_split(hidden, split_window_days=6)) == ["po:1", "po:2", "po:3"]


def test_a_run_that_exactly_reaches_the_threshold_is_a_split_and_one_that_reaches_the_ceiling_is_not(orders) -> None:
    edges = orders(("1", "501", "11/02/2026", "3000.00"), ("2", "501", "11/02/2026", "2000.00"),
                   ("3", "502", "11/02/2026", "3750.00"), ("4", "502", "11/02/2026", "3750.00"))  # fmt: skip
    assert _marked(_split(edges)) == ["po:1", "po:2"]  # 5,000.00 is the threshold; 7,500.00 is the ceiling


def test_an_order_before_the_scope_counts_toward_the_run_but_is_not_reported(orders) -> None:
    straddling = orders(("1", "501", "10/31/2026", "3000.00"), ("2", "501", "11/01/2026", "3000.00"))
    result = _split(straddling, split_window_days=1)
    assert (_marked(result), result.evaluated) == (["po:2"], 1)


def test_a_purchase_order_is_counted_whole_whatever_its_lines(orders) -> None:
    two_lines = orders(("1", "501", "11/02/2026", "2500.00"), ("1", "501", "11/02/2026", "1500.00"),
                       ("2", "501", "11/02/2026", "2000.00"))  # fmt: skip
    result = _split(two_lines)
    assert (_marked(result), result.evaluated) == (["po:1", "po:2"], 2)  # 4,000.00 + 2,000.00; two orders, three lines


def test_orders_in_two_currencies_are_never_one_run(orders) -> None:
    mixed = orders(("1", "501", "11/02/2026", "3000.00", "USD"), ("2", "501", "11/02/2026", "3000.00", "AUD"))
    assert _marked(_split(mixed, split_threshold_minor={"USD": 500_000, "AUD": 500_000})) == []


def test_an_order_at_the_threshold_is_never_part_of_a_split(orders) -> None:
    approved = orders(("1", "501", "11/02/2026", "5000.00"), ("2", "501", "11/02/2026", "3000.00"))
    assert _marked(_split(approved)) == []


@pytest.mark.parametrize(
    ("parameters", "code"),
    [
        ({"split_window_days": -1}, "SPLIT_WINDOW_NOT_DAYS"),
        ({"split_window_days": True}, "SPLIT_WINDOW_NOT_DAYS"),
        ({"split_window_days": 1.5}, "SPLIT_WINDOW_NOT_DAYS"),
        ({"split_ceiling": Decimal("1")}, "SPLIT_CEILING_OUT_OF_RANGE"),
        ({"split_ceiling": 1.5}, "SPLIT_CEILING_OUT_OF_RANGE"),
        ({"split_ceiling": Decimal("NaN")}, "SPLIT_CEILING_OUT_OF_RANGE"),
        ({"split_ceiling": Decimal("1000.1")}, "SPLIT_CEILING_OUT_OF_RANGE"),
        ({"split_ceiling": Decimal("1E+999999")}, "SPLIT_CEILING_OUT_OF_RANGE"),
        ({"split_ceiling": Decimal("1.0000001")}, "SPLIT_CEILING_OUT_OF_RANGE"),  # finer than a millionth
    ],
)
def test_a_window_that_is_not_days_or_a_ceiling_out_of_range_is_refused(orders, parameters, code) -> None:
    conn = orders(("1", "501", "11/02/2026", "3000.00"))
    with pytest.raises(Level0Error) as refusal:
        _split(conn, **parameters)
    assert refusal.value.code == code


def test_each_result_says_how_many_rows_in_scope_it_read(orders) -> None:
    conn = orders(("1", "501", "11/02/2026", "3000.00"), ("2", "501", "11/02/2026", "3000.00"),
                  ("3", "501", "10/15/2026", "3000.00"))  # fmt: skip
    results = p2p_assertions.run_p2p_assertions(conn, in_scope_from="2026-11-01", split_threshold_minor=THRESHOLD)
    assert results[P2P_4].evaluated == 2  # the October order is outside the scope
    assert results["P2P_6_ADJUSTMENT_WITHOUT_BACKING"].evaluated is None  # not evaluable: it read nothing


def test_a_voided_bill_is_not_among_the_rows_a_bill_assertion_read(tmp_path: Path) -> None:
    bills = tmp_path / "bill_lines.csv"
    bills.write_text(
        "Internal ID,Date,Reference No.,Name: Internal ID,Amount,Currency,Status\n"
        "201,11/02/2026,INV-1,501,100.00,USD,\n"
        "202,11/03/2026,INV-2,501,100.00,USD,Voided\n",
        encoding="utf-8",
    )
    conn = open_canonical(":memory:")
    try:
        NetSuiteSavedSearchNormalizer(Level0Options(date_format="MDY")).normalize(Level0Sources(bill_lines=bills), conn)
        assert conn.execute("SELECT status FROM l0_bill_lines ORDER BY bill_key").fetchall() == [("LIVE",), ("VOIDED",)]
        results = p2p_assertions.run_p2p_assertions(conn, in_scope_from="2026-11-01")
        assert results["P2P_1_DUPLICATE_VENDOR_INVOICE"].evaluated == 1
    finally:
        conn.close()


def test_the_summary_counts_each_reference_once_per_reason() -> None:
    repeated = p2p_assertions.AssertionResult(
        "X", "VIOLATIONS", rows=(("po:1", "R", "first"), ("po:1", "R", "again"), ("po:2", "R", "other"))
    )
    assert p2p_assertions.flag_summary({"X": repeated})["X"]["flagged"] == {"R": 2}


def test_the_summary_counts_references_by_reason_and_keeps_unreadable_rows_apart(orders) -> None:
    conn = orders(("1", "501", "11/02/2026", "3000.00"), ("2", "501", "11/02/2026", "3000.00"),
                  ("3", "502", "11/02/2026", "3000.001"))  # a tenth of a cent: the reader refuses it  # fmt: skip
    results = p2p_assertions.run_p2p_assertions(conn, in_scope_from="2026-11-01", split_threshold_minor=THRESHOLD)
    summary = p2p_assertions.flag_summary(results)
    assert summary[P2P_4] == {
        "status": "VIOLATIONS", "reason": None, "evaluated": 2, "flagged": {"SPLIT_ORDER": 2}, "unreadable": 1,
    }  # fmt: skip
    assert summary["P2P_6_ADJUSTMENT_WITHOUT_BACKING"] == {
        "status": "NOT_EVALUABLE", "reason": "NO_SOURCE:adjustment_lines", "evaluated": None, "flagged": {}, "unreadable": 0,
    }  # fmt: skip
