"""Tests for deterministic, versioned, idempotent SQLite migrations in erp-control-seam."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from erp_control_seam.autonomy import AutonomyController
from erp_control_seam.charter import OperationEnvelope, SignedCharter
from erp_control_seam.crypto import KeyPair, PublicKeyRegistry
from erp_control_seam.governance import ApprovalQueue
from erp_control_seam.migrations import (
    DEFAULT_MIGRATIONS,
    Migration,
    MigrationRunner,
    downgrade_database,
    get_schema_version,
    upgrade_database,
)
from erp_control_seam.subledger import MasterCatalog, OperationalSubledger, SkuMaster
from erp_control_seam.tx import open_wal, sqlite_tx
from erp_control_seam.wire import LedgerOperation


def _make_auth_setup():
    cfo = KeyPair.generate("cfo@mig.test")
    buyer = KeyPair.generate("buyer@mig.test")
    exec_keys = PublicKeyRegistry()
    exec_keys.register_keypair(cfo)
    approver_keys = PublicKeyRegistry()
    approver_keys.register_keypair(cfo)
    approver_keys.register_keypair(buyer)
    charter = SignedCharter.mint(
        executive_keypair=cfo,
        charter_id="CH-MIG",
        version=1,
        max_loss_minor=100_000,
        min_review_seconds=5,
        signers=[cfo.principal_id, buyer.principal_id],
        envelopes=[
            OperationEnvelope(LedgerOperation.CREATE_DRAFT_PO, buyer.principal_id, 50_000, 5, True),
            OperationEnvelope(LedgerOperation.POST_VENDOR_BILL, cfo.principal_id, 50_000, 5, False),
        ],
    )
    catalog = MasterCatalog()
    catalog.add_sku(SkuMaster("SKU-1", "EA", 1_000, 500))
    catalog.add_supplier("76.111.111-1", "Alpha")
    return exec_keys, approver_keys, charter, catalog


def test_fresh_db_upgrades_to_v2_and_is_idempotent(tmp_path: Path) -> None:
    conn, _ = open_wal(tmp_path / "fresh.sqlite3")
    try:
        assert get_schema_version(conn) == 0
        assert upgrade_database(conn, target_version=2) == [1, 2]
        assert get_schema_version(conn) == 2
        assert upgrade_database(conn) == [3]
        assert get_schema_version(conn) == 3
        assert upgrade_database(conn) == []

        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert {
            "schema_migrations",
            "purchase_order_headers",
            "purchase_orders",
            "physical_movements",
            "vendor_bills",
            "pending_items",
            "used_nonces",
            "review_telemetry",
            "t1_exposure_ledger",
            "t1_supplier_sku_ledger",
            "charter_anchors",
        } <= tables

        idxs = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert {"vendor_bills_by_key", "idx_t1_exposure_envelope", "idx_t1_sup_sku_active"} <= idxs
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("table", "expected_cols"),
    [
        ("schema_migrations", {"version", "name", "applied_at", "checksum"}),
        ("purchase_order_headers", {"po_number", "supplier_tax_id", "currency", "status", "erp_external_id"}),
        ("purchase_orders", {"po_number", "sku", "uom_code", "ordered_qty", "unit_price_minor"}),
        (
            "physical_movements",
            {
                "id",
                "event_id",
                "po_number",
                "delivery_id",
                "sku",
                "uom_code",
                "movement_code",
                "qty_decimal",
                "unit_cost_minor",
                "counter_badge_id",
                "source_site_id",
                "source_seq_no",
                "ts_utc",
            },
        ),
        (
            "vendor_bills",
            {
                "bill_key",
                "idempotency_key",
                "erp_external_ref",
                "po_number",
                "supplier_tax_id",
                "doc_number",
                "sku",
                "uom_code",
                "qty_decimal",
                "unit_price_minor",
                "amount_minor",
                "currency",
                "status",
                "source_document_sha256",
                "ts_utc",
            },
        ),
        ("pending_items", {"record_id", "initiator_id", "sod_override_reason", "created_at_utc"}),
        ("used_nonces", {"nonce", "principal_id", "purpose", "consumed_at_utc"}),
        ("review_telemetry", {"id", "operation", "principal_id", "decision", "waited_seconds", "ts_utc"}),
        (
            "t1_exposure_ledger",
            {
                "idempotency_key",
                "operation",
                "supplier_tax_id",
                "currency",
                "exposure_minor",
                "cleared_at_epoch",
                "cleared_at_utc",
            },
        ),
        (
            "t1_supplier_sku_ledger",
            {
                "idempotency_key",
                "supplier_tax_id",
                "sku",
                "uom_code",
                "qty_decimal",
                "exposure_minor",
                "status",
                "cleared_at_epoch",
                "cleared_at_utc",
            },
        ),
        ("charter_anchors", {"charter_id", "min_version", "charter_hash", "updated_at_utc"}),
    ],
)
def test_v2_table_columns_match_expected_schema(table: str, expected_cols: set[str]) -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    try:
        upgrade_database(conn)
        cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        assert expected_cols <= cols
    finally:
        conn.close()


def test_downgrade_v2_to_v1_and_v1_to_v0_and_reupgrade_preserves_data(tmp_path: Path) -> None:
    conn, _ = open_wal(tmp_path / "cycle.sqlite3")
    try:
        assert upgrade_database(conn, target_version=1) == [1]
        assert get_schema_version(conn) == 1
        assert "initiator_id" not in {r[1] for r in conn.execute("PRAGMA table_info(pending_items)")}
        assert "operation" not in {r[1] for r in conn.execute("PRAGMA table_info(t1_exposure_ledger)")}

        conn.execute(
            "INSERT INTO pending_items ("
            "record_id, idempotency_key, erp_external_ref, operation, po_number, status, "
            "staged_json, breaches_json, min_review_seconds, computed_exposure_minor, owner_only, created_at_utc"
            ") VALUES ('r1', 'k1', 'e1', 'CREATE_DRAFT_PO', 'PO-1', 'PENDING', '{}', '[]', 5, 1000, 0, '2026-11-28T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO t1_exposure_ledger (idempotency_key, exposure_minor, cleared_at_epoch, cleared_at_utc) "
            "VALUES ('k1', 1000, 10.0, '2026-11-28T00:00:00+00:00')"
        )

        assert upgrade_database(conn, target_version=2) == [2]
        assert get_schema_version(conn) == 2
        assert {"initiator_id", "sod_override_reason"} <= {
            r[1] for r in conn.execute("PRAGMA table_info(pending_items)")
        }

        assert downgrade_database(conn, target_version=1) == [2]
        assert get_schema_version(conn) == 1
        assert downgrade_database(conn, target_version=1) == []
        assert "initiator_id" not in {r[1] for r in conn.execute("PRAGMA table_info(pending_items)")}
        assert "operation" not in {r[1] for r in conn.execute("PRAGMA table_info(t1_exposure_ledger)")}
        assert conn.execute("SELECT po_number FROM pending_items WHERE record_id = 'r1'").fetchone() == ("PO-1",)
        assert conn.execute("SELECT exposure_minor FROM t1_exposure_ledger WHERE idempotency_key = 'k1'").fetchone() == (
            1000,
        )

        assert upgrade_database(conn) == [2, 3]
        assert get_schema_version(conn) == 3
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='t1_supplier_sku_ledger'"
            ).fetchone()
            is not None
        )
        assert downgrade_database(conn, target_version=2) == [3]
        assert get_schema_version(conn) == 2
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='t1_supplier_sku_ledger'"
            ).fetchone()
            is None
        )
        assert upgrade_database(conn) == [3]
        assert get_schema_version(conn) == 3
        assert downgrade_database(conn, target_version=0) == [3, 2, 1]
        assert get_schema_version(conn) == 0
    finally:
        conn.close()


def test_subledger_and_approval_queue_wire_migration_runner_on_shared_conn(tmp_path: Path) -> None:
    exec_keys, approver_keys, charter, catalog = _make_auth_setup()
    conn, _ = open_wal(tmp_path / "shared.sqlite3")
    try:
        ctrl = AutonomyController(conn)
        sub = OperationalSubledger(
            conn,
            catalog=catalog,
            site_gateway_key=b"site-gateway-secret-0123456789ab",
            challenge_secret=b"blind-challenge-secret-987654321",
        )
        assert get_schema_version(conn) == 3

        queue = ApprovalQueue(
            conn,
            charter=charter,
            executive_keys=exec_keys,
            approver_keys=approver_keys,
            autonomy_controller=ctrl,
            clearance_key=b"queue-clearance-secret-012345678",
        )
        assert get_schema_version(conn) == 3
        assert sub.connection is conn
        assert queue.connection is conn
        assert MigrationRunner(conn).applied_versions() == (1, 2, 3)
    finally:
        conn.close()


def test_approval_queue_upgrades_pre_populated_v1_file_and_routes_work(tmp_path: Path) -> None:
    exec_keys, approver_keys, charter, catalog = _make_auth_setup()
    db_path = tmp_path / "legacy_queue.sqlite3"
    conn, _ = open_wal(db_path)
    try:
        upgrade_database(conn, target_version=1)
        conn.execute(
            "INSERT INTO pending_items ("
            "record_id, idempotency_key, erp_external_ref, operation, po_number, status, "
            "staged_json, breaches_json, min_review_seconds, computed_exposure_minor, owner_only, created_at_utc"
            ") VALUES ('pend-old', 'idem-old', 'ref-old', 'CREATE_DRAFT_PO', 'PO-OLD', 'PENDING', "
            "'{}', '[]', 5, 500, 0, '2026-11-28T00:00:00+00:00')"
        )
    finally:
        conn.close()

    conn2, _ = open_wal(db_path)
    try:
        ctrl = AutonomyController(conn2)
        _sub = OperationalSubledger(
            conn2,
            catalog=catalog,
            site_gateway_key=b"site-gateway-secret-0123456789ab",
            challenge_secret=b"blind-challenge-secret-987654321",
        )
        _queue = ApprovalQueue(
            conn2,
            charter=charter,
            executive_keys=exec_keys,
            approver_keys=approver_keys,
            autonomy_controller=ctrl,
            clearance_key=b"queue-clearance-secret-012345678",
        )
        assert get_schema_version(conn2) == 3
        row = conn2.execute("SELECT po_number, initiator_id FROM pending_items WHERE record_id = 'pend-old'").fetchone()
        assert row == ("PO-OLD", None)
    finally:
        conn2.close()


def test_approval_queue_rejects_shared_connection_without_autocommit(tmp_path: Path) -> None:
    exec_keys, approver_keys, charter, _ = _make_auth_setup()
    raw_conn = sqlite3.connect(str(tmp_path / "bad_isolation.sqlite3"))
    try:
        ctrl = AutonomyController(sqlite3.connect(":memory:", isolation_level=None))
        with pytest.raises(ValueError, match="isolation_level=None"):
            ApprovalQueue(
                raw_conn,
                charter=charter,
                executive_keys=exec_keys,
                approver_keys=approver_keys,
                autonomy_controller=ctrl,
                clearance_key=b"queue-clearance-secret-012345678",
            )
    finally:
        raw_conn.close()


def test_migration_runner_joins_enclosing_sqlite_tx_and_rejects_bad_inputs() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    try:
        with sqlite_tx(conn):
            assert upgrade_database(conn) == [1, 2, 3]
            assert get_schema_version(conn) == 3

        with pytest.raises(ValueError, match="out of range"):
            upgrade_database(conn, target_version=99)
        with pytest.raises(ValueError, match="target_version must be >= 0"):
            downgrade_database(conn, target_version=-1)
    finally:
        conn.close()


def test_checksum_tamper_detection_and_atomic_rollback() -> None:
    def up1(c: sqlite3.Connection) -> None:
        c.execute("CREATE TABLE t (x INTEGER PRIMARY KEY)")
        c.execute("INSERT INTO t VALUES (10)")

    def down1(c: sqlite3.Connection) -> None:
        c.execute("DROP TABLE IF EXISTS t")

    def up2_fail(c: sqlite3.Connection) -> None:
        c.execute("INSERT INTO t VALUES (20)")
        raise RuntimeError("migration failure")

    conn = sqlite3.connect(":memory:", isolation_level=None)
    try:
        runner = MigrationRunner(
            conn,
            migrations=(
                Migration(1, "init", up1, down1),
                Migration(2, "fail", up2_fail, lambda c: None),
            ),
        )
        assert runner.upgrade(target_version=1) == [1]
        with pytest.raises(RuntimeError, match="migration failure"):
            runner.upgrade(target_version=2)
        assert runner.current_version() == 1
        assert conn.execute("SELECT x FROM t").fetchall() == [(10,)]

        conn.execute("UPDATE schema_migrations SET checksum = 'bad' WHERE version = 1")
        with pytest.raises(ValueError, match="Checksum mismatch"):
            runner.upgrade()
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("version", "name"),
    [(0, "zero"), (-1, "negative"), (True, "bool_version")],
)
def test_migration_rejects_invalid_version(version: int, name: str) -> None:
    with pytest.raises(ValueError, match="integer >= 1"):
        Migration(version, name, lambda c: None, lambda c: None)


def test_migration_rejects_blank_name_and_duplicate_or_unknown_downgrade() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        Migration(1, "   ", lambda c: None, lambda c: None)

    conn = sqlite3.connect(":memory:", isolation_level=None)
    try:
        with pytest.raises(ValueError, match="Duplicate migration version"):
            MigrationRunner(
                conn,
                migrations=(
                    Migration(1, "a", lambda c: None, lambda c: None),
                    Migration(1, "b", lambda c: None, lambda c: None),
                ),
            )
        r = MigrationRunner(conn)
        assert r.downgrade(target_version=1) == []
        r.upgrade(target_version=2)
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at, checksum) "
            "VALUES (99, 'unknown_future', '2026-11-28T00:00:00+00:00', 'abc')"
        )
        with pytest.raises(ValueError, match="unknown migration version v99"):
            r.downgrade(target_version=1)
    finally:
        conn.close()


def test_default_migrations_order_and_v1_preserves_subledger_rows(tmp_path: Path) -> None:
    assert [m.version for m in DEFAULT_MIGRATIONS] == [1, 2, 3]
    conn, _ = open_wal(tmp_path / "subledger_preserve.sqlite3")
    try:
        upgrade_database(conn, target_version=1)
        conn.execute(
            "INSERT INTO purchase_order_headers (po_number, supplier_tax_id, currency, status) "
            "VALUES ('PO-KEEP', '76.111.111-1', 'USD', 'OPEN')"
        )
        upgrade_database(conn)
        downgrade_database(conn, target_version=1)
        row = conn.execute(
            "SELECT supplier_tax_id, status FROM purchase_order_headers WHERE po_number = 'PO-KEEP'"
        ).fetchone()
        assert row == ("76.111.111-1", "OPEN")
    finally:
        conn.close()
