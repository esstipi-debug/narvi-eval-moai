"""Audit ledger, command authorization and ERP writeback under a fenced claim.

`IdempotentWritebackEngine` is the last gate before the external ledger. It trusts nothing a
command says about itself:

  - the risk tier is derived from the operation (`derive_risk_tier`), never read from the command;
  - the content hash is recomputed over every field that decides what is written and where it is
    deduplicated, and the exposure is recomputed from the lines with the core's own valuation;
  - the command must carry the approval queue's clearance seal, so nothing reaches the ERP
    without having been routed by the queue, whether unattended (T1) or human-approved (T2);
  - irreversible operations need a named Charter signer; unattended clearance is refused for
    them and for anything extracted by an untrusted model;
  - Charter limits, envelope ownership and signer membership are checked again here.

The engine never executes a command end to end by itself: `ControlPlaneCoordinator` is the single
entry point and composes it with the subledger and the queue.

`PersistentAuditLedger` keeps the external id, content hash and the full authorization evidence
(signature, nonce, window, Charter hash, source-document hash, clearance seal) of every applied
command. A rollback marks the row `ROLLED_BACK`; rows are never deleted.

`run_fail_closed_sql_audit` lives in `sql_audit`; it is still importable from here, where it used to be.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import sqlite3
from typing import Any

from .adapters.port import ExternalLedgerPort, WritebackExecutionError
from .charter import T1_WINDOW_SECONDS, OperationEnvelope, SignedCharter, anchor_charter, is_reserved_principal
from .crypto import DOMAIN_APPROVAL, MAX_IRREVERSIBLE_TTL_SECONDS, PublicKeyRegistry, canonical_hash
from .erp_double import SimulatedExternalERP, SimulatedTimeoutAfterCommit  # still importable from here
from .proofs import approval_signing_payload_for, check_untrusted_ai_sod, verify_queue_clearance
from .sql_audit import run_fail_closed_sql_audit
from .tx import DbTarget, ensure_column, open_wal, sqlite_tx
from .wire import (
    CommandLine,
    LedgerOperation,
    RiskTier,
    SignedLedgerCommand,
    Taint,
    derive_risk_tier,
    ensure_utc,
    line_amount_minor,
    parse_decimal,
)

ExposureValuer = Callable[[LedgerOperation, tuple[CommandLine, ...]], int]

_AUDIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_entries (
    idempotency_key TEXT PRIMARY KEY,
    erp_external_ref TEXT NOT NULL UNIQUE,
    operation TEXT NOT NULL,
    po_number TEXT NOT NULL,
    supplier_tax_id TEXT,
    currency TEXT,
    computed_exposure_minor INTEGER,
    envelope_max_exposure_minor INTEGER,
    source_taint TEXT,
    initiator_id TEXT,
    sod_override_reason TEXT,
    content_hash_sha256 TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    external_id TEXT NOT NULL,
    status TEXT NOT NULL,
    rollback_reason TEXT,
    applied_at_utc TEXT NOT NULL,
    created_at_epoch REAL,
    rolled_back_at_utc TEXT,
    auth_mode TEXT NOT NULL,
    signature_ed25519 TEXT,
    nonce TEXT NOT NULL,
    issued_at_utc TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL,
    charter_hash_sha256 TEXT NOT NULL,
    source_document_sha256 TEXT,
    queue_record_id TEXT NOT NULL,
    queue_clearance_mac TEXT NOT NULL,
    fencing_token INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_t1_window
    ON audit_entries(auth_mode, operation, supplier_tax_id, currency, created_at_epoch);
CREATE TABLE IF NOT EXISTS audit_claims (
    idempotency_key TEXT PRIMARY KEY,
    fencing_token INTEGER NOT NULL,
    claimed_at_epoch REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS fencing_counter (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    value INTEGER NOT NULL
);
"""

__all__ = [
    "IdempotentWritebackEngine",
    "PersistentAuditLedger",
    "SimulatedExternalERP",
    "SimulatedTimeoutAfterCommit",
    "WritebackExecutionError",
    "WritebackOutcome",
    "run_fail_closed_sql_audit",
]


@dataclass(frozen=True)
class WritebackOutcome:
    applied: bool
    idempotent_skip: bool
    external_id: str


class PersistentAuditLedger:
    """Writeback ledger: applied commands with their evidence, and the fenced in-flight claims."""

    def __init__(self, db: DbTarget) -> None:
        self._conn, self._owns_conn = open_wal(db, _AUDIT_SCHEMA)
        self._migrate_schema()

    def _migrate_schema(self) -> None:
        for col, defn in (
            ("supplier_tax_id", "TEXT"),
            ("currency", "TEXT"),
            ("computed_exposure_minor", "INTEGER"),
            ("envelope_max_exposure_minor", "INTEGER"),
            ("source_taint", "TEXT"),
            ("initiator_id", "TEXT"),
            ("sod_override_reason", "TEXT"),
            ("created_at_epoch", "REAL"),
        ):
            ensure_column(self._conn, "audit_entries", col, defn)
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_audit_t1_window "
            "ON audit_entries(auth_mode, operation, supplier_tax_id, currency, created_at_epoch)"
        )

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    def close(self) -> None:
        if self._owns_conn:
            self._conn.close()

    def get(self, idempotency_key: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT idempotency_key, erp_external_ref, operation, po_number, supplier_tax_id, currency, "
            "       computed_exposure_minor, source_taint, initiator_id, sod_override_reason, "
            "       content_hash_sha256, principal_id, reason_code, external_id, status, rollback_reason "
            "FROM audit_entries WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        if row is None:
            return None
        keys = (
            "idempotency_key",
            "erp_external_ref",
            "operation",
            "po_number",
            "supplier_tax_id",
            "currency",
            "computed_exposure_minor",
            "source_taint",
            "initiator_id",
            "sod_override_reason",
            "content_hash_sha256",
            "principal_id",
            "reason_code",
            "external_id",
            "status",
            "rollback_reason",
        )
        return dict(zip(keys, row, strict=True))

    def count_entries(self) -> int:
        return int(self._conn.execute("SELECT COUNT(*) FROM audit_entries").fetchone()[0])

    def claim(self, idempotency_key: str, *, now_epoch: float, stale_after_seconds: float) -> int:
        """Take (or take over a stale) in-flight claim and return its new, strictly larger fencing token."""
        with sqlite_tx(self._conn):
            held = self._conn.execute(
                "SELECT claimed_at_epoch FROM audit_claims WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            if held is not None and now_epoch - float(held[0]) < stale_after_seconds:
                raise WritebackExecutionError(
                    "CONCURRENT_IN_FLIGHT_CLAIM", f"Key {idempotency_key} is being written by another worker."
                )
            self._conn.execute(
                "INSERT INTO fencing_counter (id, value) VALUES (1, 1) ON CONFLICT(id) DO UPDATE SET value = value + 1"
            )
            token = int(self._conn.execute("SELECT value FROM fencing_counter WHERE id = 1").fetchone()[0])
            self._conn.execute(
                "INSERT INTO audit_claims (idempotency_key, fencing_token, claimed_at_epoch) VALUES (?, ?, ?) "
                "ON CONFLICT(idempotency_key) DO UPDATE SET fencing_token = excluded.fencing_token, "
                " claimed_at_epoch = excluded.claimed_at_epoch",
                (idempotency_key, token, now_epoch),
            )
        return token

    def claim_token(self, idempotency_key: str) -> int | None:
        row = self._conn.execute(
            "SELECT fencing_token FROM audit_claims WHERE idempotency_key = ?", (idempotency_key,)
        ).fetchone()
        return None if row is None else int(row[0])

    def release(self, idempotency_key: str, *, fencing_token: int) -> None:
        with sqlite_tx(self._conn):
            self._conn.execute(
                "DELETE FROM audit_claims WHERE idempotency_key = ? AND fencing_token = ?",
                (idempotency_key, fencing_token),
            )

    def record_applied(
        self,
        *,
        cmd: SignedLedgerCommand,
        external_id: str,
        fencing_token: int,
        now_utc: datetime,
        envelope_max_exposure_minor: int | None = None,
    ) -> None:
        """Insert the applied row with its evidence and drop the claim; refuses a revoked claim."""
        auth = cmd.authorization
        ts = ensure_utc(now_utc)
        with sqlite_tx(self._conn):
            released = self._conn.execute(
                "DELETE FROM audit_claims WHERE idempotency_key = ? AND fencing_token = ?",
                (cmd.idempotency_key, fencing_token),
            )
            if released.rowcount != 1:
                raise WritebackExecutionError(
                    "LEASE_REVOKED", f"Claim {fencing_token} on {cmd.idempotency_key} is no longer held."
                )
            self._conn.execute(
                "INSERT INTO audit_entries (idempotency_key, erp_external_ref, operation, po_number, "
                " supplier_tax_id, currency, computed_exposure_minor, envelope_max_exposure_minor, "
                " source_taint, initiator_id, sod_override_reason, content_hash_sha256, principal_id, "
                " reason_code, external_id, status, applied_at_utc, created_at_epoch, auth_mode, "
                " signature_ed25519, nonce, issued_at_utc, expires_at_utc, charter_hash_sha256, "
                " source_document_sha256, queue_record_id, queue_clearance_mac, fencing_token) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'APPLIED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    cmd.idempotency_key,
                    cmd.erp_external_ref,
                    cmd.operation.value,
                    cmd.po_number,
                    cmd.supplier_tax_id,
                    cmd.currency,
                    cmd.computed_exposure_minor,
                    envelope_max_exposure_minor,
                    cmd.source_taint.value,
                    cmd.initiator_id,
                    auth.sod_override_reason,
                    cmd.content_hash_sha256,
                    auth.principal_id,
                    auth.reason_code,
                    external_id,
                    ts.isoformat(),
                    ts.timestamp(),
                    auth.mode,
                    auth.signature_ed25519,
                    auth.nonce,
                    auth.issued_at_utc.isoformat(),
                    auth.expires_at_utc.isoformat(),
                    auth.charter_hash_sha256,
                    cmd.source_document_sha256,
                    cmd.queue_record_id,
                    cmd.queue_clearance_mac,
                    fencing_token,
                ),
            )

    def mark_rolled_back(self, idempotency_key: str, reason: str, now_utc: datetime) -> None:
        """Append-only rollback record: the audit row is never deleted."""
        with sqlite_tx(self._conn):
            self._conn.execute(
                "UPDATE audit_entries SET status = 'ROLLED_BACK', rollback_reason = ?, rolled_back_at_utc = ? "
                "WHERE idempotency_key = ? AND status = 'APPLIED'",
                (reason, ensure_utc(now_utc).isoformat(), idempotency_key),
            )


class IdempotentWritebackEngine:
    """Authorizes a cleared command and writes it to the ERP exactly once, under a fenced claim."""

    def __init__(
        self,
        *,
        audit_ledger: PersistentAuditLedger,
        erp: ExternalLedgerPort,
        charter: SignedCharter,
        executive_keys: PublicKeyRegistry,
        approver_keys: PublicKeyRegistry,
        clearance_key: bytes,
        exposure_valuer: ExposureValuer,
        claim_stale_seconds: float = 300.0,
        now_utc: datetime | None = None,
    ) -> None:
        self.audit = audit_ledger
        self.erp = erp
        self.charter = charter
        self._exec_keys = executive_keys
        self._approver_keys = approver_keys
        self._clearance_key = clearance_key
        self._exposure_valuer = exposure_valuer
        self._claim_stale_seconds = claim_stale_seconds
        anchor_charter(audit_ledger.connection, charter, executive_keys, now_utc=now_utc or datetime.now(timezone.utc))

    # -- authorization -------------------------------------------------------------

    def verify_command_authorization(self, cmd: SignedLedgerCommand) -> None:
        """Fail closed unless `cmd` is intact, cleared by the queue and authorized under the Charter.

        The validity window is judged apart, by `verify_window`: settling a command the ERP
        already holds must not depend on the clock.
        """
        self._verify_integrity(cmd)
        self._verify_charter_terms(cmd)
        if cmd.authorization.mode == "STANDING_CHARTER":
            self._verify_standing_charter(cmd)
        else:
            self._verify_named_signer(cmd)

    def _verify_integrity(self, cmd: SignedLedgerCommand) -> None:
        auth = cmd.authorization
        if canonical_hash(cmd.canonical_content_body()) != cmd.content_hash_sha256:
            raise WritebackExecutionError("CONTENT_HASH_MISMATCH", "Command payload diverged from its content hash.")
        if cmd.risk_tier != derive_risk_tier(cmd.operation):
            raise WritebackExecutionError(
                "RISK_TIER_MISMATCH", f"{cmd.operation.value} is {derive_risk_tier(cmd.operation).value} by definition."
            )
        if not self.charter.verify(self._exec_keys):
            raise WritebackExecutionError("CHARTER_INVALID", "Charter has no signers or its signature is invalid.")
        if auth.charter_hash_sha256 != self.charter.charter_hash():
            raise WritebackExecutionError("CHARTER_HASH_MISMATCH", "Command bound to a stale or unknown Charter.")
        standing = auth.mode == "STANDING_CHARTER"
        if standing and cmd.risk_tier == RiskTier.IRREVERSIBLE:
            raise WritebackExecutionError(
                "IRREVERSIBLE_REQUIRES_NAMED_SIGNER", "An irreversible operation is never cleared unattended."
            )
        if standing and cmd.source_taint == Taint.UNTRUSTED_AI:
            raise WritebackExecutionError(
                "UNTRUSTED_AI_FORBIDDEN_IN_T1", "Content extracted by an untrusted model needs a named signer."
            )
        if not verify_queue_clearance(self._clearance_key, cmd):
            raise WritebackExecutionError("QUEUE_CLEARANCE_INVALID", "Command was not cleared by the approval queue.")

    def _verify_charter_terms(self, cmd: SignedLedgerCommand) -> None:
        expected = self._exposure_valuer(cmd.operation, cmd.lines)
        if expected != cmd.computed_exposure_minor:
            raise WritebackExecutionError(
                "EXPOSURE_MISMATCH", f"Declared exposure {cmd.computed_exposure_minor} != recomputed {expected}."
            )
        if cmd.computed_exposure_minor > self.charter.max_loss_minor:
            raise WritebackExecutionError(
                "EXCEEDS_CHARTER_MAX_LOSS",
                f"Exposure {expected} exceeds the Charter cap {self.charter.max_loss_minor}.",
            )
        if self.charter.envelope_for(cmd.operation) is None:
            raise WritebackExecutionError("NO_ENVELOPE_FOR_OPERATION", f"No envelope for {cmd.operation.value}.")

    def _verify_standing_charter(self, cmd: SignedLedgerCommand) -> None:
        envelope = self.charter.envelope_for(cmd.operation)
        if cmd.authorization.principal_id != self.charter.standing_principal_id:
            raise WritebackExecutionError(
                "STANDING_PRINCIPAL_MISMATCH", "An unattended command is attributed to the Charter itself."
            )
        within = envelope is not None and cmd.computed_exposure_minor <= envelope.max_exposure_minor
        if envelope is None or not envelope.allow_t1_straight_through or not within:
            raise WritebackExecutionError(
                "T1_NOT_ALLOWED_BY_CHARTER", f"{cmd.operation.value} at this exposure may not run unattended."
            )
        cutoff = cmd.authorization.issued_at_utc.timestamp() - T1_WINDOW_SECONDS
        conn = self.audit.connection
        rolling_env = int(
            conn.execute(
                "SELECT COALESCE(SUM(computed_exposure_minor), 0) FROM audit_entries "
                "WHERE auth_mode = 'STANDING_CHARTER' AND operation = ? AND supplier_tax_id = ? AND currency = ? "
                "  AND created_at_epoch > ? AND idempotency_key != ?",
                (cmd.operation.value, cmd.supplier_tax_id, cmd.currency, cutoff, cmd.idempotency_key),
            ).fetchone()[0]
        )
        if rolling_env > 0 and rolling_env + cmd.computed_exposure_minor > envelope.max_exposure_minor:
            raise WritebackExecutionError(
                "T1_ENVELOPE_CUMULATIVE_CAP_EXCEEDED",
                f"Rolling 24h T1 exposure ({rolling_env + cmd.computed_exposure_minor}) exceeds "
                f"{cmd.operation.value} envelope {envelope.max_exposure_minor} "
                f"for {cmd.supplier_tax_id}/{cmd.currency}.",
            )
        rolling_global = int(
            conn.execute(
                "SELECT COALESCE(SUM(computed_exposure_minor), 0) FROM audit_entries "
                "WHERE auth_mode = 'STANDING_CHARTER' AND created_at_epoch > ? AND idempotency_key != ?",
                (cutoff, cmd.idempotency_key),
            ).fetchone()[0]
        )
        if rolling_global + cmd.computed_exposure_minor > self.charter.max_loss_minor:
            raise WritebackExecutionError(
                "T1_CUMULATIVE_CAP_EXCEEDED",
                f"Rolling 24h global T1 exposure ({rolling_global + cmd.computed_exposure_minor}) exceeds "
                f"Charter cap {self.charter.max_loss_minor}.",
            )
        self._verify_standing_sku_ceilings(cmd, envelope)

    def _verify_standing_sku_ceilings(self, cmd: SignedLedgerCommand, envelope: OperationEnvelope) -> None:
        if envelope.max_supplier_sku_exposure_minor is None and envelope.max_supplier_sku_qty_decimal is None:
            return
        per_sku_exp: dict[str, int] = {}
        per_sku_qty: dict[str, Decimal] = {}
        for ln in cmd.lines:
            qty = parse_decimal(ln.qty_decimal)
            per_sku_exp[ln.sku] = per_sku_exp.get(ln.sku, 0) + line_amount_minor(qty, ln.unit_price_minor)
            per_sku_qty[ln.sku] = per_sku_qty.get(ln.sku, Decimal("0.0000")) + qty
        for sku, exp in per_sku_exp.items():
            if envelope.max_supplier_sku_exposure_minor is not None and exp > envelope.max_supplier_sku_exposure_minor:
                raise WritebackExecutionError(
                    "T1_SUPPLIER_SKU_CAP_EXCEEDED",
                    f"Command exceeds per-SKU standing exposure ceiling on {sku}.",
                )
            if (
                envelope.max_supplier_sku_qty_decimal is not None
                and per_sku_qty[sku] > parse_decimal(envelope.max_supplier_sku_qty_decimal)
            ):
                raise WritebackExecutionError(
                    "T1_SUPPLIER_SKU_QTY_CAP_EXCEEDED",
                    f"Command exceeds per-SKU standing qty ceiling on {sku}.",
                )

    def _verify_named_signer(self, cmd: SignedLedgerCommand) -> None:
        auth = cmd.authorization
        envelope = self.charter.envelope_for(cmd.operation)
        pid = auth.principal_id
        if is_reserved_principal(pid):
            raise WritebackExecutionError("RESERVED_SIGNER", f"{pid!r} is not a named human.")
        if pid not in self.charter.signers:
            raise WritebackExecutionError("UNAUTHORIZED_SIGNER", f"{pid!r} is not listed in the Charter's signers.")
        if envelope is not None and cmd.computed_exposure_minor > envelope.max_exposure_minor and pid != envelope.owner:
            raise WritebackExecutionError(
                "APPROVER_INSUFFICIENT_AUTHORITY", "Exposure above the envelope needs the envelope owner's signature."
            )
        if envelope is not None:
            sod_violation = check_untrusted_ai_sod(
                charter=self.charter,
                envelope=envelope,
                source_taint=cmd.source_taint,
                initiator_id=cmd.initiator_id,
                approver_id=pid,
                sod_override_reason=auth.sod_override_reason,
            )
            if sod_violation is not None:
                raise WritebackExecutionError(*sod_violation)
        body = approval_signing_payload_for(cmd)
        if not self._approver_keys.verify_principal(pid, DOMAIN_APPROVAL, body, auth.signature_ed25519):
            raise WritebackExecutionError("APPROVER_ED25519_INVALID", "Ed25519 approval signature rejected.")

    def verify_window(self, cmd: SignedLedgerCommand, now_utc: datetime) -> None:
        auth = cmd.authorization
        ttl = (auth.expires_at_utc - auth.issued_at_utc).total_seconds()
        if ttl <= 0 or ttl > MAX_IRREVERSIBLE_TTL_SECONDS:
            raise WritebackExecutionError("APPROVAL_TTL_EXCEEDED", f"TTL {ttl:.0f}s outside (0, 120].")
        now = ensure_utc(now_utc)
        if now < auth.issued_at_utc or now >= auth.expires_at_utc:
            raise WritebackExecutionError("APPROVAL_EXPIRED", "Authorization outside its validity window.")

    # -- idempotent execution ---------------------------------------------------------

    def settled_outcome(self, cmd: SignedLedgerCommand) -> WritebackOutcome | None:
        """The skip for a command already applied; a key reused with other content is a conflict."""
        entry = self.audit.get(cmd.idempotency_key)
        if entry is None:
            return None
        recorded = (entry["content_hash_sha256"], entry["operation"], entry["erp_external_ref"])
        if recorded != (cmd.content_hash_sha256, cmd.operation.value, cmd.erp_external_ref):
            raise WritebackExecutionError(
                "IDEMPOTENCY_KEY_CONTENT_CONFLICT",
                f"Key {cmd.idempotency_key!r} was already applied with different content.",
            )
        if entry["status"] != "APPLIED":
            raise WritebackExecutionError(
                "ROLLED_BACK_KEY_IMMUTABLE", f"Key {cmd.idempotency_key!r} was rolled back; stage a new command."
            )
        return WritebackOutcome(applied=False, idempotent_skip=True, external_id=entry["external_id"])

    def claim(self, cmd: SignedLedgerCommand, now_utc: datetime) -> int:
        return self.audit.claim(
            cmd.idempotency_key,
            now_epoch=ensure_utc(now_utc).timestamp(),
            stale_after_seconds=self._claim_stale_seconds,
        )

    def write_to_erp(self, cmd: SignedLedgerCommand, fencing_token: int) -> str:
        return self.erp.create_document(cmd, fencing_token=fencing_token)

    def settle(self, cmd: SignedLedgerCommand, external_id: str, fencing_token: int, now_utc: datetime) -> None:
        envelope = self.charter.envelope_for(cmd.operation)
        self.audit.record_applied(
            cmd=cmd,
            external_id=external_id,
            fencing_token=fencing_token,
            now_utc=now_utc,
            envelope_max_exposure_minor=envelope.max_exposure_minor if envelope else None,
        )
