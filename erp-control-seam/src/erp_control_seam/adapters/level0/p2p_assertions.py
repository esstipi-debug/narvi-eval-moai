"""Level-0 Procure-to-Pay assertions over the canonical schema.

Each one answers VIOLATIONS, CLEAN or NOT_EVALUABLE, never an empty list that could mean either.
NOT_EVALUABLE says which export, or which column of it, was missing: an ERP with no goods-receipt
document cannot show a bill above what was received, a bill export with no PO column cannot show a
price above its PO's, and silence would read as "no such bill".

  P2P_1_DUPLICATE_VENDOR_INVOICE   two live bills from one vendor with the same invoice number, or
                                   the same once punctuation and leading zeros are removed; and a
                                   bill whose lines repeat one another exactly, which is what two
                                   identical bills look like where an export names no bill id (a bill
                                   that truly lists one item twice reads the same: a person tells)
  P2P_2_BILLED_OVER_RECEIVED       billed quantity per PO and item above what was received; a bill
                                   line with an item and no PO is outside the three-way match
  P2P_3_PRICE_OVER_TOLERANCE       a bill line's unit price beyond the tolerance of its PO line's;
                                   an item line with no PO has no price to be held to
  P2P_4_SPLIT_ORDERS               one purchase just over the approval threshold, cut up: POs to one
                                   vendor, each below the threshold and dated within a declared number
                                   of days of the one before, that together reach it and stay under a
                                   declared ceiling (more than that is recurring volume, not a split)
  P2P_5_RECEIPT_WITHOUT_BACKING    a receipt with no PO, on a PO or item that does not exist, or
                                   above what was ordered
  P2P_6_ADJUSTMENT_WITHOUT_BACKING an inventory adjustment with no reason or no one who posted it
  P2P_7_PRICE_OVER_AGREEMENT       a PO line priced above the agreement in force on the PO's date for
                                   its vendor and item, beyond a tolerance the caller declares (there
                                   is no default); two agreements in force mark the line instead of
                                   one being chosen, and one in another currency marks it too
  P2P_8_OFF_CONTRACT_PURCHASE      a PO line for an item another vendor has an agreement in force for,
                                   bought from a vendor with none
  P2P_9_APPROVAL_LATENCY           an approval-queue or handoff-wait workflow step exceeding a
                                   caller-declared latency ceiling (requires declared step_class and
                                   calendar columns; contractual terms and system pauses are excluded)

An agreed price is in force from its first day to its last, both included; a blank one is open on
that side. Without the agreed-price export, without either validity column, with no row in the
export at all, or with no order line in scope that meets an agreement, P2P_7 and P2P_8 are
NOT_EVALUABLE: a price nobody knows to be in force is no reference, and nothing compared is not clean.

Every rejected row of an export an assertion reads is one of its violations (UNREADABLE_ROW): a
row nobody could read cannot be shown clean. Sets are found in SQL; arithmetic is done in Python on
integers and Decimals, because SQLite turns an overflowing integer product into a float without
saying so (its SUM, used here, refuses to overflow).

A status alone cannot tell one unreadable row from a thousand findings. Each result carries how
much it had in front of it (`evaluated`): the accepted in-scope rows of its first export (of bills,
the live ones), or purchase orders for P2P_4, whose unit is the order. `flag_summary` counts what was
marked per reason, with the unreadable rows apart. `evaluated` is what was read, not what could be
checked: a bill line with no PO is read by P2P_3 and has no price to be held to. P2P_7 and P2P_8
are the exception: they count the order lines that met an agreement (held by their own vendor, for
P2P_7; for their item, by anyone, for P2P_8), the share of buying under contract. A line no
agreement names is not marked, so counting it would make a run where nothing joined read as a
thousand clean lines; when no line meets one, they answer NOT_EVALUABLE.
"""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Context, Decimal

from .contract import (
    ADJUSTMENT_LINES,
    AGREED_PRICES,
    APPROVAL_STEPS,
    BILL_LINES,
    PO_LINES,
    RECEIPT_LINES,
    STEP_CLASS_APPROVAL_QUEUE,
    STEP_CLASS_HANDOFF_WAIT,
    Level0Error,
)

VIOLATIONS, CLEAN, NOT_EVALUABLE = "VIOLATIONS", "CLEAN", "NOT_EVALUABLE"
_EXACT = Context(prec=100)  # tolerances times quantities, without the default 28-digit rounding
_MISSING_COLUMN = {"QUANTITY_MISSING": "qty_e4", "PRICE_MISSING": "unit_price_e6"}  # fixed SQL column names
_ISO_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_DATE_COLUMN = {  # fixed SQL column names: the day each export's rows are scoped by
    PO_LINES: "created_date",
    RECEIPT_LINES: "received_date",
    BILL_LINES: "bill_date",
    ADJUSTMENT_LINES: "adjusted_date",
}
_UNREADABLE = "UNREADABLE_ROW"
MAX_SPLIT_CEILING, SPLIT_CEILING_DECIMALS = 1000, 6  # beyond these a ceiling is a typing slip, not a judgment
_VALIDITY = ("valid_from", "valid_to")  # both must be in the export: a blank cell is open, a missing column unknown
AGREED_TOLERANCE_DECIMALS = 6  # a tolerance finer than a millionth, or of 100 % or more, is a slip, not a judgment
_LATENCY_CONTRACT_COLUMNS = ("step_class", "calendar")
_PREVENTABLE_STEP_CLASSES = (STEP_CLASS_APPROVAL_QUEUE, STEP_CLASS_HANDOFF_WAIT)
MAX_LATENCY_THRESHOLD_HOURS, LATENCY_THRESHOLD_DECIMALS = 8760, 4
_ORDER_LINES_IN_SCOPE = (
    "SELECT po_key, line_no, vendor_key, sku, unit_price_e6, currency, created_date FROM l0_po_lines "
    "WHERE created_date >= ? ORDER BY po_key, line_no"
)


@dataclass(frozen=True)
class AssertionResult:
    """`rows` are (reference, reason, detail); `evaluated` is how many in-scope rows of its first export it read."""

    name: str
    status: str
    rows: tuple[tuple[str, str, str], ...] = ()
    reason: str | None = None
    evaluated: int | None = None  # None when it could not be evaluated: it read nothing


def _require_iso_day(text: str) -> str:
    if not isinstance(text, str) or not _ISO_DAY.fullmatch(text):
        raise Level0Error("SCOPE_DATE_NOT_ISO", f"in_scope_from must be YYYY-MM-DD, got {text!r}.")
    try:
        date.fromisoformat(text)
    except ValueError as impossible:
        raise Level0Error("SCOPE_DATE_NOT_ISO", f"in_scope_from must be a real day, got {text!r}.") from impossible
    return text


def _qty(qty_e4: int) -> str:
    return format(Decimal(qty_e4).scaleb(-4), "f")


def _price(price_e6: int) -> str:
    return format(Decimal(price_e6).scaleb(-6), "f")


@dataclass(frozen=True)
class _Run:
    conn: sqlite3.Connection
    scope: str
    provided: frozenset[str]
    columns: Mapping[str, frozenset[str]]  # the fields each provided export carried

    def unreadable(self, *kinds: str) -> list[tuple[str, str, str]]:
        marks = ",".join("?" for _ in kinds)
        rows = self.conn.execute(
            f"SELECT source, source_row, column_name, code, detail FROM l0_rejections WHERE kind IN ({marks}) "  # noqa: S608
            "ORDER BY source, source_row, id",
            kinds,
        ).fetchall()
        return [
            (f"{source}:{line}", f"{_UNREADABLE}:{code}", f"{column}: {detail}")
            for source, line, column, code, detail in rows
        ]

    def in_scope(self, kind: str) -> int:
        """Accepted rows of one export dated inside the scope; of bills, the live ones: a voided bill is not read."""
        live = " AND status = 'LIVE'" if kind == BILL_LINES else ""
        count = self.conn.execute(
            f"SELECT COUNT(*) FROM l0_{kind} WHERE {_DATE_COLUMN[kind]} >= ?{live}",  # noqa: S608  (fixed names)
            (self.scope,),
        ).fetchone()[0]
        return int(count)

    def result(
        self, name: str, needs: tuple[str, ...], rows: list[tuple[str, str, str]], evaluated: int | None = None
    ) -> AssertionResult:
        """`evaluated` is the assertion's own count when its unit is not a row of its first export."""
        every = rows + self.unreadable(*needs)  # a row nobody could read is a violation, never a clean pass
        read = self.in_scope(needs[0]) if evaluated is None else evaluated
        return AssertionResult(name, VIOLATIONS if every else CLEAN, tuple(every), evaluated=read)

    def lines_missing(self, reason: str) -> list[tuple[str, str, str]]:
        """Live bill item lines on a PO that carry no quantity or no price: they cannot be checked, so they fail."""
        column = _MISSING_COLUMN[reason]
        rows = self.conn.execute(
            f"SELECT bill_key, line_no FROM l0_bill_lines WHERE status = 'LIVE' AND sku IS NOT NULL "  # noqa: S608
            f"AND po_key IS NOT NULL AND {column} IS NULL AND bill_date >= ? ORDER BY bill_key, line_no",
            (self.scope,),
        ).fetchall()
        return [(f"bill:{key} line:{line}", reason, f"an item line on a PO with no {column}") for key, line in rows]

    def missing(
        self, name: str, needs: tuple[str, ...], fields: Mapping[str, tuple[str, ...]] | None = None
    ) -> AssertionResult | None:
        """NOT_EVALUABLE when an export it needs was not provided, or was provided without a field it needs."""
        absent = [kind for kind in needs if kind not in self.provided]
        if absent:
            return AssertionResult(name, NOT_EVALUABLE, reason=f"NO_SOURCE:{','.join(absent)}")
        lacking = [
            f"{kind}.{field}"
            for kind, wanted in (fields or {}).items()
            for field in wanted
            if field not in self.columns.get(kind, frozenset())
        ]
        return AssertionResult(name, NOT_EVALUABLE, reason=f"NO_COLUMN:{','.join(lacking)}") if lacking else None


def _normalized_number(number: str) -> str:
    return re.sub(r"[^0-9A-Z]", "", number.upper()).lstrip("0") or "0"


def _duplicates(run: _Run) -> AssertionResult:
    name, needs = "P2P_1_DUPLICATE_VENDOR_INVOICE", (BILL_LINES,)
    if (absent := run.missing(name, needs)) is not None:
        return absent
    groups: dict[tuple[str, str], list[tuple[str, str, str]]] = defaultdict(list)
    for bill_key, vendor, number, day in run.conn.execute(
        "SELECT bill_key, vendor_key, bill_number, MIN(bill_date) FROM l0_bill_lines WHERE status = 'LIVE' "
        "GROUP BY bill_key, vendor_key, bill_number ORDER BY bill_key"
    ):
        groups[(vendor, _normalized_number(number))].append((bill_key, number, day))
    rows = []
    for (vendor, _), members in sorted(groups.items()):
        if len(members) < 2 or all(day < run.scope for _, _, day in members):
            continue
        exact = len({number.strip().casefold() for _, number, _ in members}) == 1
        reason = "DUPLICATE" if exact else "NEAR_DUPLICATE"
        others = ", ".join(key for key, _, _ in members)
        rows += [
            (f"bill:{key}", reason, f"vendor {vendor}, invoice {number!r}; bills {others}")
            for key, number, _ in members
        ]
    return run.result(name, needs, rows + _repeated_lines(run))


def _repeated_lines(run: _Run) -> list[tuple[str, str, str]]:
    """A live bill holding the same line twice: two identical bills read as one where the key cannot tell them apart."""
    rows = run.conn.execute(
        "SELECT bill_key, COUNT(*) FROM l0_bill_lines WHERE status = 'LIVE' AND bill_date >= ? "
        "GROUP BY bill_key, sku, qty_e4, unit_price_e6, amount_minor HAVING COUNT(*) > 1 ORDER BY bill_key",
        (run.scope,),
    ).fetchall()
    seen = dict.fromkeys(key for key, _ in rows)
    return [
        (f"bill:{key}", "REPEATED_LINES", "the same line more than once: one bill entered twice, or two read as one")
        for key in seen
    ]


def _billed_over_received(run: _Run) -> AssertionResult:
    name, needs = "P2P_2_BILLED_OVER_RECEIVED", (BILL_LINES, RECEIPT_LINES)
    fields = {BILL_LINES: ("po_key", "sku", "qty_e4"), RECEIPT_LINES: ("po_key",)}
    if (absent := run.missing(name, needs, fields)) is not None:
        return absent
    received = {
        (po, sku): int(qty)
        for po, sku, qty in run.conn.execute(
            "SELECT po_key, sku, SUM(qty_e4) FROM l0_receipt_lines WHERE po_key IS NOT NULL GROUP BY po_key, sku"
        )
    }
    rows = []
    for po, sku, billed, last_day in run.conn.execute(
        "SELECT po_key, sku, SUM(qty_e4), MAX(bill_date) FROM l0_bill_lines WHERE status = 'LIVE' "
        "AND po_key IS NOT NULL AND sku IS NOT NULL AND qty_e4 IS NOT NULL GROUP BY po_key, sku ORDER BY po_key, sku"
    ):
        got = received.get((po, sku), 0)
        if last_day >= run.scope and int(billed) > got:
            rows.append(
                (f"po:{po} item:{sku}", "BILLED_OVER_RECEIVED", f"billed {_qty(billed)} > received {_qty(got)}")
            )
    for (bill_key,) in run.conn.execute(
        "SELECT DISTINCT bill_key FROM l0_bill_lines WHERE status = 'LIVE' AND sku IS NOT NULL AND po_key IS NULL "
        "AND bill_date >= ? ORDER BY bill_key",
        (run.scope,),
    ):
        rows.append((f"bill:{bill_key}", "NO_PO_REFERENCE", "an item line with no purchase order to match"))
    rows += run.lines_missing("QUANTITY_MISSING")
    return run.result(name, needs, rows)


def _outside(bill_e6: int, po_e6: int, tolerance: Decimal) -> bool:
    if po_e6 == 0:
        return bill_e6 > 0
    return abs(Decimal(bill_e6 - po_e6)) / Decimal(po_e6) > tolerance


def _price_variance(run: _Run, tolerance: Decimal) -> AssertionResult:
    name, needs = "P2P_3_PRICE_OVER_TOLERANCE", (BILL_LINES, PO_LINES)
    if (absent := run.missing(name, needs, {BILL_LINES: ("po_key", "sku", "unit_price_e6")})) is not None:
        return absent
    po_prices: dict[tuple[str, str], list[int]] = defaultdict(list)
    for po, sku, price in run.conn.execute("SELECT po_key, sku, unit_price_e6 FROM l0_po_lines"):
        po_prices[(po, sku)].append(int(price))
    known_pos = {po for po, _ in po_prices}
    rows = []
    for bill_key, line, po, sku, price in run.conn.execute(
        "SELECT bill_key, line_no, po_key, sku, unit_price_e6 FROM l0_bill_lines WHERE status = 'LIVE' "
        "AND po_key IS NOT NULL AND sku IS NOT NULL AND unit_price_e6 IS NOT NULL AND bill_date >= ? "
        "ORDER BY bill_key, line_no",
        (run.scope,),
    ):
        reference, prices = f"bill:{bill_key} line:{line}", po_prices.get((po, sku))
        if prices is None:
            rows.append((reference, "SKU_NOT_ON_PO" if po in known_pos else "PO_NOT_FOUND", f"po {po}, item {sku}"))
        elif all(_outside(int(price), po_price, tolerance) for po_price in prices):
            detail = f"billed {_price(int(price))} against {', '.join(_price(p) for p in prices)}"
            rows.append((reference, "PRICE_OVER_TOLERANCE", detail))
    rows += [
        (f"bill:{key} line:{line}", "NO_PO_REFERENCE", "an item line with no purchase order to price against")
        for key, line in run.conn.execute(
            "SELECT bill_key, line_no FROM l0_bill_lines WHERE status = 'LIVE' AND sku IS NOT NULL AND po_key IS NULL "
            "AND bill_date >= ? ORDER BY bill_key, line_no",
            (run.scope,),
        )
    ]
    rows += run.lines_missing("PRICE_MISSING")
    return run.result(name, needs, rows)


def _split_groups(
    orders: list[tuple[str, str, int]], threshold: int, window_days: int, ceiling: Decimal
) -> list[list[tuple[str, str, int]]]:
    """Runs of POs that read as one purchase just over `threshold`, cut up.

    `orders` come in date order. Those below the threshold form runs: an order joins the run of the
    one before it when it is dated within `window_days` of it, and starts a new run otherwise. So a
    run does not depend on where the counting starts, and an unrelated order cannot hide a split by
    being first. A run is a split when it holds two or more orders that together reach the threshold
    and stay under `ceiling` times it. Above the ceiling it is recurring volume: a vendor billed
    every day adds up to any threshold, and that is not somebody dodging an approval.
    """
    top = _EXACT.multiply(Decimal(threshold), ceiling)
    runs: list[list[tuple[str, str, int]]] = []
    for order in (order for order in orders if order[2] < threshold):
        day = date.fromisoformat(order[1])
        if runs and (day - date.fromisoformat(runs[-1][-1][1])).days <= window_days:
            runs[-1].append(order)
        else:
            runs.append([order])
    return [run for run in runs if len(run) >= 2 and threshold <= sum(total for _, _, total in run) < top]


def _split_ceiling_in_range(ceiling: object) -> bool:
    """Above 1, at most MAX_SPLIT_CEILING and no finer than a millionth: times a threshold, it stays exact."""
    return (
        isinstance(ceiling, Decimal)
        and ceiling.is_finite()
        and 1 < ceiling <= MAX_SPLIT_CEILING
        and ceiling.as_tuple().exponent >= -SPLIT_CEILING_DECIMALS
    )


def _split_orders(
    run: _Run, thresholds: Mapping[str, int] | None, window_days: int, ceiling: Decimal
) -> AssertionResult:
    name, needs = "P2P_4_SPLIT_ORDERS", (PO_LINES,)
    if (absent := run.missing(name, needs)) is not None:
        return absent
    if not thresholds:
        return AssertionResult(name, NOT_EVALUABLE, reason="NO_APPROVAL_THRESHOLD")
    groups: dict[tuple[str, str], list[tuple[str, str, int]]] = defaultdict(list)
    for po, vendor, currency, day, total in run.conn.execute(
        "SELECT po_key, vendor_key, currency, MIN(created_date), SUM(amount_minor) FROM l0_po_lines "
        "GROUP BY po_key, vendor_key, currency ORDER BY vendor_key, currency, MIN(created_date), po_key"
    ):
        groups[(vendor, currency)].append((po, day, int(total)))
    rows = []
    for (vendor, currency), orders in sorted(groups.items()):
        if currency not in thresholds:
            rows += [(f"po:{po}", "NO_THRESHOLD_FOR_CURRENCY", currency) for po, day, _ in orders if day >= run.scope]
            continue
        for group in _split_groups(orders, thresholds[currency], window_days, ceiling):
            detail = (
                f"vendor {vendor}: {len(group)} POs below {thresholds[currency]} {currency} minor units, each within "
                f"{window_days} days of the one before, together {sum(total for _, _, total in group)}: "
                f"at least the threshold and under {ceiling} times it"
            )
            rows += [(f"po:{po}", "SPLIT_ORDER", detail) for po, day, _ in group if day >= run.scope]
    orders_in_scope = sum(1 for orders in groups.values() for _, day, _ in orders if day >= run.scope)
    return run.result(name, needs, rows, evaluated=orders_in_scope)  # its unit is the order, not the line


def _receipts_without_backing(run: _Run, over_receipt_tolerance: Decimal) -> AssertionResult:
    name, needs = "P2P_5_RECEIPT_WITHOUT_BACKING", (RECEIPT_LINES, PO_LINES)
    if (absent := run.missing(name, needs, {RECEIPT_LINES: ("po_key",)})) is not None:
        return absent
    ordered: dict[tuple[str, str], int] = {
        (po, sku): int(qty) for po, sku, qty in run.conn.execute(
            "SELECT po_key, sku, SUM(qty_e4) FROM l0_po_lines GROUP BY po_key, sku"
        )
    }  # fmt: skip
    known_pos = {po for po, _ in ordered}
    rows, received, recent = [], defaultdict(int), set()
    for receipt, line, po, sku, qty, day in run.conn.execute(
        "SELECT receipt_key, line_no, po_key, sku, qty_e4, received_date FROM l0_receipt_lines "
        "ORDER BY receipt_key, line_no"
    ):
        reference = f"receipt:{receipt} line:{line}"
        if po is not None:
            received[(po, sku)] += int(qty)
            recent |= {(po, sku)} if day >= run.scope else set()
        if day < run.scope:
            continue
        if po is None:
            rows.append((reference, "NO_PO_REFERENCE", f"item {sku}"))
        elif po not in known_pos:
            rows.append((reference, "PO_NOT_FOUND", f"po {po}"))
        elif (po, sku) not in ordered:
            rows.append((reference, "SKU_NOT_ON_PO", f"po {po}, item {sku}"))
    for (po, sku), got in sorted(received.items()):
        cap = _EXACT.multiply(Decimal(ordered.get((po, sku), 0)), _EXACT.add(1, over_receipt_tolerance))
        if (po, sku) in ordered and (po, sku) in recent and got > cap:
            rows.append(
                (
                    f"po:{po} item:{sku}",
                    "RECEIVED_OVER_ORDERED",
                    f"received {_qty(got)} > ordered {_qty(ordered[(po, sku)])}",
                )
            )
    return run.result(name, needs, rows)


def _adjustments_without_backing(run: _Run) -> AssertionResult:
    name, needs = "P2P_6_ADJUSTMENT_WITHOUT_BACKING", (ADJUSTMENT_LINES,)
    if (absent := run.missing(name, needs, {ADJUSTMENT_LINES: ("reason", "posted_by")})) is not None:
        return absent
    rows = []
    for key, line, reason, poster in run.conn.execute(
        "SELECT adjustment_key, line_no, reason, posted_by FROM l0_adjustment_lines WHERE adjusted_date >= ? "
        "ORDER BY adjustment_key, line_no",
        (run.scope,),
    ):
        if not (reason or "").strip():
            rows.append((f"adjustment:{key} line:{line}", "NO_REASON", "no reason recorded"))
        if not (poster or "").strip():
            rows.append((f"adjustment:{key} line:{line}", "NO_POSTER", "nobody recorded as posting it"))
    return run.result(name, needs, rows)


@dataclass(frozen=True)
class _Agreement:
    """One agreed price: with which vendor, at what price and in what currency, from which day to which."""

    vendor: str
    price_e6: int
    currency: str
    valid_from: str | None
    valid_to: str | None
    number: str | None
    reference: str  # the export and line it was read from

    def in_force(self, day: str) -> bool:
        return (self.valid_from is None or self.valid_from <= day) and (self.valid_to is None or day <= self.valid_to)

    def cite(self) -> str:
        label = "an unnumbered agreement" if self.number is None else f"agreement {self.number!r}"
        span = f"{self.valid_from or 'open'} to {self.valid_to or 'open'}"
        return f"{label} at {_price(self.price_e6)} {self.currency}, {span} ({self.reference})"


def _agreements_by_item(run: _Run) -> dict[str, list[_Agreement]]:
    by_item: dict[str, list[_Agreement]] = defaultdict(list)
    for vendor, sku, price, currency, start, end, number, source, line in run.conn.execute(
        "SELECT vendor_key, sku, unit_price_e6, currency, valid_from, valid_to, agreement_key, source, source_row "
        "FROM l0_agreed_prices ORDER BY source, source_row"
    ):
        by_item[sku].append(_Agreement(vendor, int(price), currency, start, end, number, f"{source}:{line}"))
    return by_item


def _without_agreements(run: _Run, name: str, agreements: Mapping[str, list[_Agreement]]) -> AssertionResult | None:
    """An agreed-price export with no row in it compared nothing, and nothing compared is not clean."""
    if agreements or run.unreadable(AGREED_PRICES):  # unreadable rows are violations: the result says so
        return None
    return AssertionResult(name, NOT_EVALUABLE, reason="NO_AGREED_PRICES")


def _nothing_joined(run: _Run, name: str, needs: tuple[str, ...], held: int, reason: str) -> AssertionResult | None:
    """No order line in scope met an agreement: nothing was compared, which is not clean.

    Vendors and items join only as each export writes them, so a file typed otherwise (another case,
    vendors by name against orders by id) holds every line to nothing, and must not read as a pass.
    """
    if held or run.unreadable(*needs):  # unreadable rows are violations: the result says so
        return None
    return AssertionResult(name, NOT_EVALUABLE, reason=reason)


def _agreed_tolerance_in_range(tolerance: Decimal) -> bool:
    """Below 1 and no finer than a millionth: a tolerance of 2 is 200 %, a slip for 2 %, never a judgment."""
    step = _EXACT.scaleb(Decimal(1), -AGREED_TOLERANCE_DECIMALS)
    return tolerance < 1 and _EXACT.quantize(tolerance, step) == tolerance  # whatever the caller's own context


def _over_agreed_price(run: _Run, tolerance: Decimal | None) -> AssertionResult:
    name, needs = "P2P_7_PRICE_OVER_AGREEMENT", (PO_LINES, AGREED_PRICES)
    if (absent := run.missing(name, needs, {AGREED_PRICES: _VALIDITY})) is not None:
        return absent
    if tolerance is None:
        return AssertionResult(name, NOT_EVALUABLE, reason="NO_PRICE_TOLERANCE")
    agreements, rows = _agreements_by_item(run), []
    if (empty := _without_agreements(run, name, agreements)) is not None:
        return empty
    scale = 10**AGREED_TOLERANCE_DECIMALS
    allowed = scale + int(_EXACT.scaleb(tolerance, AGREED_TOLERANCE_DECIMALS))  # exact: six decimals at most, below 1
    under = 0  # order lines held to an agreement: the lines this rule could judge
    for po, line, vendor, sku, price, currency, day in run.conn.execute(_ORDER_LINES_IN_SCOPE, (run.scope,)):
        reference = f"po:{po} line:{line}"
        held = [agreed for agreed in agreements.get(sku, ()) if agreed.vendor == vendor and agreed.in_force(day)]
        under += bool(held)
        if len(held) > 1:  # which one counts is not this rule's to choose
            cited = "; ".join(agreed.cite() for agreed in held)
            detail = f"{len(held)} agreements in force on {day} for vendor {vendor}, item {sku}: {cited}"
            rows.append((reference, "AMBIGUOUS_AGREEMENT", detail))
        elif held and held[0].currency != currency:
            detail = f"ordered in {currency}, agreed in {held[0].currency}: {held[0].cite()}"
            rows.append((reference, "AGREEMENT_IN_OTHER_CURRENCY", detail))
        elif held and int(price) * scale > held[0].price_e6 * allowed:
            detail = f"ordered {_price(int(price))} {currency} against {held[0].cite()}, tolerance {tolerance}"
            rows.append((reference, "PRICE_OVER_AGREEMENT", detail))
    if (unjoined := _nothing_joined(run, name, needs, under, "NO_LINE_UNDER_AGREEMENT")) is not None:
        return unjoined
    return run.result(name, needs, rows, evaluated=under)


def _off_contract(run: _Run) -> AssertionResult:
    name, needs = "P2P_8_OFF_CONTRACT_PURCHASE", (PO_LINES, AGREED_PRICES)
    if (absent := run.missing(name, needs, {AGREED_PRICES: _VALIDITY})) is not None:
        return absent
    agreements, rows = _agreements_by_item(run), []
    if (empty := _without_agreements(run, name, agreements)) is not None:
        return empty
    under = 0  # order lines for an item some vendor has an agreement for: the lines that could be off contract
    for po, line, vendor, sku, _, _, day in run.conn.execute(_ORDER_LINES_IN_SCOPE, (run.scope,)):
        holders = sorted({agreed.vendor for agreed in agreements.get(sku, ()) if agreed.in_force(day)})
        under += bool(holders)
        if holders and vendor not in holders:
            detail = (
                f"item {sku} has an agreement in force on {day} with vendor {', '.join(holders)}, "
                f"none with vendor {vendor}"
            )
            rows.append((f"po:{po} line:{line}", "OFF_CONTRACT", detail))
    if (unjoined := _nothing_joined(run, name, needs, under, "NO_ITEM_UNDER_AGREEMENT")) is not None:
        return unjoined
    return run.result(name, needs, rows, evaluated=under)


def _latency_threshold_in_range(hours: object) -> bool:
    """Strictly positive, at most one year, and no finer than 10^-4 hours."""
    step = _EXACT.scaleb(Decimal(1), -LATENCY_THRESHOLD_DECIMALS)
    return (
        isinstance(hours, Decimal)
        and hours.is_finite()
        and 0 < hours <= MAX_LATENCY_THRESHOLD_HOURS
        and _EXACT.quantize(hours, step) == hours
    )


def _validate_latency_threshold(hours: Decimal | None) -> None:
    if hours is not None and not _latency_threshold_in_range(hours):
        raise Level0Error(
            "LATENCY_THRESHOLD_OUT_OF_RANGE",
            f"max_approval_latency_hours must be a Decimal in (0, {MAX_LATENCY_THRESHOLD_HOURS}] "
            f"with at most {LATENCY_THRESHOLD_DECIMALS} decimals, got {hours!r}.",
        )


def _step_metadata_problem(ref: str, step_class: str | None, calendar: str | None) -> tuple[str, str, str] | None:
    if step_class is None:
        return (ref, "STEP_CLASS_MISSING", "step_class is blank; cannot separate approval queues from contract terms")
    if not (calendar or "").strip():
        return (ref, "CALENDAR_MISSING", "calendar is blank; clock discipline is undeclared")
    return None


def _latency_finding(
    ref: str,
    po_key: str | None,
    sku: str | None,
    step_class: str,
    calendar: str,
    elapsed_seconds: int,
    max_hours: Decimal,
) -> tuple[str, str, str]:
    reason = "APPROVAL_LATENCY_EXCEEDED" if step_class == STEP_CLASS_APPROVAL_QUEUE else "HANDOFF_LATENCY_EXCEEDED"
    actual_hours = (Decimal(elapsed_seconds) / Decimal(3600)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    detail = f"{step_class} (po {po_key or '-'}, sku {sku or '-'}, calendar {calendar}): {actual_hours}h > {max_hours}h"
    return (ref, reason, detail)


def _approval_latency(run: _Run, max_hours: Decimal | None) -> AssertionResult:
    name, needs = "P2P_9_APPROVAL_LATENCY", (APPROVAL_STEPS,)
    if (absent := run.missing(name, needs, {APPROVAL_STEPS: _LATENCY_CONTRACT_COLUMNS})) is not None:
        return absent
    if max_hours is None:
        return AssertionResult(name, NOT_EVALUABLE, reason="NO_LATENCY_THRESHOLD")
    scale = 10**LATENCY_THRESHOLD_DECIMALS
    limit_scaled = int(_EXACT.multiply(max_hours, Decimal(3600 * scale)))
    rows: list[tuple[str, str, str]] = []
    evaluated = 0
    for step_key, po_key, sku, step_class, elapsed_seconds, calendar in run.conn.execute(
        "SELECT step_key, po_key, sku, step_class, elapsed_seconds, calendar FROM l0_approval_steps "
        "WHERE substr(started_at_utc, 1, 10) >= ? ORDER BY started_at_utc, step_key, source, source_row",
        (run.scope,),
    ):
        ref = f"step:{step_key}"
        if (blank := _step_metadata_problem(ref, step_class, calendar)) is not None:
            rows.append(blank)
            continue
        if step_class not in _PREVENTABLE_STEP_CLASSES:
            continue  # CONTRACTUAL_TERM and SYSTEM_PAUSE are placebo / non-queue waits, never flagged
        evaluated += 1
        if int(elapsed_seconds) * scale > limit_scaled:
            rows.append(_latency_finding(ref, po_key, sku, step_class, calendar, int(elapsed_seconds), max_hours))
    if evaluated == 0 and not rows and not run.unreadable(APPROVAL_STEPS):
        return AssertionResult(name, NOT_EVALUABLE, reason="NO_APPROVAL_STEPS")
    return run.result(name, needs, rows, evaluated=evaluated)


def run_p2p_assertions(
    conn: sqlite3.Connection,
    *,
    in_scope_from: str,
    price_tolerance_pct: Decimal = Decimal("0.02"),
    split_threshold_minor: Mapping[str, int] | None = None,
    split_window_days: int = 0,
    split_ceiling: Decimal = Decimal("1.5"),
    over_receipt_tolerance_pct: Decimal = Decimal("0"),
    agreed_price_tolerance_pct: Decimal | None = None,
    max_approval_latency_hours: Decimal | None = None,
) -> dict[str, AssertionResult]:
    """Run every P2P assertion over a canonical database a normalizer filled; see the module docstring.

    A split is looked for among one vendor's POs of the same day (`split_window_days=0`) that together
    stay under one and a half times the threshold (`split_ceiling`). Both are the caller's to declare,
    like the threshold: each marked row repeats the ones that were used.

    An order line may exceed its agreed price by `agreed_price_tolerance_pct`, a fraction
    (`Decimal("0.02")` is 2 %) below 1 and no finer than a millionth. It has no default: left out,
    P2P_7 answers NOT_EVALUABLE (NO_PRICE_TOLERANCE) instead of assuming one.

    An approval or handoff step may exceed `max_approval_latency_hours` (whole or up to 4-decimal hours);
    it also has no default, and requires `step_class` and `calendar` columns in `approval_steps`.
    """
    meta = dict(conn.execute("SELECT key, value FROM l0_meta").fetchall())
    if "provided" not in meta:
        raise Level0Error("CANONICAL_DB_EMPTY", "No normalizer has filled this database.")
    declared = [] if agreed_price_tolerance_pct is None else [agreed_price_tolerance_pct]
    for value in (price_tolerance_pct, over_receipt_tolerance_pct, *declared):
        if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
            raise Level0Error("TOLERANCE_NOT_DECIMAL", f"Tolerances are Decimals >= 0, got {value!r}.")
    if declared and not _agreed_tolerance_in_range(agreed_price_tolerance_pct):
        raise Level0Error(
            "TOLERANCE_OUT_OF_RANGE",
            f"The agreed-price tolerance is a fraction below 1 (0.02 is 2 %), no finer than "
            f"{AGREED_TOLERANCE_DECIMALS} decimals, got {agreed_price_tolerance_pct!r}.",
        )
    if isinstance(split_window_days, bool) or not isinstance(split_window_days, int) or split_window_days < 0:
        raise Level0Error("SPLIT_WINDOW_NOT_DAYS", f"The split window is whole days >= 0, got {split_window_days!r}.")
    if not _split_ceiling_in_range(split_ceiling):
        raise Level0Error(
            "SPLIT_CEILING_OUT_OF_RANGE",
            f"The split ceiling is a Decimal above 1, at most {MAX_SPLIT_CEILING} and no finer than "
            f"{SPLIT_CEILING_DECIMALS} decimals, got {split_ceiling!r}.",
        )
    _validate_latency_threshold(max_approval_latency_hours)
    columns = {
        key.split(":", 1)[1]: frozenset(filter(None, value.split(",")))
        for key, value in meta.items()
        if key.startswith("columns:")
    }
    run = _Run(conn, _require_iso_day(in_scope_from), frozenset(filter(None, meta["provided"].split(","))), columns)
    results = (
        _duplicates(run),
        _billed_over_received(run),
        _price_variance(run, price_tolerance_pct),
        _split_orders(run, split_threshold_minor, split_window_days, split_ceiling),
        _receipts_without_backing(run, over_receipt_tolerance_pct),
        _adjustments_without_backing(run),
        _over_agreed_price(run, agreed_price_tolerance_pct),
        _off_contract(run),
        _approval_latency(run, max_approval_latency_hours),
    )
    return {result.name: result for result in results}


def flag_summary(results: Mapping[str, AssertionResult]) -> dict[str, dict]:
    """How much each assertion marked: rows read, references marked per reason, and unreadable rows apart."""
    summary: dict[str, dict] = {}
    for name, result in results.items():
        marked: dict[str, set[str]] = defaultdict(set)
        for reference, reason, _ in result.rows:
            if not reason.startswith(_UNREADABLE):
                marked[reason].add(reference)
        summary[name] = {
            "status": result.status,
            "reason": result.reason,
            "evaluated": result.evaluated,
            "flagged": {reason: len(references) for reason, references in sorted(marked.items())},
            "unreadable": sum(1 for _, reason, _ in result.rows if reason.startswith(_UNREADABLE)),
        }
    return summary
