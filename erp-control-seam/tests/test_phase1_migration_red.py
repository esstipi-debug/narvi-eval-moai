"""Phase 1 Red-Before-Green SQLite schema migration harness for erp-control-seam."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from erp_control_seam.tx import open_wal


def _create_legacy_v1_db(db_path: Path) -> sqlite3.Connection:
    conn, _ = open_wal(db_path)
    conn.executescript(
        """
        CREATE TABLE pending_items (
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
        );

        CREATE TABLE t1_exposure_ledger (
            idempotency_key TEXT PRIMARY KEY,
            exposure_minor INTEGER NOT NULL,
            cleared_at_epoch REAL NOT NULL,
            cleared_at_utc TEXT NOT NULL
        );
        """
    )
    conn.execute(
        "INSERT INTO pending_items ("
        "record_id, idempotency_key, erp_external_ref, operation, po_number, status, "
        "staged_json, breaches_json, min_review_seconds, computed_exposure_minor, owner_only, "
        "created_at_utc"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "pend-v1-001",
            "idem-v1-001",
            "erp-ref-v1-001",
            "CREATE_DRAFT_PO",
            "PO-LEGACY-1",
            "PENDING",
            '{"idempotency_key":"idem-v1-001"}',
            '["EXPOSURE_CAP"]',
            5,
            12500,
            0,
            "2026-11-01T00:00:00+00:00",
        ),
    )
    conn.execute(
        "INSERT INTO t1_exposure_ledger (idempotency_key, exposure_minor, cleared_at_epoch, cleared_at_utc) "
        "VALUES (?, ?, ?, ?)",
        ("idem-t1-001", 4200, 1793491200.0, "2026-11-01T00:00:00+00:00"),
    )
    return conn


def test_migration_module_exports_runner_and_helpers() -> None:
    from erp_control_seam.migrations import (
        MigrationRunner,
        downgrade_database,
        get_schema_version,
        upgrade_database,
    )

    assert MigrationRunner is not None
    assert callable(get_schema_version)
    assert callable(upgrade_database)
    assert callable(downgrade_database)


def test_upgrade_legacy_v1_db_preserves_rows_and_populates_schema_migrations(tmp_path: Path) -> None:
    from erp_control_seam.migrations import (
        MigrationRunner,
        downgrade_database,
        get_schema_version,
        upgrade_database,
    )

    db_path = tmp_path / "legacy_v1.sqlite3"
    conn = _create_legacy_v1_db(db_path)
    try:
        assert get_schema_version(conn) <= 1

        upgrade_database(conn)

        assert get_schema_version(conn) >= 2
        applied_rows = conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
        assert len(applied_rows) >= 1

        pending_cols = {row[1] for row in conn.execute("PRAGMA table_info(pending_items)")}
        assert {"initiator_id", "sod_override_reason"} <= pending_cols

        ledger_cols = {row[1] for row in conn.execute("PRAGMA table_info(t1_exposure_ledger)")}
        assert {"operation", "supplier_tax_id", "currency"} <= ledger_cols

        pending_row = conn.execute(
            "SELECT record_id, idempotency_key, po_number, computed_exposure_minor "
            "FROM pending_items WHERE record_id = ?",
            ("pend-v1-001",),
        ).fetchone()
        assert pending_row == ("pend-v1-001", "idem-v1-001", "PO-LEGACY-1", 12500)

        ledger_row = conn.execute(
            "SELECT idempotency_key, exposure_minor FROM t1_exposure_ledger WHERE idempotency_key = ?",
            ("idem-t1-001",),
        ).fetchone()
        assert ledger_row == ("idem-t1-001", 4200)

        # Idempotent re-run via MigrationRunner preserves version and rows.
        runner = MigrationRunner(conn)
        assert runner is not None
        upgrade_database(conn)
        assert conn.execute("SELECT COUNT(*) FROM pending_items").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM t1_exposure_ledger").fetchone()[0] == 1

        # Downgrade back to legacy v1 target version.
        downgrade_database(conn, target_version=1)
        assert get_schema_version(conn) <= 1
        assert conn.execute(
            "SELECT record_id, computed_exposure_minor FROM pending_items WHERE record_id = ?",
            ("pend-v1-001",),
        ).fetchone() == ("pend-v1-001", 12500)
        assert conn.execute(
            "SELECT idempotency_key, exposure_minor FROM t1_exposure_ledger WHERE idempotency_key = ?",
            ("idem-t1-001",),
        ).fetchone() == ("idem-t1-001", 4200)
    finally:
        conn.close()
