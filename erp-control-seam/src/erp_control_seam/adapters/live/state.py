"""The connector's own notebook: what it sent, what it got back, and what it refuses from now on.

One SQLite file per connector (or a borrowed connection), never the ERP's. It holds:

  intents       written BEFORE a create is sent: origin -> kind, natural key, PO, and whether a
                create for it went out without a definite refusal (`sent`). After a lost response it
                is the only trace that the write may have landed; an intent that was never sent, or
                whose create was refused, can own no document in the ledger.
  bindings      origin <-> ERP id, at most one each way. A document is tied to an origin only here
                (or by a key the ERP itself enforces), never twice: every other document is an orphan.
  fences        the local floor per origin. A write below it is refused before it is sent; one that
                already left cannot be stopped (see the connector's NO_NATIVE_FENCING gap).
  tombstones    drafts this connector cancelled, so that cancelling again is not an error.
  po_links      ERP purchase-order id <-> the seam's PO number, from the drafts this connector created.
  baselines     the tax and gross a bill showed the first time it was read as posted.
  alerts        what the ERP did that the connector did not ask for (e.g. a bill posted, not staged).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from ...tx import DbTarget, closing_on_error, open_wal, sqlite_tx
from ..port import WritebackExecutionError

_SCHEMA = """
CREATE TABLE IF NOT EXISTS connector_identity (
    id INTEGER PRIMARY KEY CHECK (id = 1), connector TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS origin_intents (
    origin_ref TEXT PRIMARY KEY, doc_kind TEXT NOT NULL, natural_key TEXT NOT NULL,
    po_number TEXT NOT NULL, recorded_at TEXT NOT NULL, sent_at TEXT
) STRICT;
CREATE TABLE IF NOT EXISTS origin_bindings (
    origin_ref TEXT PRIMARY KEY, external_id TEXT NOT NULL UNIQUE, doc_kind TEXT NOT NULL,
    how TEXT NOT NULL, bound_at TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS origin_fences (origin_ref TEXT PRIMARY KEY, min_token INTEGER NOT NULL) STRICT;
CREATE TABLE IF NOT EXISTS tombstones (
    external_id TEXT PRIMARY KEY, origin_ref TEXT NOT NULL, cancelled_at TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS po_links (erp_po_id TEXT PRIMARY KEY, po_number TEXT NOT NULL UNIQUE) STRICT;
CREATE TABLE IF NOT EXISTS tax_baselines (
    external_id TEXT PRIMARY KEY, tax_amount_minor INTEGER NOT NULL, gross_amount_minor INTEGER NOT NULL,
    first_seen_at TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL, reference TEXT NOT NULL, detail TEXT NOT NULL,
    raised_at TEXT NOT NULL
) STRICT;
"""

Clock = Callable[[], datetime]
MAX_DETAIL = 300  # characters of an alert's detail; the rest of what the ERP said is not kept


def system_clock() -> datetime:
    return datetime.now(timezone.utc)


def clip(text: object, limit: int = MAX_DETAIL) -> str:
    """Text that may carry what the ERP answered, made safe to store or log: one line, and short."""
    flat = "".join(char if char.isprintable() else " " for char in str(text))
    return flat if len(flat) <= limit else f"{flat[: limit - 1]}…"


@dataclass(frozen=True)
class Intent:
    origin_ref: str
    doc_kind: str
    natural_key: str
    po_number: str
    sent: bool = False


@dataclass(frozen=True)
class Binding:
    origin_ref: str
    external_id: str
    doc_kind: str
    how: str


class ConnectorState:
    """See the module docstring. Every method is one transaction; the notebook never calls the ERP."""

    def __init__(self, db: DbTarget, *, connector: str, clock: Clock = system_clock) -> None:
        self._conn, self._owns_conn = open_wal(db, _SCHEMA)
        self._clock = clock
        with closing_on_error(self), sqlite_tx(self._conn):
            row = self._conn.execute("SELECT connector FROM connector_identity WHERE id = 1").fetchone()
            if row is None:
                self._conn.execute("INSERT INTO connector_identity (id, connector) VALUES (1, ?)", (connector,))
            elif row[0] != connector:
                raise ValueError(f"This notebook belongs to the {row[0]!r} connector, not {connector!r}.")

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    def close(self) -> None:
        if self._owns_conn:
            self._conn.close()

    def _now(self) -> str:
        return self._clock().astimezone(timezone.utc).isoformat()

    # -- fence -------------------------------------------------------------------------------

    def raise_fence(self, origin_ref: str, token: int) -> None:
        with sqlite_tx(self._conn):
            self._conn.execute(
                "INSERT INTO origin_fences (origin_ref, min_token) VALUES (?, ?) "
                "ON CONFLICT(origin_ref) DO UPDATE SET min_token = MAX(min_token, excluded.min_token)",
                (origin_ref, token),
            )

    def admit_writer(self, origin_ref: str, token: int) -> None:
        """Refuse a writer below the floor; otherwise the floor rises to its token, as the ERP double does."""
        with sqlite_tx(self._conn):
            row = self._conn.execute(
                "SELECT min_token FROM origin_fences WHERE origin_ref = ?", (origin_ref,)
            ).fetchone()
            if row is not None and token < int(row[0]):
                raise WritebackExecutionError(
                    "STALE_FENCING_TOKEN", f"Token {token} is older than {row[0]} for {origin_ref}; nothing sent."
                )
            self.raise_fence(origin_ref, token)

    # -- intents and bindings ------------------------------------------------------------------

    def record_intent(self, intent: Intent) -> None:
        with sqlite_tx(self._conn):
            self._conn.execute(
                "INSERT INTO origin_intents (origin_ref, doc_kind, natural_key, po_number, recorded_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(origin_ref) DO NOTHING",
                (intent.origin_ref, intent.doc_kind, intent.natural_key, intent.po_number, self._now()),
            )

    def intent(self, origin_ref: str) -> Intent | None:
        row = self._conn.execute(
            "SELECT origin_ref, doc_kind, natural_key, po_number, sent_at IS NOT NULL FROM origin_intents "
            "WHERE origin_ref = ?",
            (origin_ref,),
        ).fetchone()
        return None if row is None else Intent(*row[:4], sent=bool(row[4]))

    def intents_with_natural_key(self, doc_kind: str, natural_key: str) -> list[Intent]:
        """Every origin whose create went out under this natural key and was not refused, oldest first.

        An intent never sent, or whose create was refused, is left out: it can own no document.
        """
        rows = self._conn.execute(
            "SELECT origin_ref, doc_kind, natural_key, po_number FROM origin_intents "
            "WHERE doc_kind = ? AND natural_key = ? AND sent_at IS NOT NULL ORDER BY recorded_at, origin_ref",
            (doc_kind, natural_key),
        ).fetchall()
        return [Intent(*row, sent=True) for row in rows]

    def mark_sent(self, origin_ref: str) -> bool:
        """A create for this origin is about to leave. True when this call set the mark (no earlier one had)."""
        with sqlite_tx(self._conn):
            changed = self._conn.execute(
                "UPDATE origin_intents SET sent_at = ? WHERE origin_ref = ? AND sent_at IS NULL",
                (self._now(), origin_ref),
            ).rowcount
        return changed == 1

    def unmark_sent(self, origin_ref: str) -> None:
        """The create this call sent was refused for certain: it left nothing in the ledger."""
        with sqlite_tx(self._conn):
            self._conn.execute("UPDATE origin_intents SET sent_at = NULL WHERE origin_ref = ?", (origin_ref,))

    def bind(self, origin_ref: str, external_id: str, doc_kind: str, how: str) -> Binding:
        """Tie one ERP document to one origin, once. Returns the binding in force, which may be an older one."""
        with sqlite_tx(self._conn):
            held = self.binding(origin_ref) or self.binding_of(external_id)
            if held is not None:
                return held
            self._conn.execute(
                "INSERT INTO origin_bindings (origin_ref, external_id, doc_kind, how, bound_at) VALUES (?, ?, ?, ?, ?)",
                (origin_ref, external_id, doc_kind, how, self._now()),
            )
        return Binding(origin_ref, external_id, doc_kind, how)

    def binding(self, origin_ref: str) -> Binding | None:
        row = self._conn.execute(
            "SELECT origin_ref, external_id, doc_kind, how FROM origin_bindings WHERE origin_ref = ?", (origin_ref,)
        ).fetchone()
        return None if row is None else Binding(*row)

    def binding_of(self, external_id: str) -> Binding | None:
        row = self._conn.execute(
            "SELECT origin_ref, external_id, doc_kind, how FROM origin_bindings WHERE external_id = ?", (external_id,)
        ).fetchone()
        return None if row is None else Binding(*row)

    # -- drafts and purchase orders --------------------------------------------------------------

    def bury(self, external_id: str, origin_ref: str) -> None:
        with sqlite_tx(self._conn):
            self._conn.execute(
                "INSERT INTO tombstones (external_id, origin_ref, cancelled_at) VALUES (?, ?, ?) "
                "ON CONFLICT(external_id) DO NOTHING",
                (external_id, origin_ref, self._now()),
            )

    def buried(self, external_id: str) -> bool:
        row = self._conn.execute("SELECT 1 FROM tombstones WHERE external_id = ?", (external_id,)).fetchone()
        return row is not None

    def link_po(self, erp_po_id: str, po_number: str) -> None:
        with sqlite_tx(self._conn):
            self._conn.execute(
                "INSERT INTO po_links (erp_po_id, po_number) VALUES (?, ?) ON CONFLICT DO NOTHING",
                (erp_po_id, po_number),
            )

    def po_number_of(self, erp_po_id: str) -> str | None:
        row = self._conn.execute("SELECT po_number FROM po_links WHERE erp_po_id = ?", (erp_po_id,)).fetchone()
        return None if row is None else str(row[0])

    def erp_po_id_of(self, po_number: str) -> str | None:
        row = self._conn.execute("SELECT erp_po_id FROM po_links WHERE po_number = ?", (po_number,)).fetchone()
        return None if row is None else str(row[0])

    # -- tax baselines and alerts ---------------------------------------------------------------

    def tax_baseline(self, external_id: str, tax_amount_minor: int, gross_amount_minor: int) -> int:
        """The tax a bill showed the first time it was read as posted; recorded on that first read."""
        with sqlite_tx(self._conn):
            self._conn.execute(
                "INSERT INTO tax_baselines (external_id, tax_amount_minor, gross_amount_minor, first_seen_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(external_id) DO NOTHING",
                (external_id, tax_amount_minor, gross_amount_minor, self._now()),
            )
            row = self._conn.execute(
                "SELECT tax_amount_minor FROM tax_baselines WHERE external_id = ?", (external_id,)
            ).fetchone()
        return int(row[0])

    def raise_alert(self, code: str, reference: str, detail: str) -> None:
        """Kept one line and short each: the reference and the detail may repeat what the ERP answered."""
        with sqlite_tx(self._conn):
            self._conn.execute(
                "INSERT INTO alerts (code, reference, detail, raised_at) VALUES (?, ?, ?, ?)",
                (code, clip(reference, 80), clip(detail), self._now()),
            )

    def alerts(self) -> list[tuple[str, str, str]]:
        rows = self._conn.execute("SELECT code, reference, detail FROM alerts ORDER BY id").fetchall()
        return [(str(code), str(reference), str(detail)) for code, reference, detail in rows]
