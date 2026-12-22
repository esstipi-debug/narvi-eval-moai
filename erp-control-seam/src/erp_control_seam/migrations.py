"""Deterministic, versioned, idempotent SQLite migrations for erp-control-seam."""

from __future__ import annotations

import hashlib
import inspect
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from .tx import ensure_column, sqlite_tx

SCHEMA_MIGRATIONS_TABLE = "schema_migrations"

_V1_DDL_STATEMENTS: tuple[str, ...] = (
    # Subledger baseline (subledger_schema.py)
    """
    CREATE TABLE IF NOT EXISTS purchase_order_headers (
        po_number TEXT PRIMARY KEY,
        supplier_tax_id TEXT NOT NULL,
        currency TEXT NOT NULL,
        status TEXT NOT NULL,
        erp_external_id TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS purchase_orders (
        po_number TEXT NOT NULL,
        sku TEXT NOT NULL,
        uom_code TEXT NOT NULL,
        ordered_qty TEXT NOT NULL,
        unit_price_minor INTEGER NOT NULL,
        PRIMARY KEY (po_number, sku)
    )
    """,
    """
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
    )
    """,
    """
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
    )
    """,
    "CREATE INDEX IF NOT EXISTS vendor_bills_by_key ON vendor_bills (idempotency_key)",
    # Governance baseline (pre-v2 columns)
    """
    CREATE TABLE IF NOT EXISTS pending_items (
        record_id TEXT PRIMARY KEY,
        idempotency_key TEXT NOT NULL UNIQUE,
        erp_external_ref TEXT NOT NULL,
        operation TEXT NOT NULL,
        po_number TEXT NOT NULL,
        status TEXT NOT NULL,
        staged_json TEXT NOT NULL,
        breaches_json TEXT NOT NULL,
        min_review_seconds INTEGER NOT NULL,
        computed_exposure_minor INTEGER NOT NULL,
        owner_only INTEGER NOT NULL,
        source_document_sha256 TEXT,
        opened_by TEXT,
        opened_at_utc TEXT,
        resolved_by TEXT,
        resolved_at_utc TEXT,
        reason_code TEXT,
        auth_mode TEXT,
        signature_ed25519 TEXT,
        nonce TEXT,
        issued_at_utc TEXT,
        expires_at_utc TEXT,
        charter_hash_sha256 TEXT,
        queue_clearance_mac TEXT,
        command_json TEXT,
        reject_signature_ed25519 TEXT,
        reject_nonce TEXT,
        applying_started_epoch REAL,
        lease_token INTEGER,
        created_at_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS used_nonces (
        nonce TEXT PRIMARY KEY,
        principal_id TEXT NOT NULL,
        purpose TEXT NOT NULL,
        auth_mode TEXT,
        signature_ed25519 TEXT,
        issued_at_utc TEXT NOT NULL,
        expires_at_utc TEXT NOT NULL,
        charter_hash_sha256 TEXT,
        source_document_sha256 TEXT,
        queue_clearance_mac TEXT,
        consumed_at_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS review_telemetry (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        operation TEXT NOT NULL,
        principal_id TEXT NOT NULL,
        decision TEXT NOT NULL,
        waited_seconds REAL NOT NULL,
        min_review_seconds INTEGER NOT NULL,
        ts_epoch REAL NOT NULL,
        ts_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS t1_exposure_ledger (
        idempotency_key TEXT PRIMARY KEY,
        exposure_minor INTEGER NOT NULL,
        cleared_at_epoch REAL NOT NULL,
        cleared_at_utc TEXT NOT NULL
    )
    """,
    # Charter anchors (charter.py)
    """
    CREATE TABLE IF NOT EXISTS charter_anchors (
        charter_id TEXT PRIMARY KEY,
        min_version INTEGER NOT NULL,
        charter_hash TEXT NOT NULL,
        updated_at_utc TEXT NOT NULL
    )
    """,
)

_V1_TABLES_DROP_ORDER: tuple[str, ...] = (
    "charter_anchors",
    "t1_exposure_ledger",
    "review_telemetry",
    "used_nonces",
    "pending_items",
    "vendor_bills",
    "physical_movements",
    "purchase_orders",
    "purchase_order_headers",
)

_V1_PENDING_ITEMS_COLS = (
    "record_id, idempotency_key, erp_external_ref, operation, po_number, status, "
    "staged_json, breaches_json, min_review_seconds, computed_exposure_minor, owner_only, "
    "source_document_sha256, opened_by, opened_at_utc, resolved_by, resolved_at_utc, "
    "reason_code, auth_mode, signature_ed25519, nonce, issued_at_utc, expires_at_utc, "
    "charter_hash_sha256, queue_clearance_mac, command_json, reject_signature_ed25519, "
    "reject_nonce, applying_started_epoch, lease_token, created_at_utc"
)


@dataclass(frozen=True)
class Migration:
    """One deterministic, reversible SQLite schema migration."""

    version: int
    name: str
    up: Callable[[sqlite3.Connection], None]
    down: Callable[[sqlite3.Connection], None]

    def __post_init__(self) -> None:
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise ValueError(f"Migration version must be an integer >= 1, got {self.version!r}")
        if not self.name or not self.name.strip():
            raise ValueError("Migration name must be non-empty")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _migration_checksum(migration: Migration) -> str:
    parts = [str(migration.version), migration.name]
    for fn in (migration.up, migration.down):
        try:
            parts.append(inspect.getsource(fn))
        except OSError:
            parts.append(getattr(fn, "__name__", repr(fn)))
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _v1_up(conn: sqlite3.Connection) -> None:
    """Create baseline subledger, governance, and charter_anchors tables idempotently."""
    for stmt in _V1_DDL_STATEMENTS:
        conn.execute(stmt)


def _v1_down(conn: sqlite3.Connection) -> None:
    """Drop baseline v1 tables cleanly."""
    conn.execute("DROP INDEX IF EXISTS vendor_bills_by_key")
    for table in _V1_TABLES_DROP_ORDER:
        conn.execute(f"DROP TABLE IF EXISTS {table}")


def _v2_up(conn: sqlite3.Connection) -> None:
    """Lossless additive upgrade adding SoD columns and T1 envelope ledger index."""
    ensure_column(conn, "pending_items", "initiator_id", "TEXT")
    ensure_column(conn, "pending_items", "sod_override_reason", "TEXT")
    ensure_column(conn, "t1_exposure_ledger", "operation", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "t1_exposure_ledger", "supplier_tax_id", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "t1_exposure_ledger", "currency", "TEXT NOT NULL DEFAULT ''")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_t1_exposure_envelope "
        "ON t1_exposure_ledger(operation, supplier_tax_id, currency, cleared_at_epoch)"
    )


def _v2_down(conn: sqlite3.Connection) -> None:
    """Rebuild pending_items & t1_exposure_ledger back to v1 columns preserving all rows."""
    conn.execute("DROP INDEX IF EXISTS idx_t1_exposure_envelope")

    if _table_exists(conn, "pending_items") and (
        {"initiator_id", "sod_override_reason"} & _table_columns(conn, "pending_items")
    ):
        conn.execute(
            """
            CREATE TABLE pending_items__v1_rebuild (
                record_id TEXT PRIMARY KEY,
                idempotency_key TEXT NOT NULL UNIQUE,
                erp_external_ref TEXT NOT NULL,
                operation TEXT NOT NULL,
                po_number TEXT NOT NULL,
                status TEXT NOT NULL,
                staged_json TEXT NOT NULL,
                breaches_json TEXT NOT NULL,
                min_review_seconds INTEGER NOT NULL,
                computed_exposure_minor INTEGER NOT NULL,
                owner_only INTEGER NOT NULL,
                source_document_sha256 TEXT,
                opened_by TEXT,
                opened_at_utc TEXT,
                resolved_by TEXT,
                resolved_at_utc TEXT,
                reason_code TEXT,
                auth_mode TEXT,
                signature_ed25519 TEXT,
                nonce TEXT,
                issued_at_utc TEXT,
                expires_at_utc TEXT,
                charter_hash_sha256 TEXT,
                queue_clearance_mac TEXT,
                command_json TEXT,
                reject_signature_ed25519 TEXT,
                reject_nonce TEXT,
                applying_started_epoch REAL,
                lease_token INTEGER,
                created_at_utc TEXT NOT NULL
            )
            """
        )
        conn.execute(
            f"INSERT INTO pending_items__v1_rebuild ({_V1_PENDING_ITEMS_COLS}) "  # noqa: S608
            f"SELECT {_V1_PENDING_ITEMS_COLS} FROM pending_items"
        )
        conn.execute("DROP TABLE pending_items")
        conn.execute("ALTER TABLE pending_items__v1_rebuild RENAME TO pending_items")

    if _table_exists(conn, "t1_exposure_ledger") and (
        {"operation", "supplier_tax_id", "currency"} & _table_columns(conn, "t1_exposure_ledger")
    ):
        conn.execute(
            """
            CREATE TABLE t1_exposure_ledger__v1_rebuild (
                idempotency_key TEXT PRIMARY KEY,
                exposure_minor INTEGER NOT NULL,
                cleared_at_epoch REAL NOT NULL,
                cleared_at_utc TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO t1_exposure_ledger__v1_rebuild "
            "(idempotency_key, exposure_minor, cleared_at_epoch, cleared_at_utc) "
            "SELECT idempotency_key, exposure_minor, cleared_at_epoch, cleared_at_utc "
            "FROM t1_exposure_ledger"
        )
        conn.execute("DROP TABLE t1_exposure_ledger")
        conn.execute("ALTER TABLE t1_exposure_ledger__v1_rebuild RENAME TO t1_exposure_ledger")


def _v3_up(conn: sqlite3.Connection) -> None:
    """Create per-(supplier_tax_id, sku) rolling T1 cap ledger and active index."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS t1_supplier_sku_ledger (
            idempotency_key TEXT NOT NULL,
            supplier_tax_id TEXT NOT NULL,
            sku TEXT NOT NULL,
            uom_code TEXT NOT NULL,
            qty_decimal TEXT NOT NULL,
            exposure_minor INTEGER NOT NULL,
            status TEXT NOT NULL,
            cleared_at_epoch REAL NOT NULL,
            cleared_at_utc TEXT NOT NULL,
            PRIMARY KEY (idempotency_key, sku)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_t1_sup_sku_active "
        "ON t1_supplier_sku_ledger (supplier_tax_id, sku, status, cleared_at_epoch)"
    )


def _v3_down(conn: sqlite3.Connection) -> None:
    """Drop per-(supplier_tax_id, sku) T1 cap ledger and index."""
    conn.execute("DROP INDEX IF EXISTS idx_t1_sup_sku_active")
    conn.execute("DROP TABLE IF EXISTS t1_supplier_sku_ledger")


DEFAULT_MIGRATIONS: tuple[Migration, ...] = (
    Migration(version=1, name="baseline_subledger_governance_charter", up=_v1_up, down=_v1_down),
    Migration(version=2, name="governance_sod_and_t1_envelope_columns", up=_v2_up, down=_v2_down),
    Migration(version=3, name="t1_supplier_sku_ledger", up=_v3_up, down=_v3_down),
)


class MigrationRunner:
    """Transactional, checksum-verified, idempotent SQLite migration runner."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        migrations: Sequence[Migration] | None = None,
    ) -> None:
        self._conn = conn
        ordered = tuple(sorted(DEFAULT_MIGRATIONS if migrations is None else migrations, key=lambda m: m.version))
        seen: set[int] = set()
        for mig in ordered:
            if mig.version in seen:
                raise ValueError(f"Duplicate migration version {mig.version}")
            seen.add(mig.version)
        self._migrations = ordered
        self._by_version = {mig.version: mig for mig in ordered}

    def _ensure_migrations_table(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                applied_at TEXT NOT NULL,
                checksum TEXT NOT NULL
            )
            """
        )

    def current_version(self) -> int:
        if not _table_exists(self._conn, SCHEMA_MIGRATIONS_TABLE):
            return 0
        row = self._conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
        return int(row[0]) if row is not None else 0

    def applied_versions(self) -> tuple[int, ...]:
        if not _table_exists(self._conn, SCHEMA_MIGRATIONS_TABLE):
            return ()
        rows = self._conn.execute("SELECT version FROM schema_migrations ORDER BY version ASC").fetchall()
        return tuple(int(r[0]) for r in rows)

    def upgrade(self, target_version: int | None = None) -> list[int]:
        if not self._migrations:
            return []
        max_version = self._migrations[-1].version
        target = max_version if target_version is None else target_version
        if target < 0 or target > max_version:
            raise ValueError(f"target_version {target} out of range [0, {max_version}]")

        with sqlite_tx(self._conn):
            self._ensure_migrations_table()
            applied_rows = {
                int(r[0]): (str(r[1]), str(r[2]), str(r[3]))
                for r in self._conn.execute(
                    "SELECT version, name, applied_at, checksum FROM schema_migrations ORDER BY version ASC"
                ).fetchall()
            }
            for ver, (name, _, checksum) in applied_rows.items():
                mig = self._by_version.get(ver)
                if mig is not None and _migration_checksum(mig) != checksum:
                    raise ValueError(f"Checksum mismatch for applied migration v{ver} ({name})")

            applied_now: list[int] = []
            for mig in self._migrations:
                if mig.version > target or mig.version in applied_rows:
                    continue
                mig.up(self._conn)
                self._conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at, checksum) VALUES (?, ?, ?, ?)",
                    (mig.version, mig.name, _utc_now_iso(), _migration_checksum(mig)),
                )
                applied_now.append(mig.version)
            return applied_now

    def downgrade(self, target_version: int = 1) -> list[int]:
        if target_version < 0:
            raise ValueError(f"target_version must be >= 0, got {target_version}")
        if not _table_exists(self._conn, SCHEMA_MIGRATIONS_TABLE):
            return []

        with sqlite_tx(self._conn):
            applied = [
                int(r[0])
                for r in self._conn.execute(
                    "SELECT version FROM schema_migrations WHERE version > ? ORDER BY version DESC",
                    (target_version,),
                ).fetchall()
            ]
            rolled_back: list[int] = []
            for ver in applied:
                mig = self._by_version.get(ver)
                if mig is None:
                    raise ValueError(f"Cannot downgrade unknown migration version v{ver}")
                mig.down(self._conn)
                self._conn.execute("DELETE FROM schema_migrations WHERE version = ?", (ver,))
                rolled_back.append(ver)
            return rolled_back


def get_schema_version(conn: sqlite3.Connection) -> int:
    """Return the highest applied migration version in `conn`, or 0 if uninitialized."""
    return MigrationRunner(conn).current_version()


def upgrade_database(conn: sqlite3.Connection, *, target_version: int | None = None) -> list[int]:
    """Upgrade `conn` transactionally to `target_version` (latest by default)."""
    return MigrationRunner(conn).upgrade(target_version=target_version)


def downgrade_database(conn: sqlite3.Connection, *, target_version: int = 1) -> list[int]:
    """Downgrade `conn` transactionally down to `target_version`."""
    return MigrationRunner(conn).downgrade(target_version=target_version)
