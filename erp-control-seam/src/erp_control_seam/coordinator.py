"""Control-plane coordinator: the single entry point that executes a cleared ledger command.

The subledger, the approval queue, the audit ledger and the autonomy controller share ONE SQLite
control-plane connection, so the coordinator can move all of them inside one transaction. Posting
a vendor bill or creating a draft PO is always these three steps:

  A. One `BEGIN IMMEDIATE` transaction BEFORE the ERP is called: the PO is not locked, an
     unattended command still has T1 in force, the bill's quantities are reserved (`PENDING_POST`,
     counted by every later check), the audit claim is taken with a new fencing token and the
     queue item goes CLEARED -> APPLYING under that token.
  B. The ERP write, carrying the fencing token. The ledger keeps one document per origin and
     refuses a writer whose token is older than the newest it has seen.
  C. One transaction AFTER the ERP answered: audit row APPLIED, bill POSTED (or PO OPEN) and
     queue item APPLIED, together, and only if the token is still the one in force.

A crash anywhere leaves the item APPLYING. `recover_stale_applying` picks up items that have been
there long enough: it revokes the old token, fences the ERP, and then either settles the three
books with what the ERP holds or aborts the reservation and reopens the item. A late retry of a
command the ERP already holds settles it too, even after the approval window has closed.

Against a ledger that cannot fence (see `adapters.port`), a write recovery gave up may still land.
Two guards keep that from turning into a silent double payment: recovery refuses to run before the
age the ledger declares, and a bill the ledger holds but this side had not reserved is recorded as
the ledger holds it, with the purchase order locked whenever recording it breaks a limit.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from .adapters.port import ExternalLedgerPort, LedgerReadError, WritebackExecutionError
from .autonomy import AutonomyController
from .charter import TIER_T1
from .erp_bridge import IdempotentWritebackEngine, PersistentAuditLedger, WritebackOutcome
from .governance import APPLYING, ApprovalQueue
from .subledger import PO_DRAFT, OperationalSubledger, SubledgerInvariantError
from .tx import sqlite_tx
from .wire import LedgerOperation, SignedLedgerCommand, ensure_utc

ErpLookup = Callable[[str], dict[str, Any] | None]


class ControlPlaneCoordinator:
    """Executes draft POs and vendor bills end to end; every other path to the ERP is closed."""

    def __init__(
        self,
        *,
        subledger: OperationalSubledger,
        queue: ApprovalQueue,
        audit: PersistentAuditLedger,
        erp: ExternalLedgerPort,
        engine: IdempotentWritebackEngine,
        controller: AutonomyController,
    ) -> None:
        conn = audit.connection
        if not all(part.connection is conn for part in (subledger, queue, controller)):
            raise ValueError(
                "ControlPlaneCoordinator needs the subledger, the queue, the audit ledger and the autonomy "
                "controller on one shared control-plane connection (see tx.open_wal)."
            )
        self._conn = conn
        self.subledger = subledger
        self.queue = queue
        self.audit = audit
        self.erp = erp
        self.engine = engine
        self.controller = controller

    # -- execution -----------------------------------------------------------------

    def execute(self, cmd: SignedLedgerCommand, *, now_utc: datetime) -> WritebackOutcome:
        if cmd.operation == LedgerOperation.CREATE_DRAFT_PO:
            return self.execute_draft_po(cmd, now_utc=now_utc)
        return self.execute_bill(cmd, now_utc=now_utc)

    def execute_draft_po(self, cmd: SignedLedgerCommand, *, now_utc: datetime) -> WritebackOutcome:
        return self._execute(cmd, ensure_utc(now_utc), is_bill=False)

    def execute_bill(self, cmd: SignedLedgerCommand, *, now_utc: datetime) -> WritebackOutcome:
        return self._execute(cmd, ensure_utc(now_utc), is_bill=True)

    def _execute(self, cmd: SignedLedgerCommand, now: datetime, *, is_bill: bool) -> WritebackOutcome:
        self.engine.verify_command_authorization(cmd)
        settled = self.engine.settled_outcome(cmd)
        if settled is not None:
            return settled
        in_ledger = self.erp.find_by_origin(cmd.erp_external_ref)
        if in_ledger is not None:  # executed before, response lost: settle it, whatever the clock says now
            return self._settle_executed(cmd, in_ledger["external_id"], now, is_bill=is_bill)
        self.engine.verify_window(cmd, now)
        token = self._reserve_and_claim(cmd, now, is_bill=is_bill)
        external_id = self._write(cmd, token, is_bill=is_bill)
        self._settle(cmd, external_id, token, now, is_bill=is_bill)
        return WritebackOutcome(applied=True, idempotent_skip=False, external_id=external_id)

    def _reserve_and_claim(self, cmd: SignedLedgerCommand, now: datetime, *, is_bill: bool) -> int:
        """Step A: everything that must hold before the ERP is touched, in one transaction."""
        with sqlite_tx(self._conn):
            assert cmd.queue_record_id is not None
            if self.queue.get_status(cmd.queue_record_id) == APPLYING:
                raise WritebackExecutionError(
                    "CONCURRENT_IN_FLIGHT_CLAIM", f"Key {cmd.idempotency_key} is being written by another worker."
                )
            if self.subledger.is_po_locked(cmd.po_number):
                raise SubledgerInvariantError(
                    "PO_RECONCILIATION_LOCKED", f"PO {cmd.po_number} is locked by unresolved reconciliation drift."
                )
            unattended = cmd.authorization.mode == "STANDING_CHARTER"
            if unattended and (self.controller.t1_paused or self.controller.get_tier(cmd.operation) != TIER_T1):
                raise WritebackExecutionError(
                    "T1_NOT_IN_FORCE", "Unattended execution is paused or degraded; this clearance cannot be used."
                )
            if is_bill:
                self.subledger.reserve_bill(cmd, now)
            elif self.subledger.get_po_status(cmd.po_number) != PO_DRAFT:
                raise SubledgerInvariantError("PO_NOT_DRAFT", f"PO {cmd.po_number} is not a registered draft.")
            assert cmd.queue_record_id is not None
            token = self.engine.claim(cmd, now)
            self.queue.mark_applying(cmd.queue_record_id, lease_token=token, now_utc=now)
        return token

    def _write(self, cmd: SignedLedgerCommand, token: int, *, is_bill: bool) -> str:
        """Step B. A timeout propagates with the item still APPLYING: its outcome is unknown."""
        try:
            return self.engine.write_to_erp(cmd, token)
        except WritebackExecutionError as refusal:
            if refusal.code == "ORIGIN_ALREADY_EXISTS":
                existing = self.erp.find_by_origin(cmd.erp_external_ref)
                if existing is not None:
                    return existing["external_id"]
            self._undo_reservation(cmd, token, is_bill=is_bill)
            raise

    def _undo_reservation(self, cmd: SignedLedgerCommand, token: int, *, is_bill: bool) -> None:
        """The ERP definitely refused: release what step A took, unless recovery already owns the item."""
        with sqlite_tx(self._conn):
            if self.audit.claim_token(cmd.idempotency_key) != token:
                return
            if is_bill:
                self.subledger.abort_bill_reservation(cmd.idempotency_key)
            self.audit.release(cmd.idempotency_key, fencing_token=token)
            assert cmd.queue_record_id is not None
            self.queue.revert_to_cleared(cmd.queue_record_id, lease_token=token)

    def _settle(self, cmd: SignedLedgerCommand, external_id: str, token: int, now: datetime, *, is_bill: bool) -> None:
        """Step C: the three books, together, and only under the token still in force."""
        with sqlite_tx(self._conn):
            assert cmd.queue_record_id is not None
            self.engine.settle(cmd, external_id, token, now)
            self.queue.mark_applied(cmd.queue_record_id, lease_token=token, now_utc=now)
            if is_bill:
                self.subledger.settle_bill(cmd.idempotency_key)
            else:
                self.subledger.mark_po_open(cmd.po_number, erp_external_id=external_id)

    def _settle_executed(
        self, cmd: SignedLedgerCommand, external_id: str, now: datetime, *, is_bill: bool
    ) -> WritebackOutcome:
        """The ERP already holds this command's document: record it, never rewrite it.

        With no claim on this side (its write was refused, given up by recovery or never sent from
        here), the bill is written down as the ledger holds it even if today's limits would refuse
        it. A limit it breaks then locks the purchase order and takes autonomy away until a person
        signs the unlock: the excess is recorded, never hidden.
        """
        breaches: tuple[str, ...] = ()
        with sqlite_tx(self._conn):
            token = self.audit.claim_token(cmd.idempotency_key)
            if token is None:  # nothing in flight on this side: write down what the ledger holds
                if is_bill:
                    breaches = self.subledger.limit_breaches(cmd)
                    self.subledger.reserve_bill(cmd, now, validate=False)
                assert cmd.queue_record_id is not None
                token = self.engine.claim(cmd, now)
                self.queue.mark_applying(cmd.queue_record_id, lease_token=token, now_utc=now)
            self._settle(cmd, external_id, token, now, is_bill=is_bill)
            if breaches:
                reason = f"ADOPTED_BEYOND_LIMITS:{','.join(breaches)}"
                self.subledger.lock_po(cmd.po_number, reason, cmd.computed_exposure_minor, now)
                self.controller.force_degrade_all(reason, now)
        return WritebackOutcome(applied=False, idempotent_skip=True, external_id=external_id)

    # -- recovery --------------------------------------------------------------------

    def recover_stale_applying(
        self, erp_lookup: ErpLookup, *, now_utc: datetime, stale_after_seconds: float = 60.0
    ) -> dict[str, int]:
        """Resolve writes that have been in flight for at least `stale_after_seconds`.

        A younger item is left alone: its worker may simply still be waiting for the ERP. The age
        may not be shorter than the one the ledger declares (`min_recovery_age_seconds`): before
        that, a write the ledger is still processing could land after recovery gave it up.

        An item whose ledger cannot be read (`LedgerReadError`) stays in flight under the new token
        and is counted under `deferred`, a key present only when it is not zero; the sweep goes on
        with the others and the next one tries that item again.
        """
        floor = self.erp.capabilities.min_recovery_age_seconds
        if stale_after_seconds < floor:
            raise WritebackExecutionError(
                "RECOVERY_BEFORE_LEDGER_TIMEOUT",
                f"Recovery after {stale_after_seconds}s; this ledger can still land a write for {floor}s.",
            )
        now = ensure_utc(now_utc)
        stats = {"recovered_applied": 0, "reopened_pending": 0, "expired": 0}
        deferred = 0
        for record_id, command_json in self.queue.stale_applying(now_utc=now, stale_after_seconds=stale_after_seconds):
            cmd = SignedLedgerCommand.model_validate_json(command_json)
            try:
                stats[self._recover_one(record_id, cmd, erp_lookup, now)] += 1
            except LedgerReadError:
                deferred += 1
        if deferred:
            stats["deferred"] = deferred
        return stats

    def _recover_one(self, record_id: str, cmd: SignedLedgerCommand, erp_lookup: ErpLookup, now: datetime) -> str:
        is_bill = cmd.operation == LedgerOperation.POST_VENDOR_BILL
        with sqlite_tx(self._conn):  # revoke the previous writer on this side
            token = self.audit.claim(cmd.idempotency_key, now_epoch=now.timestamp(), stale_after_seconds=0.0)
            self.queue.adopt_lease(record_id, lease_token=token)
        self.erp.fence_origin(cmd.erp_external_ref, token)  # and at the ledger, BEFORE looking
        found = erp_lookup(cmd.erp_external_ref)
        if found is not None:
            self._settle(cmd, found["external_id"], token, now, is_bill=is_bill)
            return "recovered_applied"
        with sqlite_tx(self._conn):
            if is_bill:
                self.subledger.abort_bill_reservation(cmd.idempotency_key)
            self.audit.release(cmd.idempotency_key, fencing_token=token)
            postable = self._still_postable(cmd, is_bill=is_bill)
            self.queue.reopen_after_abort(record_id, lease_token=token, expired=not postable)
        return "reopened_pending" if postable else "expired"

    def _still_postable(self, cmd: SignedLedgerCommand, *, is_bill: bool) -> bool:
        if self.subledger.is_po_locked(cmd.po_number):
            return False
        if not is_bill:
            return self.subledger.get_po_status(cmd.po_number) == PO_DRAFT
        try:
            self.subledger.assert_can_post_bill(cmd)
        except SubledgerInvariantError:
            return False
        return True

    # -- rollback of a draft PO ----------------------------------------------------------

    def rollback_draft(self, idempotency_key: str, *, reason: str, now_utc: datetime) -> str:
        """Cancel an applied draft PO in the ERP, in the audit ledger and in the subledger; safe to repeat."""
        if not reason.strip():
            raise WritebackExecutionError("ROLLBACK_REASON_REQUIRED", "Rollback requires a non-empty reason.")
        entry = self.audit.get(idempotency_key)
        if entry is None:
            raise WritebackExecutionError("UNKNOWN_AUDIT_KEY", f"Unknown key {idempotency_key!r}.")
        if entry["operation"] != LedgerOperation.CREATE_DRAFT_PO.value:
            raise WritebackExecutionError(
                "NOT_A_DRAFT_PO", f"{idempotency_key!r} is a posted document; it needs a reversal."
            )
        po_number, external_id = entry["po_number"], entry["external_id"]
        self.subledger.begin_cancel_po(po_number)  # from here on nothing can be received or billed against it
        try:
            self.erp.unlink_draft(external_id)  # a draft already cancelled is a no-op, so a retry completes
        except WritebackExecutionError:
            self.subledger.abort_cancel_po(po_number)  # the ledger refused for certain: the PO is live again
            raise
        with sqlite_tx(self._conn):
            self.audit.mark_rolled_back(idempotency_key, reason, now_utc)
            self.subledger.cancel_po(po_number)
            # Release per-(supplier, sku) capacity on cancelled draft POs while keeping 24h cumulative
            # T1 exposure consumed (anti-churn invariant matching audit_entries and SQL audit CONTROL_4).
            self.queue.release_t1_reservations(idempotency_key, include_exposure_ledger=False)
        return str(external_id)
