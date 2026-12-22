"""Tests for versioned, idempotent entity store migrations (up/down & legacy backfill)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from nosilo_core.access import DEFAULT_TENANT
from nosilo_core.entities import (
    EntityStoreError,
    EntityType,
    EntityTypeRegistry,
    SourceRef,
    SqliteEntityStore,
)
from nosilo_core.entities.migrations import Migration, MigrationRunner


def _build_legacy_pre_tenant_db(db_path: Path) -> str:
    legacy_id = "ent-legacy-001"
    fields_blob = (
        '{"code": {"recorded_at": "2026-01-01T00:00:00+00:00", '
        '"source": ["erp", "product.product", "42"], "trust": 1.0, "value": "SKU-LEGACY-1"}}'
    )
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE entity (
                nosilo_id   TEXT NOT NULL PRIMARY KEY,
                entity_type TEXT NOT NULL,
                created_at  TEXT NOT NULL
            );
            CREATE TABLE entity_version (
                version_id    TEXT PRIMARY KEY,
                nosilo_id     TEXT NOT NULL,
                entity_type   TEXT NOT NULL,
                version       INTEGER NOT NULL,
                fields_json   TEXT NOT NULL,
                valid_from    TEXT NOT NULL,
                recorded_at   TEXT NOT NULL,
                change_reason TEXT NOT NULL DEFAULT '',
                UNIQUE (nosilo_id, version)
            );
            CREATE TABLE entity_xref (
                source_system TEXT NOT NULL,
                source_entity TEXT NOT NULL,
                source_id     TEXT NOT NULL,
                nosilo_id     TEXT NOT NULL,
                confidence    REAL NOT NULL,
                method        TEXT NOT NULL,
                recorded_at   TEXT NOT NULL,
                PRIMARY KEY (source_system, source_entity, source_id)
            );
            CREATE TABLE entity_natural_key (
                entity_type TEXT NOT NULL,
                key_name    TEXT NOT NULL,
                key_value   TEXT NOT NULL,
                nosilo_id   TEXT NOT NULL,
                PRIMARY KEY (entity_type, key_name, key_value)
            );
            """
        )
        conn.execute(
            "INSERT INTO entity (nosilo_id, entity_type, created_at) VALUES (?, ?, ?)",
            (legacy_id, "widget", "2026-01-01T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO entity_version "
            "(version_id, nosilo_id, entity_type, version, fields_json, valid_from, recorded_at, change_reason) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "ver-legacy-001",
                legacy_id,
                "widget",
                1,
                fields_blob,
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00",
                "initial",
            ),
        )
        conn.execute(
            "INSERT INTO entity_xref "
            "(source_system, source_entity, source_id, nosilo_id, confidence, method, recorded_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("erp", "product.product", "42", legacy_id, 1.0, "minted", "2026-01-01T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO entity_natural_key (entity_type, key_name, key_value, nosilo_id) VALUES (?, ?, ?, ?)",
            ("widget", "code", "SKU-LEGACY-1", legacy_id),
        )
        conn.commit()
    finally:
        conn.close()
    return legacy_id


def _registry() -> EntityTypeRegistry:
    reg = EntityTypeRegistry()
    reg.register(EntityType(name="widget", natural_keys=("code",)))
    return reg


def test_auto_migrate_false_rejects_pre_tenant_db_while_true_preserves_all_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_entities.sqlite3"
    legacy_id = _build_legacy_pre_tenant_db(db_path)

    with pytest.raises(EntityStoreError, match="pre-tenant"):
        SqliteEntityStore(_registry(), db_path, auto_migrate=False)

    store = SqliteEntityStore(_registry(), db_path, auto_migrate=True)
    try:
        assert store.resolve_source(SourceRef("erp", "product.product", "42")) == legacy_id
        assert store.find_by_natural_key("widget", "code", "SKU-LEGACY-1") == legacy_id
        current = store.current(legacy_id)
        assert current is not None
        assert current.attributes["code"] == "SKU-LEGACY-1"

        rows = store._conn.execute("SELECT version, name, checksum FROM schema_migrations ORDER BY version").fetchall()
        assert [r["version"] for r in rows] == [1, 2]
        assert all(len(r["checksum"]) == 64 for r in rows)

        for table in ("entity", "entity_version", "entity_xref", "entity_natural_key"):
            cols = {row["name"] for row in store._conn.execute(f"PRAGMA table_info({table})")}
            assert "tenant" in cols
            tenants = {row["tenant"] for row in store._conn.execute(f"SELECT DISTINCT tenant FROM {table}")}
            assert tenants == {DEFAULT_TENANT}
    finally:
        store.close()


def test_upgrade_and_downgrade_are_idempotent_and_preserve_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "mig_cycle.sqlite3"
    legacy_id = _build_legacy_pre_tenant_db(db_path)

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        runner = MigrationRunner(conn)
        assert runner.current_version() == 0
        assert runner.upgrade() == [1, 2]
        assert runner.current_version() == 2
        # Idempotent re-run applies nothing
        assert runner.upgrade() == []
        assert runner.current_version() == 2

        ver_cols_v2 = {r["name"] for r in conn.execute("PRAGMA table_info(entity_version)")}
        assert "provenance_taint" in ver_cols_v2
        meta_rows = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM entity_schema_meta")}
        assert meta_rows["entity_schema_version"] == "2"

        # Downgrade v2 -> v1 preserves entity rows and removes v2 table/column
        assert runner.downgrade(1) == [2]
        assert runner.current_version() == 1
        assert runner.downgrade(1) == []

        ver_cols_v1 = {r["name"] for r in conn.execute("PRAGMA table_info(entity_version)")}
        assert "provenance_taint" not in ver_cols_v1
        meta_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entity_schema_meta'"
        ).fetchone()
        assert meta_table is None
        assert conn.execute("SELECT nosilo_id FROM entity WHERE nosilo_id = ?", (legacy_id,)).fetchone()[0] == legacy_id

        # Re-upgrade back to v2
        assert runner.upgrade() == [2]
        assert runner.current_version() == 2

        # Downgrade all the way to v0
        assert runner.downgrade(0) == [2, 1]
        assert runner.current_version() == 0
        remaining_tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if r[0] != "schema_migrations"
        }
        assert remaining_tables == set()
    finally:
        conn.close()


def test_failed_migration_rolls_back_atomically() -> None:
    def ok_up(c: sqlite3.Connection) -> None:
        c.execute("CREATE TABLE probe_tbl (id INTEGER PRIMARY KEY)")
        c.execute("INSERT INTO probe_tbl VALUES (1)")

    def ok_down(c: sqlite3.Connection) -> None:
        c.execute("DROP TABLE IF EXISTS probe_tbl")

    def bad_up(c: sqlite3.Connection) -> None:
        c.execute("INSERT INTO probe_tbl VALUES (2)")
        raise RuntimeError("boom during v2")

    conn = sqlite3.connect(":memory:")
    try:
        runner = MigrationRunner(
            conn,
            migrations=(
                Migration(1, "init_probe", ok_up, ok_down),
                Migration(2, "failing_step", bad_up, lambda c: None),
            ),
        )
        assert runner.upgrade(target_version=1) == [1]
        with pytest.raises(RuntimeError, match="boom during v2"):
            runner.upgrade(target_version=2)
        assert runner.current_version() == 1
        assert [r[0] for r in conn.execute("SELECT id FROM probe_tbl").fetchall()] == [1]
    finally:
        conn.close()
