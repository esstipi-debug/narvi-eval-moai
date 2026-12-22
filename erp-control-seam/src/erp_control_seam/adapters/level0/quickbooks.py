"""QuickBooks Online report exports (CSV) -> the canonical Level-0 schema.

QuickBooks Online reports are customised per company, so there is no single export format. This
module names the columns it expects by default; `Level0Options.column_overrides` renames any of
them. Export each report as CSV with one row per transaction line, no group headers and no totals
(Excel is refused: its numeric cells arrive as floats):

  po_lines          Open Purchase Order Detail. Date, Num, Vendor, Product/Service, Qty, Rate,
                    Amount, Currency, Location. It lists open POs only: a bill on a closed PO
                    then reads PO_NOT_FOUND, and splits among closed POs are not seen.
  bill_lines        Purchases by Product/Service Detail, Transaction Type = Bill. Create Date,
                    Date, Num, Vendor, Product/Service, Qty, Rate, Amount, Currency
  adjustment_lines  Inventory Valuation Detail, Transaction Type = Inventory Qty Adjust. Date, Num,
                    Product/Service, Qty, Memo/Description, Created By, Location
  receipt_lines     not read. Intuit's help ("Receive inventory") says goods can be received
                    without a bill, but the API's schema has no ItemReceipt entity and no report
                    for receipts was found, so this source is refused and the assertions that
                    need it (P2P_2, P2P_5) answer NOT_EVALUABLE.
  agreed_prices     not an export. QuickBooks Online keeps one purchase cost per item, in the
                    home currency, and a preferred vendor, with no validity (Item.PurchaseCost and
                    PrefVendorRef in Intuit's schema). The client fills AGREED_PRICES_TEMPLATE from
                    its contracts: each vendor written as the reports write it (its name, hashed
                    like theirs) and each item as its Product/Service.
  approval_steps    workflow / approval steps exported via APPROVAL_STEPS_TEMPLATE; actor names are
                    hashed when `person_column_holds="name"` (or `actor_key` is overridden to an id).

Choices that follow from what the reports carry (assumed: the column labels are this module's,
not read from Intuit's documentation; check them against one real export before trusting a run):

  - A report shows no transaction id. A bill's Num is the vendor's invoice number, which is exactly
    what a duplicate repeats, so a bill line is keyed by its transaction's creation timestamp
    (Create Date), which every line of one bill shares. Two bills created in the same second read
    as one; if they are the same bill entered twice, its lines repeat and P2P_1 reports
    REPEATED_LINES. A PO's and an adjustment's Num are QuickBooks' own numbers and key them.
  - A bill line carries no link to its PO, so P2P_3 answers NOT_EVALUABLE unless a PO column is
    mapped (`column_overrides={"bill_lines": {"po_key": ...}}`, e.g. from a custom field).
  - The vendor column holds names, so vendors must be keyed by a salted hash
    (`vendor_column_holds="name"`), unless every vendor column is overridden to an id column.
  - Created By holds a user's name, so it must be hashed too (`person_column_holds="name"`),
    unless `posted_by` is overridden to a column of user ids.
  - Currency shows only in a multicurrency company; a single-currency company declares its
    currency as `home_currency`. Without either, the run stops (MISSING_CRITICAL_COLUMN).
  - Dates come in the company's date format: declare it (`MDY` for a US company).
"""

from __future__ import annotations

import sqlite3

from .contract import (
    ADJUSTMENT_LINES,
    AGREED_PRICES,
    AGREED_PRICES_TEMPLATE,
    APPROVAL_STEPS,
    APPROVAL_STEPS_TEMPLATE,
    BILL_LINES,
    PO_LINES,
    Level0Error,
)
from .contract import Level0Options, Level0Sources, NormalizationReport
from .parsing import ExportNormalizer


class QuickBooksReportNormalizer(ExportNormalizer):
    erp = "quickbooks"
    DEFAULT_COLUMNS = {
        PO_LINES: {
            "po_key": "Num", "document_number": "Num", "vendor_key": "Vendor", "sku": "Product/Service",
            "qty_e4": "Qty", "unit_price_e6": "Rate", "amount_minor": "Amount", "currency": "Currency",
            "created_date": "Date", "site_id": "Location",
        },
        BILL_LINES: {
            "bill_key": "Create Date", "vendor_key": "Vendor", "bill_number": "Num", "sku": "Product/Service",
            "qty_e4": "Qty", "unit_price_e6": "Rate", "amount_minor": "Amount", "currency": "Currency",
            "bill_date": "Date",
        },
        ADJUSTMENT_LINES: {
            "adjustment_key": "Num", "sku": "Product/Service", "qty_e4": "Qty", "adjusted_date": "Date",
            "reason": "Memo/Description", "posted_by": "Created By", "site_id": "Location",
        },
        AGREED_PRICES: dict(AGREED_PRICES_TEMPLATE),
        APPROVAL_STEPS: dict(APPROVAL_STEPS_TEMPLATE),
    }  # fmt: skip

    def __init__(self, options: Level0Options) -> None:
        named = [kind for kind in (PO_LINES, BILL_LINES) if "vendor_key" not in options.column_overrides.get(kind, {})]
        if options.vendor_column_holds != "name" and named:
            raise Level0Error(
                "VENDOR_NAMES_IN_EXPORT",
                f"QuickBooks reports name the vendor in {named}: declare vendor_column_holds='name' with a salt, "
                "or map vendor_key to an id column.",
            )
        poster_overridden = "posted_by" in options.column_overrides.get(ADJUSTMENT_LINES, {})
        if options.person_column_holds != "name" and not poster_overridden:
            raise Level0Error(
                "PERSON_NAMES_IN_EXPORT",
                "QuickBooks' Created By names a person: declare person_column_holds='name' with a salt, or map "
                "posted_by to a column of user ids.",
            )
        super().__init__(options)

    def normalize(self, sources: Level0Sources, conn: sqlite3.Connection) -> NormalizationReport:
        if sources.receipt_lines is not None:
            raise Level0Error(
                "NO_RECEIPT_EXPORT", "QuickBooks Online reports carry no goods receipts; leave receipt_lines out."
            )
        template_names = "vendor_key" not in self.options.column_overrides.get(AGREED_PRICES, {})
        if sources.agreed_prices is not None and self.options.vendor_column_holds != "name" and template_names:
            raise Level0Error(
                "VENDOR_NAMES_IN_EXPORT",
                "agreed_prices names each vendor as the reports do: declare vendor_column_holds='name' with a salt, "
                "or map its vendor_key to an id column.",
            )
        actor_overridden = "actor_key" in self.options.column_overrides.get(APPROVAL_STEPS, {})
        if sources.approval_steps is not None and self.options.person_column_holds != "name" and not actor_overridden:
            raise Level0Error(
                "PERSON_NAMES_IN_EXPORT",
                "approval_steps names actors as QuickBooks does: declare person_column_holds='name' with a salt, "
                "or map actor_key to an id column.",
            )
        return super().normalize(sources, conn)
