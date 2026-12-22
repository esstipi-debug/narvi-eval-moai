"""The canonical Level-0 schema: one STRICT SQLite table per export kind, the rejections, the run's facts.

STRICT tables refuse a REAL in an INTEGER column, so a float cannot slip in. Quantities are integer
ten-thousandths (`qty_e4`), unit prices integer millionths of the major unit (`unit_price_e6`), and
amounts integer minor units of their currency (`amount_minor`). Dates are ISO `YYYY-MM-DD` text.

An agreed price (`l0_agreed_prices`) is one row of the agreed-price export, keyed by that row: it
belongs to no document whose lines must add up. A validity left blank is NULL, open on that side.

SAP-style views (`po_items`, `gl_inventory_adjustments`) and empty site tables let
`sql_audit.run_fail_closed_sql_audit` run over a normalized export unchanged. That legacy adapter
divides quantities in SQL, so its coverage rule reads `ordered_qty` as a REAL: the one place a
float appears, and only in that legacy rule. ERP exports carry no scale telemetry and no blind
counts, so its first two assertions report every adjustment as unproven: they fail closed.
Inventory adjustments are mapped to movement type 701 (an inventory difference), which keeps them
in the scope of both.
"""

from __future__ import annotations

import sqlite3

from ...tx import DbTarget, open_wal

SCHEMA = """
CREATE TABLE IF NOT EXISTS l0_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT;
CREATE TABLE IF NOT EXISTS l0_po_lines (
    po_key TEXT NOT NULL, line_no INTEGER NOT NULL, document_number TEXT, vendor_key TEXT NOT NULL,
    sku TEXT NOT NULL, qty_e4 INTEGER NOT NULL, unit_price_e6 INTEGER NOT NULL, amount_minor INTEGER NOT NULL,
    currency TEXT NOT NULL, created_date TEXT NOT NULL, site_id TEXT, status TEXT,
    source TEXT NOT NULL, source_row INTEGER NOT NULL, PRIMARY KEY (po_key, line_no)
) STRICT;
CREATE TABLE IF NOT EXISTS l0_receipt_lines (
    receipt_key TEXT NOT NULL, line_no INTEGER NOT NULL, po_key TEXT, vendor_key TEXT, sku TEXT NOT NULL,
    qty_e4 INTEGER NOT NULL, received_date TEXT NOT NULL, site_id TEXT,
    source TEXT NOT NULL, source_row INTEGER NOT NULL, PRIMARY KEY (receipt_key, line_no)
) STRICT;
CREATE TABLE IF NOT EXISTS l0_bill_lines (
    bill_key TEXT NOT NULL, line_no INTEGER NOT NULL, vendor_key TEXT NOT NULL, bill_number TEXT NOT NULL,
    po_key TEXT, sku TEXT, qty_e4 INTEGER, unit_price_e6 INTEGER, amount_minor INTEGER NOT NULL,
    currency TEXT NOT NULL, bill_date TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('LIVE', 'VOIDED')),
    source TEXT NOT NULL, source_row INTEGER NOT NULL, PRIMARY KEY (bill_key, line_no)
) STRICT;
CREATE TABLE IF NOT EXISTS l0_adjustment_lines (
    adjustment_key TEXT NOT NULL, line_no INTEGER NOT NULL, sku TEXT NOT NULL, qty_e4 INTEGER NOT NULL,
    adjusted_date TEXT NOT NULL, reason TEXT, posted_by TEXT, site_id TEXT,
    source TEXT NOT NULL, source_row INTEGER NOT NULL, PRIMARY KEY (adjustment_key, line_no)
) STRICT;
CREATE TABLE IF NOT EXISTS l0_agreed_prices (
    agreement_key TEXT, vendor_key TEXT NOT NULL, sku TEXT NOT NULL, unit_price_e6 INTEGER NOT NULL,
    currency TEXT NOT NULL, valid_from TEXT, valid_to TEXT,
    source TEXT NOT NULL, source_row INTEGER NOT NULL, PRIMARY KEY (source, source_row),
    CHECK (valid_from IS NULL OR valid_to IS NULL OR valid_from <= valid_to)
) STRICT;
CREATE TABLE IF NOT EXISTS l0_approval_steps (
    step_key TEXT NOT NULL, po_key TEXT, sku TEXT,
    step_class TEXT CHECK (
        step_class IS NULL
        OR step_class IN ('APPROVAL_QUEUE', 'HANDOFF_WAIT', 'CONTRACTUAL_TERM', 'SYSTEM_PAUSE')
    ),
    started_at_utc TEXT NOT NULL, ended_at_utc TEXT NOT NULL,
    elapsed_seconds INTEGER NOT NULL CHECK (elapsed_seconds >= 0),
    actor_key TEXT, calendar TEXT,
    source TEXT NOT NULL, source_row INTEGER NOT NULL, PRIMARY KEY (source, source_row)
) STRICT;
CREATE TABLE IF NOT EXISTS l0_rejections (
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, source TEXT NOT NULL, source_row INTEGER NOT NULL,
    column_name TEXT NOT NULL, code TEXT NOT NULL, detail TEXT NOT NULL, document_key TEXT
) STRICT;

CREATE VIEW IF NOT EXISTS po_items AS
    SELECT po_key AS po_number, sku, COALESCE(site_id, 'UNKNOWN_SITE') AS site_id,
           qty_e4 / 10000.0 AS ordered_qty, created_date
    FROM l0_po_lines;
CREATE VIEW IF NOT EXISTS gl_inventory_adjustments AS
    SELECT adjustment_key || ':' || line_no AS doc_id, '701' AS movement_type, adjusted_date AS posting_date,
           posted_by AS posting_user
    FROM l0_adjustment_lines;
CREATE TABLE IF NOT EXISTS site_scrap_telemetry (
    transaction_id TEXT PRIMARY KEY, doc_id_ref TEXT NOT NULL, is_cryptographically_verified INTEGER,
    scale_weight_divergence_pct REAL
);
CREATE TABLE IF NOT EXISTS site_blind_counts (
    doc_id_ref TEXT PRIMARY KEY, blind_token_hash TEXT, counter_user_badge TEXT, is_system_stock_revealed INTEGER
);
CREATE TABLE IF NOT EXISTS demand_baselines (
    sku TEXT NOT NULL, site_id TEXT NOT NULL, daily_demand_rate REAL, PRIMARY KEY (sku, site_id)
);
CREATE TABLE IF NOT EXISTS cfo_approvals (
    po_number TEXT NOT NULL, sku TEXT NOT NULL, ed25519_verified INTEGER, PRIMARY KEY (po_number, sku)
);
"""

COLUMNS = {
    "po_lines": (
        "po_key", "line_no", "document_number", "vendor_key", "sku", "qty_e4", "unit_price_e6", "amount_minor",
        "currency", "created_date", "site_id", "status",
    ),
    "receipt_lines": ("receipt_key", "line_no", "po_key", "vendor_key", "sku", "qty_e4", "received_date", "site_id"),
    "bill_lines": (
        "bill_key", "line_no", "vendor_key", "bill_number", "po_key", "sku", "qty_e4", "unit_price_e6",
        "amount_minor", "currency", "bill_date", "status",
    ),
    "adjustment_lines": (
        "adjustment_key", "line_no", "sku", "qty_e4", "adjusted_date", "reason", "posted_by", "site_id",
    ),
    "agreed_prices": ("agreement_key", "vendor_key", "sku", "unit_price_e6", "currency", "valid_from", "valid_to"),
    "approval_steps": (
        "step_key", "po_key", "sku", "step_class", "started_at_utc", "ended_at_utc",
        "elapsed_seconds", "actor_key", "calendar",
    ),
}  # fmt: skip


def open_canonical(db: DbTarget) -> sqlite3.Connection:
    """A connection with the canonical schema in place; the caller closes it."""
    conn, _ = open_wal(db, SCHEMA)
    return conn


def insert_rows(conn: sqlite3.Connection, kind: str, rows: list[dict]) -> None:
    columns = (*COLUMNS[kind], "source", "source_row")
    placeholders = ", ".join("?" for _ in columns)
    conn.executemany(
        f"INSERT INTO l0_{kind} ({', '.join(columns)}) VALUES ({placeholders})",  # noqa: S608  (fixed column lists)
        [tuple(row[column] for column in columns) for row in rows],
    )
