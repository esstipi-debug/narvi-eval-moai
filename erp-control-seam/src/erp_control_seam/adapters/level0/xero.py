"""Xero bill exports (CSV) -> the canonical Level-0 schema.

What Xero gives a client without the API is the bill list exported from its screens: one row per line item,
the bill's own fields repeated on every row. This module reads that file and nothing else:

  - Xero has no goods-receipt document (its /Receipts are expense-claim receipts) and no inventory-adjustment
    document anywhere in its Accounting API (XeroAPI/Xero-OpenAPI, xero_accounting.yaml), so receipt_lines and
    adjustment_lines are refused, and P2P_2, P2P_5 and P2P_6 come out NOT_EVALUABLE, never CLEAN.
  - Whether Xero exports purchase orders as CSV was not found in any source that could be read, and its bills
    carry no PO reference to compare against: po_lines is refused too, so P2P_3 and P2P_4 come out
    NOT_EVALUABLE instead of resting on a file nobody has seen.
  - Xero keeps no agreed purchase prices: an item has one purchase unit price, with no supplier, validity or
    currency (xero_accounting.yaml, Item and Purchase). With no POs to hold to them either, agreed_prices is
    refused like the rest, and P2P_7 and P2P_8 come out NOT_EVALUABLE.
  - Xero exposes no workflow approval-step latency export here: approval_steps is refused like the other
    non-bill sources, so P2P_9 comes out NOT_EVALUABLE.
  - The vendor column holds the contact's NAME: the options must hash it (`vendor_column_holds="name"` and a
    salt of at least 16 bytes), or the run is refused before a single row is read.
  - The export names no bill id. A bill is told apart by what every one of its rows repeats: the contact, the
    invoice number, the invoice date and the status, so a voided bill and its re-entry under the same number
    are two bills, and so are two bills from one contact under one number entered on different days (P2P_1
    reports them as DUPLICATE). Two bills that agree on all four are read as one bill with all their lines; if
    they are one bill entered twice, its lines repeat and P2P_1 reports REPEATED_LINES. A file that does carry
    a bill id can point `bill_key` at it through `column_overrides`; that column is then used as it is.
  - Dates come in the organisation's regional format: declare it (`DMY` for an Australian, New Zealand or UK
    organisation, `MDY` for a US one). Currency must hold the ISO code.

The column names below follow Xero's bill import template as it is copied in public repositories (ContactName,
InvoiceNumber, InvoiceDate, InventoryItemCode, Quantity, UnitAmount, Currency) plus the export's LineAmount
and Status. developer.xero.com and central.xero.com render with JavaScript and could not be read, so all of
them are assumptions: check one real export first, and rename any of them with `column_overrides`.
"""

from __future__ import annotations

import sqlite3

from .contract import BILL_LINES, Level0Error, Level0Options, Level0Sources, NormalizationReport
from .parsing import ExportNormalizer, FieldSpec


class XeroBillExportNormalizer(ExportNormalizer):
    erp = "xero"
    DEFAULT_COLUMNS = {
        BILL_LINES: {
            "bill_key": "InvoiceNumber", "vendor_key": "ContactName", "bill_number": "InvoiceNumber",
            "sku": "InventoryItemCode", "qty_e4": "Quantity", "unit_price_e6": "UnitAmount",
            "amount_minor": "LineAmount", "currency": "Currency", "bill_date": "InvoiceDate", "status": "Status",
        },
    }  # fmt: skip
    BILL_STATUS = {"voided": "VOIDED", "deleted": "VOIDED"}

    def __init__(self, options: Level0Options) -> None:
        if options.vendor_column_holds != "name":
            raise Level0Error(
                "VENDOR_NAMES_MUST_BE_HASHED",
                "A Xero export names each contact: declare vendor_column_holds='name' with a salt, so it is hashed.",
            )
        super().__init__(options)
        columns = self.columns(BILL_LINES)
        self._identity_from_rows = columns["bill_key"] == columns["bill_number"]

    def normalize(self, sources: Level0Sources, conn: sqlite3.Connection) -> NormalizationReport:
        others = sorted(set(sources.provided()) - {BILL_LINES})
        if others:
            raise Level0Error(
                "NOT_A_XERO_EXPORT", f"Xero exports bills only here; {', '.join(others)} cannot come from Xero."
            )
        return super().normalize(sources, conn)

    def _read_row(
        self, specs: tuple[FieldSpec, ...], index: dict[str, int], cells: list[str], width: int
    ) -> tuple[dict, list[tuple[str, str, str]]]:
        row, problems = super()._read_row(specs, index, cells, width)
        if self._identity_from_rows and len(cells) == width:
            row["bill_key"] = _bill_identity(row, index, cells)
        return row, problems


def _bill_identity(row: dict, index: dict[str, int], cells: list[str]) -> str:
    """Hashed contact | number | date | status, from the raw cells, so a line that fails to read keeps its bill.

    A `|` (and the `%` that escapes it) inside a cell is percent-encoded, so no two bills can share an identity
    by moving a separator between fields.
    """

    def cell(name: str) -> str:
        text = cells[index[name]].strip() if name in index else ""
        return text.replace("%", "%25").replace("|", "%7C")

    return "|".join((row.get("vendor_key") or "", cell("bill_number"), cell("bill_date"), cell("status").casefold()))
