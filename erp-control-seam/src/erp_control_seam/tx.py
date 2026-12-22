"""SQLite connection and transaction helpers shared by every persistent component.

- `open_wal` opens (or adopts) a connection in autocommit mode (`isolation_level=None`) with WAL
  journaling, so a transaction only ever exists when code asks for one explicitly. A connection it
  opened is closed again if setting it up fails; `closing_on_error` does the same for the rest of
  a constructor.
- `sqlite_tx` runs a read-validate-write block inside `BEGIN IMMEDIATE`: the write lock is taken
  before the first read, the block commits on success and rolls back on any exception. Used inside
  an already open transaction it joins it, so components can be composed atomically.
- `sqlite_savepoint` isolates a sub-step that may fail without aborting the enclosing transaction.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol

DbTarget = str | Path | sqlite3.Connection
BUSY_TIMEOUT_SECONDS = 30.0


def open_wal(db: DbTarget, schema: str | None = None) -> tuple[sqlite3.Connection, bool]:
    """Return `(connection, owned)`, with the tables of `schema` created if one is given.

    A connection passed in is adopted and never closed by the adopter. One opened here is closed
    again if setting it up fails, so a constructor that fails leaves no file locked behind it.
    """
    if isinstance(db, sqlite3.Connection):
        if db.isolation_level is not None:
            raise ValueError("A shared connection must be opened with isolation_level=None (see open_wal).")
        conn, owned = db, False
    else:
        path = str(db)
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        conn, owned = sqlite3.connect(path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None), True
    try:
        if owned:
            conn.execute("PRAGMA journal_mode=WAL")
        if schema is not None:
            conn.executescript(schema)
    except BaseException:
        if owned:
            conn.close()
        raise
    return conn, owned


class Closeable(Protocol):
    def close(self) -> None: ...


@contextmanager
def closing_on_error(component: Closeable) -> Iterator[None]:
    """Close `component` if the block fails: for what a constructor still does after opening its connection."""
    try:
        yield
    except BaseException:
        component.close()
        raise


@contextmanager
def sqlite_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """`BEGIN IMMEDIATE` ... `COMMIT`, with `ROLLBACK` on any exception; joins an enclosing transaction."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    """Add `column` to `table` idempotently for SQLite DBs created before a schema extension."""
    if not table.isidentifier() or not column.isidentifier():
        raise ValueError(f"Invalid SQLite identifier: {table!r}.{column!r}")
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


@contextmanager
def sqlite_savepoint(conn: sqlite3.Connection, name: str) -> Iterator[sqlite3.Connection]:
    """A nested unit inside an open transaction: released on success, rolled back alone on failure."""
    if not name.isidentifier():
        raise ValueError(f"Invalid savepoint name: {name!r}")
    conn.execute(f"SAVEPOINT {name}")
    try:
        yield conn
    except BaseException:
        conn.execute(f"ROLLBACK TO SAVEPOINT {name}")
        conn.execute(f"RELEASE SAVEPOINT {name}")
        raise
    conn.execute(f"RELEASE SAVEPOINT {name}")
