"""Business Central list-page exports -> the canonical Level-0 schema.

The route: one CSV per kind, one row per document line, exported from Business Central's own list pages
and saved as CSV UTF-8 (not as the workbook "Open in Excel" produces: its numeric cells arrive as floats).
The columns named here are Business Central field captions, and they are this module's assumptions, not
read from Microsoft's documentation: check them against one real export, and rename any of them with
`Level0Options.column_overrides`.

  po_lines          Purchase Lines (Document Type = Order): Document No., Buy-from Vendor No., No.,
                    Quantity, Direct Unit Cost, Line Amount, Currency Code, Order Date, Location Code,
                    and the order's Status
  receipt_lines     Posted Purchase Receipt Lines: Document No., Order No., Buy-from Vendor No., No.,
                    Quantity, Posting Date, Location Code
  bill_lines        Posted Purchase Invoice Lines, with the invoice header's Vendor Invoice No., Currency
                    Code, Posting Date and status joined to each line: Document No., Buy-from Vendor No.,
                    Vendor Invoice No., Order No., No., Quantity, Direct Unit Cost, Line Amount
  adjustment_lines  Item Ledger Entries (Entry Type = Positive Adjmt. or Negative Adjmt.): Entry No.,
                    Item No., Quantity (signed), Posting Date, Reason Code, User ID, Location Code
  agreed_prices     Purchase price list lines (Price Type = Purchase, Assign-to Type = Vendor, Product
                    Type = Item, Status = Active): Price List Code, Assign-to No., Product No., Direct
                    Unit Cost, Currency Code, Starting Date, Ending Date. In the earlier pricing
                    experience the Purchase Prices page has Vendor No. and Item No. instead: override
                    them. Minimum Quantity and Unit of Measure Code are not read, so a quantity break or
                    a second unit is a second line in force for one vendor and item, and P2P_7 marks the
                    order line ambiguous: Business Central itself takes the best price, this rule
                    chooses none.
  approval_steps    Approval Entries / workflow transitions exported via APPROVAL_STEPS_TEMPLATE
                    (step_id, po_key, sku, step_class, started_at_utc, ended_at_utc, actor, calendar).

Captions change with the localization ("Direct Unit Cost Excl. VAT", "... Excl. Tax"): override them.
Dates come in the user's region setting, so the caller declares MDY (a US user) or DMY (a UK or
Australian one). Amounts must use `.` for decimals and `,` for thousands, as those regions write them.
Business Central leaves Currency Code blank for the company's local currency: declare it as
`Level0Options.home_currency` to read a blank as that code; without it a blank is a missing currency
and the row is rejected, in scope. User ID is an account id and is kept as written; declare
`person_column_holds="name"` (with a salt) where it holds e-mail addresses, and it is hashed.
A flat JSON export (a list of objects keyed by the same captions) reads like the CSV.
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


class BusinessCentralExportNormalizer(ExportNormalizer):
    erp = "business_central"
    DEFAULT_COLUMNS = {
        PO_LINES: {
            "po_key": "Document No.", "vendor_key": "Buy-from Vendor No.", "sku": "No.", "qty_e4": "Quantity",
            "unit_price_e6": "Direct Unit Cost", "amount_minor": "Line Amount", "currency": "Currency Code",
            "created_date": "Order Date", "site_id": "Location Code", "status": "Status",
        },
        RECEIPT_LINES: {
            "receipt_key": "Document No.", "po_key": "Order No.", "vendor_key": "Buy-from Vendor No.", "sku": "No.",
            "qty_e4": "Quantity", "received_date": "Posting Date", "site_id": "Location Code",
        },
        BILL_LINES: {
            "bill_key": "Document No.", "vendor_key": "Buy-from Vendor No.", "bill_number": "Vendor Invoice No.",
            "po_key": "Order No.", "sku": "No.", "qty_e4": "Quantity", "unit_price_e6": "Direct Unit Cost",
            "amount_minor": "Line Amount", "currency": "Currency Code", "bill_date": "Posting Date", "status": "Status",
        },
        ADJUSTMENT_LINES: {
            "adjustment_key": "Entry No.", "sku": "Item No.", "qty_e4": "Quantity", "adjusted_date": "Posting Date",
            "reason": "Reason Code", "posted_by": "User ID", "site_id": "Location Code",
        },
        AGREED_PRICES: {
            "agreement_key": "Price List Code", "vendor_key": "Assign-to No.", "sku": "Product No.",
            "unit_price_e6": "Direct Unit Cost", "currency": "Currency Code", "valid_from": "Starting Date",
            "valid_to": "Ending Date",
        },
        APPROVAL_STEPS: dict(APPROVAL_STEPS_TEMPLATE),
    }  # fmt: skip
    BILL_STATUS = {"canceled": "VOIDED", "cancelled": "VOIDED"}  # API v2.0 spells it "Canceled"
