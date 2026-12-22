"""NetSuite saved-search exports -> the canonical Level-0 schema.

A saved search exports the columns whoever built it chose, so there is no single "NetSuite format".
This module names the columns it expects by default; `Level0Options.column_overrides` renames any of
them. Build one transaction saved search per export, with Main Line = false, Tax Line = false and
Shipping Line = false, so each row is one item line, and export it as CSV (not Excel: Excel numeric
cells arrive as floats):

  po_lines          Type = Purchase Order. Internal ID, Document Number, Date, Name: Internal ID,
                    Item: Internal ID, Quantity, Item Rate, Amount, Currency, Location, Status
  receipt_lines     Type = Item Receipt. Internal ID, Date, Created From: Internal ID,
                    Name: Internal ID, Item: Internal ID, Quantity, Location
  bill_lines        Type = Bill. Internal ID, Date, Reference No., Name: Internal ID,
                    Created From: Internal ID, Item: Internal ID, Quantity, Item Rate, Amount,
                    Currency, Status
  adjustment_lines  Type = Inventory Adjustment. Internal ID, Date, Item: Internal ID,
                    Adjust Qty. By, Memo, Created By: Internal ID, Location
  agreed_prices     Type = Purchase Contract (the Purchase Contracts feature; REST web services do
                    not expose a contract's items, so a search is the route). Document Number,
                    Name: Internal ID, Item: Internal ID, Item Rate (the item's base rate), Currency,
                    Start Date, End Date. Pricing tiers are not read: an order line is held to the
                    base rate, so a quantity discount it should have had is not seen. A contract
                    whose effectivity is based on the expected receipt date is still judged on the
                    order's date.
  approval_steps    System Notes / workflow transitions exported via APPROVAL_STEPS_TEMPLATE
                    (step_id, po_key, sku, step_class, started_at_utc, ended_at_utc, actor, calendar).

`Currency` must hold the ISO code (the currency record's symbol, e.g. USD, AUD, GBP). Dates come in
the user's date preference: declare it (`MDY` for a US account, `DMY` for a UK or Australian one).
To key vendors by name instead of internal ID, point `vendor_key` at the name column and pass a
salt: the name is hashed, never stored.

The column labels are this module's assumptions about a standard search, not read from Oracle's
documentation: check them against one real export before trusting a run.
"""

from __future__ import annotations

from .contract import (
    ADJUSTMENT_LINES,
    AGREED_PRICES,
    APPROVAL_STEPS,
    APPROVAL_STEPS_TEMPLATE,
    BILL_LINES,
    PO_LINES,
    RECEIPT_LINES,
)
from .parsing import ExportNormalizer


class NetSuiteSavedSearchNormalizer(ExportNormalizer):
    erp = "netsuite"
    DEFAULT_COLUMNS = {
        PO_LINES: {
            "po_key": "Internal ID", "document_number": "Document Number", "vendor_key": "Name: Internal ID",
            "sku": "Item: Internal ID", "qty_e4": "Quantity", "unit_price_e6": "Item Rate", "amount_minor": "Amount",
            "currency": "Currency", "created_date": "Date", "site_id": "Location", "status": "Status",
        },
        RECEIPT_LINES: {
            "receipt_key": "Internal ID", "po_key": "Created From: Internal ID", "vendor_key": "Name: Internal ID",
            "sku": "Item: Internal ID", "qty_e4": "Quantity", "received_date": "Date", "site_id": "Location",
        },
        BILL_LINES: {
            "bill_key": "Internal ID", "vendor_key": "Name: Internal ID", "bill_number": "Reference No.",
            "po_key": "Created From: Internal ID", "sku": "Item: Internal ID", "qty_e4": "Quantity",
            "unit_price_e6": "Item Rate", "amount_minor": "Amount", "currency": "Currency", "bill_date": "Date",
            "status": "Status",
        },
        ADJUSTMENT_LINES: {
            "adjustment_key": "Internal ID", "sku": "Item: Internal ID", "qty_e4": "Adjust Qty. By",
            "adjusted_date": "Date", "reason": "Memo", "posted_by": "Created By: Internal ID", "site_id": "Location",
        },
        AGREED_PRICES: {
            "agreement_key": "Document Number", "vendor_key": "Name: Internal ID", "sku": "Item: Internal ID",
            "unit_price_e6": "Item Rate", "currency": "Currency", "valid_from": "Start Date", "valid_to": "End Date",
        },
        APPROVAL_STEPS: dict(APPROVAL_STEPS_TEMPLATE),
    }  # fmt: skip
    BILL_STATUS = {"cancelled": "VOIDED", "voided": "VOIDED", "rejected": "VOIDED"}
