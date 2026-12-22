"""Deterministic, versioned, idempotent SQLite migrations for the entity store (stdlib only)."""

from __future__ import annotations

import hashlib
import inspect
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone

from ..access import DEFAULT_TENANT

SCHEMA_MIGRATIONS_TABLE = "schema_migrations"

_V1_TABLES: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS entity (
        tenant      TEXT NOT NULL,
        nosilo_id   TEXT NOT NULL,
        entity_type TEXT NOT NULL,
        created_at  TEXT NOT NULL,
        PRIMARY KEY (tenant, nosilo_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS entity_by_type ON entity(tenant, entity_type)",
    """
    CREATE TABLE IF NOT EXISTS entity_version (
        version_id    TEXT PRIMARY KEY,
        tenant        TEXT NOT NULL,
        nosilo_id     TEXT NOT NULL,
        entity_type   TEXT NOT NULL,
        version       INTEGER NOT NULL,
        fields_json   TEXT NOT NULL,
        valid_from    TEXT NOT NULL,
        recorded_at   TEXT NOT NULL,
        change_reason TEXT NOT NULL DEFAULT '',
        UNIQUE (tenant, nosilo_id, version)
    )
    """,
    "CREATE INDEX IF NOT EXISTS version_by_entity ON entity_version(tenant, nosilo_id, version)",
    "CREATE INDEX IF NOT EXISTS version_by_type_entity ON entity_version(tenant, entity_type, nosilo_id, version DESC)",
    """
    CREATE TABLE IF NOT EXISTS entity_xref (
        tenant        TEXT NOT NULL,
        source_system TEXT NOT NULL,
        source_entity TEXT NOT NULL,
        source_id     TEXT NOT NULL,
        nosilo_id     TEXT NOT NULL,
        confidence    REAL NOT NULL,
        method        TEXT NOT NULL,
        recorded_at   TEXT NOT NULL,
        PRIMARY KEY (tenant, source_system, source_entity, source_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS xref_by_entity ON entity_xref(tenant, nosilo_id)",
    """
    CREATE TABLE IF NOT EXISTS entity_natural_key (
        tenant      TEXT NOT NULL,
        entity_type TEXT NOT NULL,
        key_name    TEXT NOT NULL,
        key_value   TEXT NOT NULL,
        nosilo_id   TEXT NOT NULL,
        PRIMARY KEY (tenant, entity_type, key_name, key_value)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS entity_key_history (
        history_id  TEXT PRIMARY KEY,
        tenant      TEXT NOT NULL,
        entity_type TEXT NOT NULL,
        key_name    TEXT NOT NULL,
        key_value   TEXT NOT NULL,
        nosilo_id   TEXT NOT NULL,
        valid_from  TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS key_history_lookup ON entity_key_history(tenant, entity_type, key_name, key_value, recorded_at)",
    """
    CREATE TABLE IF NOT EXISTS entity_conflict (
        conflict_id     TEXT PRIMARY KEY,
        tenant          TEXT NOT NULL,
        nosilo_id       TEXT NOT NULL,
        entity_type     TEXT NOT NULL,
        field           TEXT NOT NULL,
        kept_json       TEXT NOT NULL,
        kept_source     TEXT NOT NULL,
        rejected_json   TEXT NOT NULL,
        rejected_source TEXT NOT NULL,
        reason          TEXT NOT NULL,
        recorded_at     TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS conflict_by_entity ON entity_conflict(tenant, nosilo_id, recorded_at)",
    "CREATE INDEX IF NOT EXISTS conflict_by_type ON entity_conflict(tenant, entity_type, recorded_at)",
)

_V1_LEGACY_REBUILD_SPECS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "entity",
        """
        CREATE TABLE entity__v1_new (
            tenant      TEXT NOT NULL,
            nosilo_id   TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            created_at  TEXT NOT NULL,
            PRIMARY KEY (tenant, nosilo_id)
        )
        """,
        ("nosilo_id", "entity_type", "created_at"),
    ),
    (
        "entity_version",
        """
        CREATE TABLE entity_version__v1_new (
            version_id    TEXT PRIMARY KEY,
            tenant        TEXT NOT NULL,
            nosilo_id     TEXT NOT NULL,
            entity_type   TEXT NOT NULL,
            version       INTEGER NOT NULL,
            fields_json   TEXT NOT NULL,
            valid_from    TEXT NOT NULL,
            recorded_at   TEXT NOT NULL,
            change_reason TEXT NOT NULL DEFAULT '',
            UNIQUE (tenant, nosilo_id, version)
        )
        """,
        ("version_id", "nosilo_id", "entity_type", "version", "fields_json", "valid_from", "recorded_at", "change_reason"),
    ),
    (
        "entity_xref",
        """
        CREATE TABLE entity_xref__v1_new (
            tenant        TEXT NOT NULL,
            source_system TEXT NOT NULL,
            source_entity TEXT NOT NULL,
            source_id     TEXT NOT NULL,
            nosilo_id     TEXT NOT NULL,
            confidence    REAL NOT NULL,
            method        TEXT NOT NULL,
            recorded_at   TEXT NOT NULL,
            PRIMARY KEY (tenant, source_system, source_entity, source_id)
        )
        """,
        ("source_system", "source_entity", "source_id", "nosilo_id", "confidence", "method", "recorded_at"),
    ),
    (
        "entity_natural_key",
        """
        CREATE TABLE entity_natural_key__v1_new (
            tenant      TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            key_name    TEXT NOT NULL,
            key_value   TEXT NOT NULL,
            nosilo_id   TEXT NOT NULL,
            PRIMARY KEY (tenant, entity_type, key_name, key_value)
        )
        """,
        ("entity_type", "key_name", "key_value", "nosilo_id"),
    ),
    (
        "entity_key_history",
        """
        CREATE TABLE entity_key_history__v1_new (
            history_id  TEXT PRIMARY KEY,
            tenant      TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            key_name    TEXT NOT NULL,
            key_value   TEXT NOT NULL,
            nosilo_id   TEXT NOT NULL,
            valid_from  TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
        """,
        ("history_id", "entity_type", "key_name", "key_value", "nosilo_id", "valid_from", "recorded_at"),
    ),
    (
        "entity_conflict",
        """
        CREATE TABLE entity_conflict__v1_new (
            conflict_id     TEXT PRIMARY KEY,
            tenant          TEXT NOT NULL,
            nosilo_id       TEXT NOT NULL,
            entity_type     TEXT NOT NULL,
            field           TEXT NOT NULL,
            kept_json       TEXT NOT NULL,
            kept_source     TEXT NOT NULL,
            rejected_json   TEXT NOT NULL,
            rejected_source TEXT NOT NULL,
            reason          TEXT NOT NULL,
            recorded_at     TEXT NOT NULL
        )
        """,
        (
            "conflict_id",
            "nosilo_id",
            "entity_type",
            "field",
            "kept_json",
            "kept_source",
            "rejected_json",
            "rejected_source",
            "reason",
            "recorded_at",
        ),
    ),
)


@dataclass(frozen=True)
class Migration:
    """One deterministic schema migration step with reversible up/down hooks."""

    version: int
    name: str
    up: Callable[[sqlite3.Connection], None]
    down: Callable[[sqlite3.Connection], None]

    def __post_init__(self) -> None:
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise ValueError(f"Migration version must be an integer >= 1, got {self.version!r}")
        if not self.name or not self.name.strip():
            raise ValueError("Migration name must be non-empty")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


@contextmanager
def _sqlite_tx(conn: sqlite3.Connection) -> Iterator[None]:
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _migration_checksum(migration: Migration) -> str:
    parts = [str(migration.version), migration.name]
    for fn in (migration.up, migration.down):
        try:
            parts.append(inspect.getsource(fn))
        except OSError:
            parts.append(getattr(fn, "__name__", repr(fn)))
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _v1_up(conn: sqlite3.Connection) -> None:
    """Create tenant-scoped entity tables or losslessly backfill pre-tenant tables."""
    for table, new_ddl, cols in _V1_LEGACY_REBUILD_SPECS:
        existing_cols = _table_columns(conn, table)
        if existing_cols and "tenant" not in existing_cols:
            col_list = ", ".join(cols)
            conn.execute(new_ddl)
            conn.execute(
                f"INSERT INTO {table}__v1_new (tenant, {col_list}) "
                f"SELECT ?, {col_list} FROM {table}",
                (DEFAULT_TENANT,),
            )
            conn.execute(f"DROP TABLE {table}")
            conn.execute(f"ALTER TABLE {table}__v1_new RENAME TO {table}")

    for stmt in _V1_TABLES:
        conn.execute(stmt)


def _v1_down(conn: sqlite3.Connection) -> None:
    """Drop all v1 entity tables cleanly."""
    for table in (
        "entity_conflict",
        "entity_key_history",
        "entity_natural_key",
        "entity_xref",
        "entity_version",
        "entity",
    ):
        conn.execute(f"DROP TABLE IF EXISTS {table}")


def _v2_up(conn: sqlite3.Connection) -> None:
    """Add entity_schema_meta and provenance_taint tracking on entity_version."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS entity_schema_meta (
            key        TEXT PRIMARY KEY,
            value      TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    existing_cols = set(_table_columns(conn, "entity_version"))
    if "provenance_taint" not in existing_cols:
        conn.execute(
            "ALTER TABLE entity_version ADD COLUMN provenance_taint TEXT NOT NULL DEFAULT 'UNSPECIFIED'"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS version_by_taint "
        "ON entity_version(tenant, provenance_taint, recorded_at)"
    )
    now = _utc_now()
    for k, v in (
        ("entity_schema_version", "2"),
        ("canonical_schema_version", "1.0.0"),
    ):
        conn.execute(
            "INSERT OR REPLACE INTO entity_schema_meta (key, value, updated_at) VALUES (?, ?, ?)",
            (k, v, now),
        )


def _v2_down(conn: sqlite3.Connection) -> None:
    """Remove v2 metadata table, provenance_taint column/index while preserving every row."""
    conn.execute("DROP INDEX IF EXISTS version_by_taint")
    conn.execute("DROP TABLE IF EXISTS entity_schema_meta")
    cols = set(_table_columns(conn, "entity_version"))
    if "provenance_taint" in cols:
        conn.execute(
            """
            CREATE TABLE entity_version__v1_rebuild (
                version_id    TEXT PRIMARY KEY,
                tenant        TEXT NOT NULL,
                nosilo_id     TEXT NOT NULL,
                entity_type   TEXT NOT NULL,
                version       INTEGER NOT NULL,
                fields_json   TEXT NOT NULL,
                valid_from    TEXT NOT NULL,
                recorded_at   TEXT NOT NULL,
                change_reason TEXT NOT NULL DEFAULT '',
                UNIQUE (tenant, nosilo_id, version)
            )
            """
        )
        conn.execute(
            "INSERT INTO entity_version__v1_rebuild "
            "(version_id, tenant, nosilo_id, entity_type, version, fields_json, valid_from, recorded_at, change_reason) "
            "SELECT version_id, tenant, nosilo_id, entity_type, version, fields_json, valid_from, recorded_at, change_reason "
            "FROM entity_version"
        )
        conn.execute("DROP TABLE entity_version")
        conn.execute("ALTER TABLE entity_version__v1_rebuild RENAME TO entity_version")
        conn.execute("CREATE INDEX IF NOT EXISTS version_by_entity ON entity_version(tenant, nosilo_id, version)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS version_by_type_entity "
            "ON entity_version(tenant, entity_type, nosilo_id, version DESC)"
        )


DEFAULT_MIGRATIONS: tuple[Migration, ...] = (
    Migration(version=1, name="tenant_scoped_entity_schema", up=_v1_up, down=_v1_down),
    Migration(version=2, name="entity_schema_meta_and_provenance_taint", up=_v2_up, down=_v2_down),
)


class MigrationRunner:
    """Transactional, checksum-verified SQLite migration runner for entity stores."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        migrations: Sequence[Migration] | None = None,
    ) -> None:
        self._conn = conn
        ordered = tuple(sorted(DEFAULT_MIGRATIONS if migrations is None else migrations, key=lambda m: m.version))
        seen_versions: set[int] = set()
        for m in ordered:
            if m.version in seen_versions:
                raise ValueError(f"Duplicate migration version {m.version}")
            seen_versions.add(m.version)
        self._migrations = ordered
        self._by_version = {m.version: m for m in ordered}

    def _ensure_migrations_table(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version    INTEGER PRIMARY KEY,
                name       TEXT NOT NULL,
                applied_at TEXT NOT NULL,
                checksum   TEXT NOT NULL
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
            raise ValueError(f"target_version {target} out of valid range [0, {max_version}]")

        with _sqlite_tx(self._conn):
            self._ensure_migrations_table()
            applied_rows = {
                int(r[0]): (str(r[1]), str(r[2]), str(r[3]))
                for r in self._conn.execute(
                    "SELECT version, name, applied_at, checksum FROM schema_migrations ORDER BY version ASC"
                ).fetchall()
            }
            for v, (name, _, checksum) in applied_rows.items():
                mig = self._by_version.get(v)
                if mig is not None and _migration_checksum(mig) != checksum:
                    raise ValueError(
                        f"Checksum mismatch for applied migration v{v} ({name})"
                    )

            newly_applied: list[int] = []
            for mig in self._migrations:
                if mig.version > target or mig.version in applied_rows:
                    continue
                mig.up(self._conn)
                self._conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at, checksum) VALUES (?, ?, ?, ?)",
                    (mig.version, mig.name, _utc_now(), _migration_checksum(mig)),
                )
                newly_applied.append(mig.version)
            return newly_applied

    def downgrade(self, target_version: int = 0) -> list[int]:
        if target_version < 0:
            raise ValueError(f"target_version must be >= 0, got {target_version}")
        if not _table_exists(self._conn, SCHEMA_MIGRATIONS_TABLE):
            return []

        with _sqlite_tx(self._conn):
            applied = [
                int(r[0])
                for r in self._conn.execute(
                    "SELECT version FROM schema_migrations WHERE version > ? ORDER BY version DESC",
                    (target_version,),
                ).fetchall()
            ]
            rolled_back: list[int] = []
            for v in applied:
                mig = self._by_version.get(v)
                if mig is None:
                    raise ValueError(f"Cannot downgrade unknown migration version v{v}")
                mig.down(self._conn)
                self._conn.execute("DELETE FROM schema_migrations WHERE version = ?", (v,))
                rolled_back.append(v)
            return rolled_back
