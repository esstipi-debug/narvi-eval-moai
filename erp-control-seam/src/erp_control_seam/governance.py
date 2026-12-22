"""Approval queue: the only component that can clear a ledger command for execution.

Every command the writeback engine accepts carries `queue_clearance_mac`, an HMAC (under
`DOMAIN_QUEUE_CLEARANCE`) over the queue record, the content hash and the authorization. The queue
issues it in exactly two ways:

  STANDING_CHARTER (T1)      the deterministic policy evaluator found no breach; the command is
                             attributed to the Charter, not to a person, and expires in 60 s.
  NAMED_SIGNER_ED25519 (T2)  a named Charter signer opened the item, waited the minimum review
                             time, confirmed the exposure and signed (idempotency key, ERP
                             reference, content hash, Charter hash, mode, nonce, window, reason).

Item states: PENDING -> CLEARED -> APPLYING -> APPLIED, with HELD (T1 paused by the autonomy
controller), REJECTED (signed veto, terminal) and EXPIRED (no longer postable, terminal).
The signature, nonce, window, Charter hash, source-document hash and clearance seal are persisted
with the item and with the consumed nonce.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import sqlite3
import statistics
from typing import Any
import uuid

from .autonomy import AutonomyController
from .charter import (
    T1_WINDOW_SECONDS,
    GovernanceError,
    OperationEnvelope,
    PolicyEvaluator,
    PolicyVerdict,
    SignedCharter,
    SupplierSkuUsage,
    anchor_charter,
    is_reserved_principal,
)
from .crypto import (
    DOMAIN_APPROVAL,
    DOMAIN_QUEUE_CLEARANCE,
    DOMAIN_REJECT,
    MAX_IRREVERSIBLE_TTL_SECONDS,
    PublicKeyRegistry,
    compute_domain_hmac,
)
from .ledger_types import StagedOperationProposal
from .migrations import MigrationRunner
from .proofs import (
    approval_signing_payload_for,
    build_approval_signing_payload,
    check_untrusted_ai_sod,
    queue_clearance_body,
    sign_human_approval,
    sign_reject,
    sign_unlock,
    verify_queue_clearance,
)
from .tx import DbTarget, closing_on_error, open_wal, sqlite_tx
from .wire import (
    AuthorizationProof,
    CommandLine,
    LedgerOperation,
    RejectProof,
    RiskTier,
    SignedLedgerCommand,
    Taint,
    ensure_utc,
    line_amount_minor,
    parse_decimal,
)

__all__ = [  # the proofs are importable from here too: this is where approvers have always found them
    "APPLYING",
    "ApprovalQueue",
    "approval_signing_payload_for",
    "build_approval_signing_payload",
    "queue_clearance_body",
    "sign_human_approval",
    "sign_reject",
    "sign_unlock",
    "verify_queue_clearance",
]

PENDING, HELD, CLEARED, APPLYING, APPLIED = "PENDING", "HELD", "CLEARED", "APPLYING", "APPLIED"
REJECTED, EXPIRED = "REJECTED", "EXPIRED"
T1_CLEARANCE_TTL_SECONDS = 60
VELOCITY_WINDOW = 20
RUSHED_FACTOR, RUSHED_MIN_COUNT = 1.1, 18
CADENCE_MEDIAN_FACTOR, CADENCE_MAX_STDEV_SECONDS, CADENCE_MAX_REJECT_RATE = 1.25, 0.5, 0.10


def _staged_to_doc(staged: StagedOperationProposal) -> dict[str, Any]:
    return {
        "idempotency_key": staged.idempotency_key,
        "erp_external_ref": staged.erp_external_ref,
        "operation": staged.operation.value,
        "po_number": staged.po_number,
        "supplier_tax_id": staged.supplier_tax_id,
        "doc_number": staged.doc_number,
        "currency": staged.currency,
        "lines": [ln.model_dump(mode="json") for ln in staged.lines],
        "risk_tier": staged.risk_tier.value,
        "source_taint": staged.source_taint.value,
        "initiator_id": staged.initiator_id,
        "computed_exposure_minor": staged.computed_exposure_minor,
        "content_hash_sha256": staged.content_hash_sha256,
        "source_document_sha256": staged.source_document_sha256,
    }


class ApprovalQueue:
    """SQLite approval queue: policy routing, anti-rubber-stamp review, signed veto and clearance."""

    def __init__(
        self,
        db: DbTarget,
        *,
        charter: SignedCharter,
        executive_keys: PublicKeyRegistry,
        approver_keys: PublicKeyRegistry,
        autonomy_controller: AutonomyController,
        clearance_key: bytes,
        now_utc: datetime | None = None,
    ) -> None:
        compute_domain_hmac(clearance_key, DOMAIN_QUEUE_CLEARANCE, {})  # fail closed on a weak key
        self._conn, self._owns_conn = open_wal(db)
        self.charter = charter
        self._approver_keys = approver_keys
        self._controller = autonomy_controller
        self._clearance_key = clearance_key
        self._evaluator = PolicyEvaluator(charter, executive_keys)
        with closing_on_error(self):
            MigrationRunner(self._conn).upgrade()
            anchor_charter(self._conn, charter, executive_keys, now_utc=now_utc or datetime.now(timezone.utc))

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    def close(self) -> None:
        if self._owns_conn:
            self._conn.close()

    # -- routing ---------------------------------------------------------------

    def submit(
        self, staged: StagedOperationProposal, *, now_utc: datetime
    ) -> tuple[str, SignedLedgerCommand | str, PolicyVerdict]:
        """Route a staged proposal: clear it under the Charter (T1), hold it, or queue it for a human.

        Returns `(route, command_or_record_id, verdict)`; `route` is STRAIGHT_THROUGH (with the
        cleared command), or QUEUED / HELD / CLEARED / APPLYING / APPLIED (with the record id).
        """
        now = ensure_utc(now_utc)
        with sqlite_tx(self._conn):
            row = self._conn.execute(
                "SELECT record_id, status, staged_json, breaches_json, min_review_seconds, owner_only, "
                "       auth_mode, expires_at_utc, command_json "
                "FROM pending_items WHERE idempotency_key = ?",
                (staged.idempotency_key,),
            ).fetchone()
            if row is not None:
                return self._resubmit(row, staged, now)
            verdict = self._evaluate(staged, now)
            record_id = f"pend-{uuid.uuid4().hex[:12]}"
            if not verdict.straight_through:
                self._insert_item(record_id, staged, verdict, PENDING, now)
                return ("QUEUED", record_id, verdict)
            if self._controller.t1_paused:
                self._insert_item(record_id, staged, verdict, HELD, now)
                return ("HELD", record_id, verdict)
            self._insert_item(record_id, staged, verdict, PENDING, now)
            return ("STRAIGHT_THROUGH", self._clear_standing(record_id, staged, verdict, now), verdict)

    def _active_supplier_sku_usage(
        self, staged: StagedOperationProposal, now: datetime, window_seconds: float
    ) -> dict[tuple[str, str], SupplierSkuUsage]:
        rows = self._conn.execute(
            "SELECT supplier_tax_id, sku, uom_code, qty_decimal, exposure_minor, cleared_at_epoch "
            "FROM t1_supplier_sku_ledger "
            "WHERE supplier_tax_id = ? AND status IN (?, ?, ?) AND cleared_at_epoch > ? AND idempotency_key != ? "
            "ORDER BY cleared_at_epoch ASC, idempotency_key ASC",
            (
                staged.supplier_tax_id,
                CLEARED,
                APPLYING,
                APPLIED,
                now.timestamp() - window_seconds,
                staged.idempotency_key,
            ),
        ).fetchall()
        agg: dict[tuple[str, str], tuple[str, Decimal, int, float]] = {}
        for sup_id, sku, uom_code, qty_dec, exp_minor, ts_epoch in rows:
            key = (str(sup_id), str(sku))
            qty = parse_decimal(str(qty_dec))
            prev = agg.get(key)
            if prev is None:
                agg[key] = (str(uom_code), qty, int(exp_minor), float(ts_epoch))
                continue
            prev_uom, prev_qty, prev_exp, prev_ts = prev
            kept_uom = prev_uom if prev_uom == str(uom_code) else "__MISMATCH__"
            agg[key] = (kept_uom, prev_qty + qty, prev_exp + int(exp_minor), max(prev_ts, float(ts_epoch)))
        return {
            key: SupplierSkuUsage(
                supplier_tax_id=key[0],
                sku=key[1],
                uom_code=vals[0],
                in_flight_exposure_minor=vals[2],
                in_flight_qty_decimal=f"{vals[1]:.4f}",
                latest_ts_epoch=vals[3],
            )
            for key, vals in agg.items()
        }

    def _evaluate(self, staged: StagedOperationProposal, now: datetime) -> PolicyVerdict:
        cutoff = now.timestamp() - T1_WINDOW_SECONDS
        window = self._conn.execute(
            "SELECT COALESCE(SUM(exposure_minor), 0) FROM t1_exposure_ledger "
            "WHERE cleared_at_epoch > ? AND idempotency_key != ?",
            (cutoff, staged.idempotency_key),
        ).fetchone()
        env_window = self._conn.execute(
            "SELECT COALESCE(SUM(exposure_minor), 0) FROM t1_exposure_ledger "
            "WHERE operation = ? AND supplier_tax_id = ? AND currency = ? "
            "  AND cleared_at_epoch > ? AND idempotency_key != ?",
            (staged.operation.value, staged.supplier_tax_id, staged.currency, cutoff, staged.idempotency_key),
        ).fetchone()
        envelope = self.charter.envelope_for(staged.operation)
        sku_window = (
            float(envelope.supplier_sku_window_seconds)
            if envelope is not None and envelope.supplier_sku_window_seconds is not None
            else T1_WINDOW_SECONDS
        )
        return self._evaluator.evaluate(
            staged,
            route_tier=self._controller.get_tier(staged.operation),
            t1_window_exposure_minor=int(window[0]),
            t1_envelope_window_exposure_minor=int(env_window[0]),
            supplier_sku_usage=self._active_supplier_sku_usage(staged, now, sku_window),
            now_epoch=now.timestamp(),
        )

    def _resubmit(
        self, row: tuple[Any, ...], staged: StagedOperationProposal, now: datetime
    ) -> tuple[str, SignedLedgerCommand | str, PolicyVerdict]:
        record_id, status, staged_json, breaches_json, min_review, owner_only, auth_mode, expires_at, command_json = row
        if json.loads(staged_json)["content_hash_sha256"] != staged.content_hash_sha256:
            raise GovernanceError(
                "IDEMPOTENCY_KEY_CONTENT_CONFLICT",
                f"Key {staged.idempotency_key!r} is already bound to different content.",
            )
        if status == REJECTED:
            raise GovernanceError(
                "ITEM_PREVIOUSLY_REJECTED", f"{record_id} was vetoed; stage a new revision to submit it again."
            )
        if status == EXPIRED:
            raise GovernanceError("ITEM_EXPIRED", f"{record_id} expired; stage a new revision to submit it again.")
        stored = PolicyVerdict(
            straight_through=not json.loads(breaches_json),
            breaches=tuple(json.loads(breaches_json)),
            min_review_seconds=int(min_review),
            charter_hash=self.charter.charter_hash(),
            owner_only=bool(owner_only),
        )
        standing = auth_mode == "STANDING_CHARTER"
        if status == CLEARED and standing and now < ensure_utc(datetime.fromisoformat(expires_at)):
            return ("STRAIGHT_THROUGH", SignedLedgerCommand.model_validate_json(command_json), stored)
        lapsed_standing = status == CLEARED and standing
        reopened_unattended = status == PENDING and stored.straight_through  # its write was aborted by recovery
        if lapsed_standing or reopened_unattended:
            return self._reroute_lapsed_standing(record_id, staged, now)
        return ("QUEUED" if status == PENDING else status, record_id, stored)

    def _reroute_lapsed_standing(
        self, record_id: str, staged: StagedOperationProposal, now: datetime
    ) -> tuple[str, SignedLedgerCommand | str, PolicyVerdict]:
        """A T1 clearance that expired unused is re-evaluated from scratch against today's policy."""
        verdict = self._evaluate(staged, now)
        self._conn.execute(
            "UPDATE pending_items SET breaches_json = ?, min_review_seconds = ?, owner_only = ? WHERE record_id = ?",
            (json.dumps(list(verdict.breaches)), verdict.min_review_seconds, int(verdict.owner_only), record_id),
        )
        if verdict.straight_through and not self._controller.t1_paused:
            return ("STRAIGHT_THROUGH", self._clear_standing(record_id, staged, verdict, now), verdict)
        status = HELD if verdict.straight_through else PENDING
        self._void_clearance(record_id, status)
        return ("HELD" if status == HELD else "QUEUED", record_id, verdict)

    def _insert_item(
        self, record_id: str, staged: StagedOperationProposal, verdict: PolicyVerdict, status: str, now: datetime
    ) -> None:
        self._conn.execute(
            "INSERT INTO pending_items (record_id, idempotency_key, erp_external_ref, operation, po_number, status, "
            " staged_json, breaches_json, min_review_seconds, computed_exposure_minor, owner_only, "
            " source_document_sha256, initiator_id, created_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record_id,
                staged.idempotency_key,
                staged.erp_external_ref,
                staged.operation.value,
                staged.po_number,
                status,
                json.dumps(_staged_to_doc(staged), sort_keys=True),
                json.dumps(list(verdict.breaches)),
                verdict.min_review_seconds,
                staged.computed_exposure_minor,
                int(verdict.owner_only),
                staged.source_document_sha256,
                staged.initiator_id,
                now.isoformat(),
            ),
        )

    # -- clearance ---------------------------------------------------------------

    def _seal(self, record_id: str, doc: dict[str, Any], auth: AuthorizationProof) -> SignedLedgerCommand:
        unsealed = SignedLedgerCommand(
            idempotency_key=doc["idempotency_key"],
            erp_external_ref=doc["erp_external_ref"],
            operation=LedgerOperation(doc["operation"]),
            po_number=doc["po_number"],
            supplier_tax_id=doc["supplier_tax_id"],
            doc_number=doc["doc_number"],
            currency=doc["currency"],
            lines=tuple(CommandLine.model_validate(ln) for ln in doc["lines"]),
            risk_tier=RiskTier(doc["risk_tier"]),
            source_taint=Taint(doc["source_taint"]),
            initiator_id=doc.get("initiator_id"),
            computed_exposure_minor=int(doc["computed_exposure_minor"]),
            content_hash_sha256=doc["content_hash_sha256"],
            source_document_sha256=doc["source_document_sha256"],
            authorization=auth,
            queue_record_id=record_id,
        )
        mac = compute_domain_hmac(self._clearance_key, DOMAIN_QUEUE_CLEARANCE, queue_clearance_body(unsealed))
        return unsealed.model_copy(update={"queue_clearance_mac": mac})

    def _store_clearance(self, record_id: str, cmd: SignedLedgerCommand, purpose: str, now: datetime) -> None:
        auth = cmd.authorization
        cur = self._conn.execute(
            "UPDATE pending_items SET status = ?, resolved_by = ?, reason_code = ?, sod_override_reason = ?, "
            " auth_mode = ?, signature_ed25519 = ?, nonce = ?, issued_at_utc = ?, expires_at_utc = ?, "
            " charter_hash_sha256 = ?, queue_clearance_mac = ?, command_json = ?, "
            " opened_by = NULL, opened_at_utc = NULL "
            "WHERE record_id = ? AND status IN (?, ?, ?)",
            (
                CLEARED,
                auth.principal_id,
                auth.reason_code,
                auth.sod_override_reason,
                auth.mode,
                auth.signature_ed25519,
                auth.nonce,
                auth.issued_at_utc.isoformat(),
                auth.expires_at_utc.isoformat(),
                auth.charter_hash_sha256,
                cmd.queue_clearance_mac,
                cmd.model_dump_json(),
                record_id,
                PENDING,
                HELD,
                CLEARED,
            ),
        )
        if cur.rowcount != 1:
            raise GovernanceError("CONCURRENT_RESOLUTION", f"Record {record_id} was resolved concurrently.")
        self._conn.execute(
            "INSERT INTO used_nonces (nonce, principal_id, purpose, auth_mode, signature_ed25519, issued_at_utc, "
            " expires_at_utc, charter_hash_sha256, source_document_sha256, queue_clearance_mac, consumed_at_utc) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                auth.nonce,
                auth.principal_id,
                purpose,
                auth.mode,
                auth.signature_ed25519,
                auth.issued_at_utc.isoformat(),
                auth.expires_at_utc.isoformat(),
                auth.charter_hash_sha256,
                cmd.source_document_sha256,
                cmd.queue_clearance_mac,
                now.isoformat(),
            ),
        )

    def _release_t1_reservations_locked(self, idempotency_key: str, *, include_exposure_ledger: bool = True) -> None:
        self._conn.execute("DELETE FROM t1_supplier_sku_ledger WHERE idempotency_key = ?", (idempotency_key,))
        if include_exposure_ledger:
            self._conn.execute("DELETE FROM t1_exposure_ledger WHERE idempotency_key = ?", (idempotency_key,))

    def release_t1_reservations(self, idempotency_key: str, *, include_exposure_ledger: bool = True) -> None:
        """Remove active T1 per-(supplier, sku) and optionally cumulative exposure reservations."""
        with sqlite_tx(self._conn):
            self._release_t1_reservations_locked(
                idempotency_key, include_exposure_ledger=include_exposure_ledger
            )

    def _void_clearance(self, record_id: str, status: str) -> None:
        row = self._conn.execute(
            "SELECT idempotency_key FROM pending_items WHERE record_id = ?", (record_id,)
        ).fetchone()
        self._conn.execute(
            "UPDATE pending_items SET status = ?, resolved_by = NULL, reason_code = NULL, sod_override_reason = NULL, "
            " auth_mode = NULL, signature_ed25519 = NULL, nonce = NULL, issued_at_utc = NULL, expires_at_utc = NULL, "
            " charter_hash_sha256 = NULL, queue_clearance_mac = NULL, command_json = NULL, opened_by = NULL, "
            " opened_at_utc = NULL, applying_started_epoch = NULL, lease_token = NULL WHERE record_id = ?",
            (status, record_id),
        )
        if row is not None:
            self._release_t1_reservations_locked(str(row[0]))

    def _clear_standing(
        self, record_id: str, staged: StagedOperationProposal, verdict: PolicyVerdict, now: datetime
    ) -> SignedLedgerCommand:
        auth = AuthorizationProof(
            mode="STANDING_CHARTER",
            charter_hash_sha256=verdict.charter_hash,
            principal_id=self.charter.standing_principal_id,
            nonce=f"t1-{uuid.uuid4().hex}",
            issued_at_utc=now,
            expires_at_utc=now + timedelta(seconds=T1_CLEARANCE_TTL_SECONDS),
            signature_ed25519=None,
            reason_code="T1_STANDING_CHARTER_IN_BAND",
        )
        cmd = self._seal(record_id, _staged_to_doc(staged), auth)
        self._store_clearance(record_id, cmd, "STANDING_CHARTER", now)
        self._conn.execute(
            "INSERT INTO t1_exposure_ledger "
            "(idempotency_key, operation, supplier_tax_id, currency, exposure_minor, cleared_at_epoch, cleared_at_utc) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(idempotency_key) DO NOTHING",
            (
                staged.idempotency_key,
                staged.operation.value,
                staged.supplier_tax_id,
                staged.currency,
                staged.computed_exposure_minor,
                now.timestamp(),
                now.isoformat(),
            ),
        )
        sku_agg: dict[str, tuple[str, Decimal, int]] = {}
        for ln in staged.lines:
            qty = parse_decimal(ln.qty_decimal)
            exp = line_amount_minor(qty, ln.unit_price_minor)
            prev = sku_agg.get(ln.sku)
            if prev is None:
                sku_agg[ln.sku] = (ln.uom_code, qty, exp)
            else:
                sku_agg[ln.sku] = (prev[0], prev[1] + qty, prev[2] + exp)
        for sku, (uom, qty, exp) in sku_agg.items():
            self._conn.execute(
                "INSERT INTO t1_supplier_sku_ledger "
                "(idempotency_key, supplier_tax_id, sku, uom_code, qty_decimal, exposure_minor, status, "
                " cleared_at_epoch, cleared_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(idempotency_key, sku) DO UPDATE SET status = excluded.status, "
                " cleared_at_epoch = excluded.cleared_at_epoch, cleared_at_utc = excluded.cleared_at_utc",
                (
                    staged.idempotency_key,
                    staged.supplier_tax_id,
                    sku,
                    uom,
                    f"{qty:.4f}",
                    exp,
                    CLEARED,
                    now.timestamp(),
                    now.isoformat(),
                ),
            )
        return cmd

    def release_held(self, *, now_utc: datetime) -> list[tuple[str, SignedLedgerCommand | str]]:
        """After a re-arm: clear held drafts that still qualify for T1, queue the rest for a human."""
        now = ensure_utc(now_utc)
        released: list[tuple[str, SignedLedgerCommand | str]] = []
        if self._controller.t1_paused:
            return released
        with sqlite_tx(self._conn):
            rows = self._conn.execute(
                "SELECT record_id, staged_json FROM pending_items WHERE status = ? ORDER BY created_at_utc, record_id",
                (HELD,),
            ).fetchall()
            for record_id, staged_json in rows:
                staged = _doc_to_staged(json.loads(staged_json))
                verdict = self._evaluate(staged, now)
                if verdict.straight_through:
                    released.append(("STRAIGHT_THROUGH", self._clear_standing(record_id, staged, verdict, now)))
                    continue
                self._conn.execute(
                    "UPDATE pending_items SET status = ?, breaches_json = ?, owner_only = ? WHERE record_id = ?",
                    (PENDING, json.dumps(list(verdict.breaches)), int(verdict.owner_only), record_id),
                )
                released.append(("QUEUED", record_id))
        return released

    # -- human review ------------------------------------------------------------

    def _require_named_signer(self, principal_id: str) -> str:
        pid = principal_id.strip()
        if is_reserved_principal(pid):
            raise GovernanceError("RESERVED_SIGNER", f"{principal_id!r} is not a named human.")
        if pid not in self.charter.signers:
            raise GovernanceError("UNAUTHORIZED_SIGNER", f"{pid!r} is not listed in the Charter's signers.")
        return pid

    def open_for_review(self, record_id: str, principal_id: str, *, now_utc: datetime) -> None:
        """Open ONE pending item at a time per principal; the review clock starts here."""
        pid = self._require_named_signer(principal_id)
        with sqlite_tx(self._conn):
            other = self._conn.execute(
                "SELECT record_id FROM pending_items WHERE status = ? AND opened_by = ? AND record_id != ?",
                (PENDING, pid, record_id),
            ).fetchone()
            if other is not None:
                raise GovernanceError(
                    "CONCURRENT_REVIEW_LIMIT", f"{pid} already has {other[0]} open; close it before {record_id}."
                )
            cur = self._conn.execute(
                "UPDATE pending_items SET opened_by = ?, opened_at_utc = ? WHERE record_id = ? AND status = ?",
                (pid, ensure_utc(now_utc).isoformat(), record_id, PENDING),
            )
            if cur.rowcount != 1:
                raise GovernanceError("ITEM_NOT_PENDING", f"Record {record_id!r} does not exist or is not PENDING.")

    def close_review(self, record_id: str, principal_id: str) -> None:
        with sqlite_tx(self._conn):
            self._conn.execute(
                "UPDATE pending_items SET opened_by = NULL, opened_at_utc = NULL "
                "WHERE record_id = ? AND status = ? AND opened_by = ?",
                (record_id, PENDING, principal_id),
            )

    def _envelope(self, operation: str) -> OperationEnvelope:
        envelope = self.charter.envelope_for(LedgerOperation(operation))
        if envelope is None:
            raise GovernanceError("NO_ENVELOPE_FOR_OPERATION", f"Charter has no envelope for {operation}.")
        return envelope

    def approve_and_build_command(
        self,
        record_id: str,
        *,
        auth_proof: AuthorizationProof,
        confirmed_exposure_minor: int,
        now_utc: datetime,
    ) -> SignedLedgerCommand:
        """Verify the review discipline and the signature, then clear the item (PENDING -> CLEARED)."""
        now = ensure_utc(now_utc)
        with sqlite_tx(self._conn):
            row = self._conn.execute(
                "SELECT operation, status, staged_json, min_review_seconds, computed_exposure_minor, owner_only, "
                "       opened_by, opened_at_utc FROM pending_items WHERE record_id = ?",
                (record_id,),
            ).fetchone()
            if row is None:
                raise GovernanceError("UNKNOWN_RECORD", f"Unknown pending record {record_id!r}.")
            operation, status, staged_json, min_review, exposure, owner_only, opened_by, opened_at = row
            if status != PENDING:
                raise GovernanceError("NOT_PENDING", f"Record {record_id} is in status={status}.")
            pid = self._require_named_signer(auth_proof.principal_id)
            if opened_by != pid or opened_at is None:
                raise GovernanceError("NOT_OPENED_BY_SIGNER", f"{pid} must open {record_id} before signing.")
            waited = (now - ensure_utc(datetime.fromisoformat(opened_at))).total_seconds()
            self._check_review_discipline(
                record_id,
                pid,
                operation,
                waited,
                int(min_review),
                int(exposure),
                bool(owner_only),
                confirmed_exposure_minor,
            )
            doc = json.loads(staged_json)
            sod_violation = check_untrusted_ai_sod(
                charter=self.charter,
                envelope=self._envelope(operation),
                source_taint=Taint(doc["source_taint"]),
                initiator_id=doc.get("initiator_id"),
                approver_id=pid,
                sod_override_reason=auth_proof.sod_override_reason,
            )
            if sod_violation is not None:
                raise GovernanceError(*sod_violation)
            self._check_approval_proof(auth_proof, doc, pid, now)
            cmd = self._seal(record_id, doc, auth_proof)
            self._store_clearance(record_id, cmd, "APPROVAL", now)
            self._record_decision(operation, pid, "APPROVED", waited, int(min_review), now)
            self._check_rubber_stamp(operation, now)
        return cmd

    def _check_review_discipline(
        self,
        record_id: str,
        pid: str,
        operation: str,
        waited: float,
        min_review: int,
        exposure: int,
        owner_only: bool,
        confirmed_exposure_minor: int,
    ) -> None:
        if exposure > self.charter.max_loss_minor:
            raise GovernanceError("EXCEEDS_CHARTER_MAX_LOSS", f"Exposure {exposure} exceeds the Charter cap.")
        if owner_only and pid != self._envelope(operation).owner:
            raise GovernanceError(
                "APPROVER_INSUFFICIENT_AUTHORITY",
                f"Exposure {exposure} is above the {operation} envelope; only its owner may approve {record_id}.",
            )
        if waited < min_review:
            raise GovernanceError("MIN_REVIEW_TIME_NOT_MET", f"Waited {waited:.1f}s < required {min_review}s.")
        if confirmed_exposure_minor != exposure:
            raise GovernanceError(
                "COGNITIVE_CHALLENGE_FAILED", f"Confirmed exposure {confirmed_exposure_minor} != computed {exposure}."
            )

    def _check_approval_proof(self, proof: AuthorizationProof, doc: dict[str, Any], pid: str, now: datetime) -> None:
        if proof.mode != "NAMED_SIGNER_ED25519":
            raise GovernanceError("INVALID_AUTH_MODE", "A human approval must be a NAMED_SIGNER_ED25519 proof.")
        ttl = (proof.expires_at_utc - proof.issued_at_utc).total_seconds()
        if ttl <= 0 or ttl > MAX_IRREVERSIBLE_TTL_SECONDS:
            raise GovernanceError("APPROVAL_TTL_EXCEEDED", f"Approval TTL {ttl:.1f}s exceeds the 120s limit.")
        if now < proof.issued_at_utc or now >= proof.expires_at_utc:
            raise GovernanceError("APPROVAL_EXPIRED_OR_NOT_YET_VALID", "Approval timestamp outside valid window.")
        if proof.charter_hash_sha256 != self.charter.charter_hash():
            raise GovernanceError("CHARTER_HASH_MISMATCH", "Approval was signed under a different Charter.")
        if self._conn.execute("SELECT 1 FROM used_nonces WHERE nonce = ?", (proof.nonce,)).fetchone() is not None:
            raise GovernanceError("NONCE_REPLAY_DETECTED", f"Nonce {proof.nonce!r} already consumed.")
        body = build_approval_signing_payload(
            idempotency_key=doc["idempotency_key"],
            erp_external_ref=doc["erp_external_ref"],
            content_hash_sha256=doc["content_hash_sha256"],
            charter_hash_sha256=proof.charter_hash_sha256,
            mode=proof.mode,
            principal_id=pid,
            nonce=proof.nonce,
            issued_at_utc=proof.issued_at_utc,
            expires_at_utc=proof.expires_at_utc,
            reason_code=proof.reason_code,
            initiator_id=doc.get("initiator_id"),
            sod_override_reason=proof.sod_override_reason,
        )
        if not self._approver_keys.verify_principal(pid, DOMAIN_APPROVAL, body, proof.signature_ed25519):
            raise GovernanceError("ED25519_SIGNATURE_INVALID", f"Invalid Ed25519 signature for {pid!r}.")

    def reject(self, record_id: str, *, proof: RejectProof, now_utc: datetime) -> None:
        """Signed veto by a Charter signer. Terminal: the same document needs a new revision to return."""
        now = ensure_utc(now_utc)
        with sqlite_tx(self._conn):
            row = self._conn.execute(
                "SELECT operation, idempotency_key, min_review_seconds, status FROM pending_items WHERE record_id = ?",
                (record_id,),
            ).fetchone()
            if row is None or row[3] not in (PENDING, HELD):
                raise GovernanceError("NOT_PENDING", f"Record {record_id} is not PENDING or HELD.")
            operation, idempotency_key, min_review, _ = row
            pid = self._require_named_signer(proof.principal_id)
            if proof.record_id != record_id or proof.idempotency_key != idempotency_key:
                raise GovernanceError("REJECT_BINDING_MISMATCH", "Veto was signed for a different item.")
            ttl = (proof.expires_at_utc - proof.issued_at_utc).total_seconds()
            if ttl <= 0 or ttl > MAX_IRREVERSIBLE_TTL_SECONDS:
                raise GovernanceError("REJECT_TTL_EXCEEDED", f"Veto TTL {ttl:.1f}s exceeds the 120s limit.")
            if now < proof.issued_at_utc or now >= proof.expires_at_utc:
                raise GovernanceError("REJECT_EXPIRED_OR_NOT_YET_VALID", "Veto timestamp outside valid window.")
            if self._conn.execute("SELECT 1 FROM used_nonces WHERE nonce = ?", (proof.nonce,)).fetchone() is not None:
                raise GovernanceError("NONCE_REPLAY_DETECTED", f"Nonce {proof.nonce!r} already consumed.")
            if not self._approver_keys.verify_principal(
                pid, DOMAIN_REJECT, proof.signing_body(), proof.signature_ed25519
            ):
                raise GovernanceError("REJECT_SIGNATURE_INVALID", f"Invalid Ed25519 veto signature for {pid!r}.")
            self._conn.execute(
                "UPDATE pending_items SET status = ?, resolved_by = ?, resolved_at_utc = ?, reason_code = ?, "
                " reject_signature_ed25519 = ?, reject_nonce = ?, opened_by = NULL, opened_at_utc = NULL "
                "WHERE record_id = ?",
                (REJECTED, pid, now.isoformat(), proof.reason_code, proof.signature_ed25519, proof.nonce, record_id),
            )
            self._conn.execute(
                "INSERT INTO used_nonces (nonce, principal_id, purpose, signature_ed25519, issued_at_utc, "
                " expires_at_utc, consumed_at_utc) VALUES (?, ?, 'REJECT', ?, ?, ?, ?)",
                (
                    proof.nonce,
                    pid,
                    proof.signature_ed25519,
                    proof.issued_at_utc.isoformat(),
                    proof.expires_at_utc.isoformat(),
                    now.isoformat(),
                ),
            )
            self._record_decision(operation, pid, "REJECTED", 0.0, int(min_review), now)
            self._release_t1_reservations_locked(idempotency_key)

    # -- anti-rubber-stamp telemetry -----------------------------------------------

    def _record_decision(
        self, operation: str, pid: str, decision: str, waited: float, min_review: int, now: datetime
    ) -> None:
        self._conn.execute(
            "INSERT INTO review_telemetry (operation, principal_id, decision, waited_seconds, min_review_seconds, "
            " ts_epoch, ts_utc) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (operation, pid, decision, waited, min_review, now.timestamp(), now.isoformat()),
        )

    def _check_rubber_stamp(self, operation: str, now: datetime) -> None:
        """Look at the last 20 approvals (vetoes do not reset the streak) for two mechanical patterns."""
        rows = self._conn.execute(
            "SELECT id, waited_seconds, min_review_seconds, ts_epoch FROM review_telemetry "
            "WHERE operation = ? AND decision = 'APPROVED' AND min_review_seconds > 0 ORDER BY id DESC LIMIT ?",
            (operation, VELOCITY_WINDOW),
        ).fetchall()
        if len(rows) < VELOCITY_WINDOW:
            return
        oldest_id, oldest_epoch = rows[-1][0], rows[-1][3]
        waits = [float(r[1]) for r in rows]
        ratios = [float(r[1]) / float(r[2]) for r in rows]
        rule: str | None = None
        if sum(1 for ratio in ratios if ratio <= RUSHED_FACTOR) >= RUSHED_MIN_COUNT:
            rule = "RUSHED_18_OF_20"
        else:
            vetoes = self._conn.execute(
                "SELECT COUNT(*) FROM review_telemetry WHERE operation = ? AND decision = 'REJECTED' AND id > ?",
                (operation, oldest_id),
            ).fetchone()[0]
            steady = statistics.pstdev(waits) <= CADENCE_MAX_STDEV_SECONDS
            quick = statistics.median(ratios) <= CADENCE_MEDIAN_FACTOR
            if steady and quick and vetoes / (vetoes + VELOCITY_WINDOW) < CADENCE_MAX_REJECT_RATE:
                rule = "MECHANICAL_CADENCE"
        if rule is None or self._controller.has_rubber_stamp_alert_since(operation, oldest_epoch):
            return
        self._controller.record_rubber_stamp_alert(operation, rule, now)

    # -- execution lifecycle (driven by the control-plane coordinator) ---------------

    def get_status(self, record_id: str) -> str | None:
        row = self._conn.execute("SELECT status FROM pending_items WHERE record_id = ?", (record_id,)).fetchone()
        return str(row[0]) if row else None

    def _set_t1_sku_status_for_record(self, record_id: str, new_status: str) -> None:
        row = self._conn.execute(
            "SELECT idempotency_key FROM pending_items WHERE record_id = ?", (record_id,)
        ).fetchone()
        if row is not None:
            self._conn.execute(
                "UPDATE t1_supplier_sku_ledger SET status = ? WHERE idempotency_key = ?",
                (new_status, str(row[0])),
            )

    def mark_applying(self, record_id: str, *, lease_token: int, now_utc: datetime) -> None:
        """CLEARED -> APPLYING under a lease; only the holder of `lease_token` may finish the item."""
        cur = self._conn.execute(
            "UPDATE pending_items SET status = ?, applying_started_epoch = ?, lease_token = ? "
            "WHERE record_id = ? AND status = ?",
            (APPLYING, ensure_utc(now_utc).timestamp(), lease_token, record_id, CLEARED),
        )
        if cur.rowcount != 1:
            raise GovernanceError("NOT_CLEARED", f"Record {record_id} is not CLEARED for execution.")
        self._set_t1_sku_status_for_record(record_id, APPLYING)

    def mark_applied(self, record_id: str, *, lease_token: int, now_utc: datetime) -> None:
        """APPLYING -> APPLIED, refusing loudly if the lease was revoked in the meantime."""
        cur = self._conn.execute(
            "UPDATE pending_items SET status = ?, resolved_at_utc = ? "
            "WHERE record_id = ? AND status = ? AND lease_token = ?",
            (APPLIED, ensure_utc(now_utc).isoformat(), record_id, APPLYING, lease_token),
        )
        if cur.rowcount != 1:
            raise GovernanceError("LEASE_REVOKED", f"Record {record_id} is no longer leased with token {lease_token}.")
        self._set_t1_sku_status_for_record(record_id, APPLIED)

    def stale_applying(self, *, now_utc: datetime, stale_after_seconds: float) -> list[tuple[str, str]]:
        """`(record_id, command_json)` of items that have been APPLYING for at least `stale_after_seconds`."""
        rows = self._conn.execute(
            "SELECT record_id, command_json FROM pending_items WHERE status = ? AND applying_started_epoch <= ? "
            "ORDER BY applying_started_epoch, record_id",
            (APPLYING, ensure_utc(now_utc).timestamp() - stale_after_seconds),
        ).fetchall()
        return [(str(r[0]), str(r[1])) for r in rows]

    def adopt_lease(self, record_id: str, *, lease_token: int) -> None:
        """Recovery takes an APPLYING item over: the previous holder's lease stops being valid."""
        cur = self._conn.execute(
            "UPDATE pending_items SET lease_token = ? WHERE record_id = ? AND status = ?",
            (lease_token, record_id, APPLYING),
        )
        if cur.rowcount != 1:
            raise GovernanceError("LEASE_REVOKED", f"Record {record_id} is no longer APPLYING.")

    def revert_to_cleared(self, record_id: str, *, lease_token: int) -> None:
        """APPLYING -> CLEARED after the ERP definitely refused the write; the clearance can be retried."""
        cur = self._conn.execute(
            "UPDATE pending_items SET status = ?, applying_started_epoch = NULL, lease_token = NULL "
            "WHERE record_id = ? AND status = ? AND lease_token = ?",
            (CLEARED, record_id, APPLYING, lease_token),
        )
        if cur.rowcount == 1:
            self._set_t1_sku_status_for_record(record_id, CLEARED)

    def reopen_after_abort(self, record_id: str, *, lease_token: int, expired: bool) -> None:
        """An aborted write: back to PENDING for a fresh decision, or EXPIRED if it can no longer be posted."""
        cur = self._conn.execute(
            "SELECT 1 FROM pending_items WHERE record_id = ? AND status = ? AND lease_token = ?",
            (record_id, APPLYING, lease_token),
        ).fetchone()
        if cur is None:
            raise GovernanceError("LEASE_REVOKED", f"Record {record_id} is no longer leased with token {lease_token}.")
        self._void_clearance(record_id, EXPIRED if expired else PENDING)


def _doc_to_staged(doc: dict[str, Any]) -> StagedOperationProposal:
    return StagedOperationProposal(
        idempotency_key=doc["idempotency_key"],
        erp_external_ref=doc["erp_external_ref"],
        operation=LedgerOperation(doc["operation"]),
        po_number=doc["po_number"],
        supplier_tax_id=doc["supplier_tax_id"],
        doc_number=doc["doc_number"],
        currency=doc["currency"],
        lines=tuple(CommandLine.model_validate(ln) for ln in doc["lines"]),
        risk_tier=RiskTier(doc["risk_tier"]),
        source_taint=Taint(doc["source_taint"]),
        computed_exposure_minor=int(doc["computed_exposure_minor"]),
        content_hash_sha256=doc["content_hash_sha256"],
        source_document_sha256=doc["source_document_sha256"],
        initiator_id=doc.get("initiator_id"),
    )
