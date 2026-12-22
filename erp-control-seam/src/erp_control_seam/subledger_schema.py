"""Tables of the operational subledger and the movement types it understands.

Movements follow SAP numbering: 103/104 blocked receipt and its reversal, 105/106 release and its
reversal, 124/125 return out of blocked receipt, 122/123 return after release, 555 scrap out of
blocked receipt. Each one moves exactly one net balance of its purchase-order line.
"""

from __future__ import annotations

# movement code -> (balance it moves, sign)
MOVEMENTS: dict[str, tuple[str, int]] = {
    "103": ("103_net", 1),
    "104": ("103_net", -1),
    "105": ("105_net", 1),
    "106": ("105_net", -1),
    "124": ("124_net", 1),
    "125": ("124_net", -1),
    "122": ("122_net", 1),
    "123": ("122_net", -1),
    "555": ("555_net", 1),  # scrapped out of blocked receipt
}

SUBLEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS purchase_order_headers (
    po_number TEXT PRIMARY KEY,
    supplier_tax_id TEXT NOT NULL,
    currency TEXT NOT NULL,
    status TEXT NOT NULL,
    erp_external_id TEXT
);
CREATE TABLE IF NOT EXISTS purchase_orders (
    po_number TEXT NOT NULL,
    sku TEXT NOT NULL,
    uom_code TEXT NOT NULL,
    ordered_qty TEXT NOT NULL,
    unit_price_minor INTEGER NOT NULL,
    PRIMARY KEY (po_number, sku)
);
CREATE TABLE IF NOT EXISTS physical_movements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    po_number TEXT NOT NULL,
    delivery_id TEXT NOT NULL,
    sku TEXT NOT NULL,
    uom_code TEXT NOT NULL,
    movement_code TEXT NOT NULL,
    qty_decimal TEXT NOT NULL,
    unit_cost_minor INTEGER NOT NULL,
    counter_badge_id TEXT,
    source_site_id TEXT,
    source_seq_no INTEGER,
    ts_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS vendor_bills (
    bill_key TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL,
    erp_external_ref TEXT NOT NULL,
    po_number TEXT NOT NULL,
    supplier_tax_id TEXT NOT NULL,
    doc_number TEXT NOT NULL,
    sku TEXT NOT NULL,
    uom_code TEXT NOT NULL,
    qty_decimal TEXT NOT NULL,
    unit_price_minor INTEGER NOT NULL,
    amount_minor INTEGER NOT NULL,
    currency TEXT NOT NULL,
    status TEXT NOT NULL,
    source_document_sha256 TEXT,
    ts_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS vendor_bills_by_key ON vendor_bills (idempotency_key);
"""
