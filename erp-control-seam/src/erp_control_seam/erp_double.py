"""SQLite-backed stand-in for an external general ledger (Odoo / QuickBooks style).

It is a test double, not an ERP: amounts are priced with the same `line_amount_minor` rule as the
subledger, so it cannot expose rounding or tax differences a real ledger would. It implements
`adapters.port.ExternalLedgerPort` and is the reference every connector is held to.

What it does model, because the control seam depends on it:
  - one live document per `origin_ref` (unique index), so a retry or a second worker can never
    create a duplicate;
  - fencing: a write carrying a token older than the newest one seen for that `origin_ref` is
    refused, so a writer whose claim was revoked cannot land late;
  - faults: timeout after the commit, timeout while the write is still in flight, and an
    accountant voiding, adding or re-assigning documents directly in the ledger.

`WritebackExecutionError` lives in `adapters.port`; it is still importable from here.
"""

from __future__ import annotations

import json
import sqlite3

from .adapters.port import ConnectorCapabilities, LedgerDocument, LedgerOutcomeUnknown, WritebackExecutionError
from .tx import DbTarget, open_wal, sqlite_tx
from .wire import LedgerOperation, SignedLedgerCommand, line_amount_minor, parse_decimal

__all__ = [
    "SIMULATED_CAPABILITIES",
    "SimulatedExternalERP",
    "SimulatedTimeoutAfterCommit",
    "SimulatedTimeoutInFlight",
    "WritebackExecutionError",
]

SIMULATED_CAPABILITIES = ConnectorCapabilities(
    connector="simulated",
    verification="reference-double",
    supports_native_fencing=True,
    supports_unique_origin_key=True,
    supports_retry_idempotency_key=False,
    supports_optimistic_etag=False,
    supports_draft_delete=True,
    supports_bill_staging=False,
    supports_native_po_link=True,
    tax_and_rounding_model="SUBLEDGER_LINE_RULE: no tax; every line priced with line_amount_minor, as the subledger",
    min_recovery_age_seconds=0.0,
    known_gaps=(
        "NO_TAX_MODEL: lines are priced with the subledger's own rule, so reconciliation cannot surface a "
        "rounding or tax difference",
        "NO_BILL_STAGING: a bill is POSTED the moment it is written; there is no pending-approval state",
        "NO_VERSION_CHECK_ON_DELETE: unlink_draft cancels a draft without checking whether someone edited it",
        "NOT_RUN_AGAINST_A_LIVE_LEDGER: a SQLite test double, not an ERP",
    ),
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS erp_documents (
    external_id TEXT PRIMARY KEY,
    origin_ref TEXT,
    doc_kind TEXT NOT NULL,
    po_number TEXT NOT NULL,
    supplier_tax_id TEXT NOT NULL,
    amount_minor INTEGER NOT NULL,
    currency TEXT NOT NULL,
    status TEXT NOT NULL,
    lines_json TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS erp_documents_one_per_origin
    ON erp_documents (origin_ref) WHERE origin_ref IS NOT NULL;
CREATE TABLE IF NOT EXISTS origin_fences (
    origin_ref TEXT PRIMARY KEY,
    min_token INTEGER NOT NULL
);
"""

_DOCUMENT_COLUMNS = "external_id, origin_ref, doc_kind, po_number, supplier_tax_id, amount_minor, currency, status"


class SimulatedTimeoutAfterCommit(LedgerOutcomeUnknown):
    """Injected fault: the ledger persisted the write, then the network response was lost."""


class SimulatedTimeoutInFlight(LedgerOutcomeUnknown):
    """Injected fault: the caller timed out while the ledger had not yet committed the write."""


def _as_document(row: tuple) -> LedgerDocument:
    return {
        "external_id": row[0],
        "origin_ref": row[1],
        "doc_kind": row[2],
        "po_number": row[3],
        "supplier_tax_id": row[4],
        "amount_minor": int(row[5]),
        "currency": row[6],
        "status": row[7],
    }


class SimulatedExternalERP:
    """External GL double with one-document-per-origin, fencing and fault injection."""

    capabilities = SIMULATED_CAPABILITIES

    def __init__(self, db: DbTarget = ":memory:") -> None:
        self._conn, self._owns_conn = open_wal(db, _SCHEMA)
        self.fail_after_commit_once: bool = False
        self.stall_before_commit_once: bool = False
        self._stalled: tuple[SignedLedgerCommand, int] | None = None

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    def close(self) -> None:
        if self._owns_conn:
            self._conn.close()

    # -- reads -------------------------------------------------------------------

    def find_by_origin(self, origin_ref: str) -> LedgerDocument | None:
        row = self._conn.execute(
            f"SELECT {_DOCUMENT_COLUMNS} FROM erp_documents WHERE origin_ref = ?",  # noqa: S608  (fixed columns)
            (origin_ref,),
        ).fetchone()
        return None if row is None else _as_document(row)

    def posted_bill_documents(self) -> list[LedgerDocument]:
        rows = self._conn.execute(
            f"SELECT {_DOCUMENT_COLUMNS} FROM erp_documents "  # noqa: S608  (fixed column list)
            "WHERE doc_kind = ? AND status = 'POSTED' ORDER BY external_id",
            (LedgerOperation.POST_VENDOR_BILL.value,),
        ).fetchall()
        return [_as_document(row) for row in rows]

    def posted_bills_by_po(self) -> dict[str, int]:
        totals: dict[str, int] = {}
        for document in self.posted_bill_documents():
            totals[document["po_number"]] = totals.get(document["po_number"], 0) + document["amount_minor"]
        return totals

    def count_by_origin(self, origin_ref: str) -> int:
        row = self._conn.execute("SELECT COUNT(*) FROM erp_documents WHERE origin_ref = ?", (origin_ref,)).fetchone()
        return int(row[0])

    def count_documents(self) -> int:
        return int(self._conn.execute("SELECT COUNT(*) FROM erp_documents").fetchone()[0])

    # -- writes ------------------------------------------------------------------

    def fence_origin(self, origin_ref: str, token: int) -> None:
        """Refuse from now on any write for `origin_ref` carrying a token older than `token`."""
        with sqlite_tx(self._conn):
            self._conn.execute(
                "INSERT INTO origin_fences (origin_ref, min_token) VALUES (?, ?) "
                "ON CONFLICT(origin_ref) DO UPDATE SET min_token = MAX(min_token, excluded.min_token)",
                (origin_ref, token),
            )

    def create_document(self, cmd: SignedLedgerCommand, *, fencing_token: int) -> str:
        """Create the document for `cmd`; refuses stale writers and a second document per origin."""
        if self.stall_before_commit_once:
            self.stall_before_commit_once = False
            self._stalled = (cmd, fencing_token)
            raise SimulatedTimeoutInFlight(f"Timed out with origin={cmd.erp_external_ref} still in flight")
        external_id = self._insert(cmd, fencing_token)
        if self.fail_after_commit_once:
            self.fail_after_commit_once = False
            raise SimulatedTimeoutAfterCommit(
                f"Socket timeout AFTER external ERP persisted {external_id} with origin={cmd.erp_external_ref}"
            )
        return external_id

    def complete_stalled_write(self) -> str:
        """The write that timed out in flight finally reaches the ledger."""
        if self._stalled is None:
            raise WritebackExecutionError("NO_STALLED_WRITE", "No write is in flight.")
        cmd, fencing_token = self._stalled
        self._stalled = None
        return self._insert(cmd, fencing_token)

    def _insert(self, cmd: SignedLedgerCommand, fencing_token: int) -> str:
        total_minor = sum(line_amount_minor(parse_decimal(ln.qty_decimal), ln.unit_price_minor) for ln in cmd.lines)
        is_draft = cmd.operation == LedgerOperation.CREATE_DRAFT_PO
        with sqlite_tx(self._conn):
            fence = self._conn.execute(
                "SELECT min_token FROM origin_fences WHERE origin_ref = ?", (cmd.erp_external_ref,)
            ).fetchone()
            if fence is not None and fencing_token < int(fence[0]):
                raise WritebackExecutionError(
                    "STALE_FENCING_TOKEN", f"Token {fencing_token} is older than {fence[0]} for {cmd.erp_external_ref}."
                )
            self._conn.execute(
                "INSERT INTO origin_fences (origin_ref, min_token) VALUES (?, ?) "
                "ON CONFLICT(origin_ref) DO UPDATE SET min_token = MAX(min_token, excluded.min_token)",
                (cmd.erp_external_ref, fencing_token),
            )
            sequence = self.count_documents() + 1
            external_id = f"ERP-{'PO' if is_draft else 'BILL'}-{sequence:05d}"
            try:
                self._conn.execute(
                    "INSERT INTO erp_documents (external_id, origin_ref, doc_kind, po_number, supplier_tax_id, "
                    " amount_minor, currency, status, lines_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        external_id,
                        cmd.erp_external_ref,
                        cmd.operation.value,
                        cmd.po_number,
                        cmd.supplier_tax_id,
                        total_minor,
                        cmd.currency,
                        "DRAFT" if is_draft else "POSTED",
                        json.dumps([ln.model_dump(mode="json") for ln in cmd.lines]),
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise WritebackExecutionError(
                    "ORIGIN_ALREADY_EXISTS", f"A document with origin={cmd.erp_external_ref} already exists."
                ) from error
        return external_id

    def unlink_draft(self, external_id: str) -> None:
        """Cancel a draft. Cancelling an already cancelled draft is a no-op; a posted one needs a reversal."""
        with sqlite_tx(self._conn):
            row = self._conn.execute(
                "SELECT status FROM erp_documents WHERE external_id = ?", (external_id,)
            ).fetchone()
            if row is None:
                raise WritebackExecutionError("UNKNOWN_EXTERNAL_ID", f"{external_id} not found in ERP.")
            if row[0] == "CANCELLED":
                return
            if row[0] != "DRAFT":
                raise WritebackExecutionError("CANNOT_UNLINK_POSTED", f"{external_id} is {row[0]}; requires reversal.")
            self._conn.execute("UPDATE erp_documents SET status = 'CANCELLED' WHERE external_id = ?", (external_id,))

    # -- an accountant working directly in the ledger -------------------------------

    def manual_accountant_void(self, external_id: str) -> None:
        with sqlite_tx(self._conn):
            self._conn.execute(
                "UPDATE erp_documents SET status = 'VOIDED_MANUAL' WHERE external_id = ?", (external_id,)
            )

    def manual_accountant_repost(self, external_id: str) -> None:
        """The accountant undoes a manual void: the document is POSTED again."""
        with sqlite_tx(self._conn):
            self._conn.execute(
                "UPDATE erp_documents SET status = 'POSTED' WHERE external_id = ? AND status = 'VOIDED_MANUAL'",
                (external_id,),
            )

    def manual_accountant_edit_amount(self, external_id: str, amount_minor: int) -> None:
        with sqlite_tx(self._conn):
            self._conn.execute(
                "UPDATE erp_documents SET amount_minor = ? WHERE external_id = ?", (amount_minor, external_id)
            )

    def manual_accountant_reassign_po(self, external_id: str, po_number: str) -> None:
        with sqlite_tx(self._conn):
            self._conn.execute("UPDATE erp_documents SET po_number = ? WHERE external_id = ?", (po_number, external_id))

    def manual_accountant_gl_entry(self, po_number: str, amount_minor: int, currency: str = "USD") -> str:
        """An orphan bill typed straight into the ledger: no origin, supplier 'MANUAL'."""
        with sqlite_tx(self._conn):
            external_id = f"ERP-MANUAL-{self.count_documents() + 1:05d}"
            self._conn.execute(
                "INSERT INTO erp_documents (external_id, origin_ref, doc_kind, po_number, supplier_tax_id, "
                " amount_minor, currency, status, lines_json) VALUES (?, NULL, ?, ?, 'MANUAL', ?, ?, 'POSTED', '[]')",
                (external_id, LedgerOperation.POST_VENDOR_BILL.value, po_number, amount_minor, currency),
            )
        return external_id
