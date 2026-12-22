"""What a signer signs: approval, veto and unlock proofs, and the approval queue's clearance seal.

Every proof is an Ed25519 signature under its own domain tag, over a body that names exactly what
is being authorized, with a single-use nonce and a validity window of at most
`MAX_IRREVERSIBLE_TTL_SECONDS`. The `sign_*` helpers are the approver's side; the components that
verify them rebuild the same body from their own records, never from what the proof claims.

The clearance seal is the queue's HMAC over the queue record, the content hash and the
authorization; the writeback engine refuses any command that does not carry a valid one.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from .charter import GovernanceError, OperationEnvelope, SignedCharter
from .crypto import (
    DOMAIN_APPROVAL,
    DOMAIN_QUEUE_CLEARANCE,
    DOMAIN_REJECT,
    DOMAIN_UNLOCK,
    MAX_IRREVERSIBLE_TTL_SECONDS,
    KeyPair,
    verify_domain_hmac,
)
from .ledger_types import StagedOperationProposal
from .wire import AuthorizationProof, RejectProof, SignedLedgerCommand, Taint, UnlockProof, ensure_utc


def check_untrusted_ai_sod(
    *,
    charter: SignedCharter,
    envelope: OperationEnvelope,
    source_taint: Taint,
    initiator_id: str | None,
    approver_id: str,
    sod_override_reason: str | None,
) -> tuple[str, str] | None:
    """Enforce Segregation of Duties on UNTRUSTED_AI items with optional owner override."""
    if not charter.require_sod_for_untrusted_ai or source_taint != Taint.UNTRUSTED_AI:
        return None
    if initiator_id is None or not initiator_id.strip():
        return (
            "SOD_INITIATOR_REQUIRED",
            "UNTRUSTED_AI operations require a non-empty initiator_id for Segregation of Duties.",
        )
    if sod_override_reason is not None and not sod_override_reason.strip():
        return ("SOD_SELF_APPROVAL_FORBIDDEN", "Owner SoD override requires a non-empty reason.")
    if sod_override_reason is not None and approver_id != envelope.owner:
        return (
            "SOD_OVERRIDE_OWNER_ONLY",
            f"Only envelope owner {envelope.owner!r} may exercise an SoD override; got {approver_id!r}.",
        )
    if approver_id == initiator_id:
        if approver_id == envelope.owner and sod_override_reason is not None:
            return None
        return (
            "SOD_SELF_APPROVAL_FORBIDDEN",
            f"Principal {approver_id!r} cannot self-approve UNTRUSTED_AI item they initiated without owner override.",
        )
    return None


def build_approval_signing_payload(
    *,
    idempotency_key: str,
    erp_external_ref: str,
    content_hash_sha256: str,
    charter_hash_sha256: str,
    mode: str,
    principal_id: str,
    nonce: str,
    issued_at_utc: datetime,
    expires_at_utc: datetime,
    reason_code: str,
    initiator_id: str | None = None,
    sod_override_reason: str | None = None,
) -> dict:
    return {
        "idempotency_key": idempotency_key,
        "erp_external_ref": erp_external_ref,
        "content_hash_sha256": content_hash_sha256,
        "charter_hash_sha256": charter_hash_sha256,
        "mode": mode,
        "principal_id": principal_id,
        "nonce": nonce,
        "issued_at_utc": ensure_utc(issued_at_utc).isoformat(),
        "expires_at_utc": ensure_utc(expires_at_utc).isoformat(),
        "reason_code": reason_code,
        "initiator_id": initiator_id,
        "sod_override_reason": sod_override_reason,
    }


def approval_signing_payload_for(cmd: SignedLedgerCommand) -> dict:
    """The exact payload an approver must have signed for this command to be authentic."""
    auth = cmd.authorization
    return build_approval_signing_payload(
        idempotency_key=cmd.idempotency_key,
        erp_external_ref=cmd.erp_external_ref,
        content_hash_sha256=cmd.content_hash_sha256,
        charter_hash_sha256=auth.charter_hash_sha256,
        mode=auth.mode,
        principal_id=auth.principal_id,
        nonce=auth.nonce,
        issued_at_utc=auth.issued_at_utc,
        expires_at_utc=auth.expires_at_utc,
        reason_code=auth.reason_code,
        initiator_id=cmd.initiator_id,
        sod_override_reason=auth.sod_override_reason,
    )


def _window(issued_at_utc: datetime, ttl_seconds: float) -> tuple[datetime, datetime]:
    if ttl_seconds <= 0 or ttl_seconds > MAX_IRREVERSIBLE_TTL_SECONDS:
        raise GovernanceError(
            "TTL_EXCEEDS_120S",
            f"A signed proof lives in (0, {MAX_IRREVERSIBLE_TTL_SECONDS:.0f}] seconds, got {ttl_seconds}.",
        )
    issued = ensure_utc(issued_at_utc)
    return issued, issued + timedelta(seconds=ttl_seconds)


def sign_human_approval(
    *,
    approver_keypair: KeyPair,
    staged: StagedOperationProposal,
    charter_hash_sha256: str,
    reason_code: str,
    issued_at_utc: datetime,
    ttl_seconds: float = MAX_IRREVERSIBLE_TTL_SECONDS,
    nonce: str | None = None,
    sod_override_reason: str | None = None,
) -> AuthorizationProof:
    """Approver-side helper: sign one staged operation under the Charter the approver is looking at."""
    issued, expires = _window(issued_at_utc, ttl_seconds)
    token = nonce or f"n-{uuid.uuid4().hex}"
    body = build_approval_signing_payload(
        idempotency_key=staged.idempotency_key,
        erp_external_ref=staged.erp_external_ref,
        content_hash_sha256=staged.content_hash_sha256,
        charter_hash_sha256=charter_hash_sha256,
        mode="NAMED_SIGNER_ED25519",
        principal_id=approver_keypair.principal_id,
        nonce=token,
        issued_at_utc=issued,
        expires_at_utc=expires,
        reason_code=reason_code,
        initiator_id=staged.initiator_id,
        sod_override_reason=sod_override_reason,
    )
    return AuthorizationProof(
        mode="NAMED_SIGNER_ED25519",
        charter_hash_sha256=charter_hash_sha256,
        principal_id=approver_keypair.principal_id,
        nonce=token,
        issued_at_utc=issued,
        expires_at_utc=expires,
        signature_ed25519=approver_keypair.sign(DOMAIN_APPROVAL, body),
        reason_code=reason_code,
        sod_override_reason=sod_override_reason,
    )


def sign_reject(
    *,
    approver_keypair: KeyPair,
    record_id: str,
    idempotency_key: str,
    reason_code: str,
    issued_at_utc: datetime,
    ttl_seconds: float = MAX_IRREVERSIBLE_TTL_SECONDS,
    nonce: str | None = None,
) -> RejectProof:
    """Approver-side helper: sign the veto of one pending item."""
    issued, expires = _window(issued_at_utc, ttl_seconds)
    unsigned = {
        "record_id": record_id,
        "idempotency_key": idempotency_key,
        "principal_id": approver_keypair.principal_id,
        "nonce": nonce or f"r-{uuid.uuid4().hex}",
        "issued_at_utc": issued,
        "expires_at_utc": expires,
        "reason_code": reason_code,
    }
    stub = RejectProof(**unsigned, signature_ed25519="0" * 88)
    return RejectProof(**unsigned, signature_ed25519=approver_keypair.sign(DOMAIN_REJECT, stub.signing_body()))


def sign_unlock(
    *,
    approver_keypair: KeyPair,
    po_number: str,
    reason_code: str,
    issued_at_utc: datetime,
    ttl_seconds: float = MAX_IRREVERSIBLE_TTL_SECONDS,
    nonce: str | None = None,
) -> UnlockProof:
    """Approver-side helper: sign the release of a reconciliation lock on one purchase order."""
    issued, expires = _window(issued_at_utc, ttl_seconds)
    unsigned = {
        "po_number": po_number,
        "principal_id": approver_keypair.principal_id,
        "nonce": nonce or f"u-{uuid.uuid4().hex}",
        "issued_at_utc": issued,
        "expires_at_utc": expires,
        "reason_code": reason_code,
    }
    stub = UnlockProof(**unsigned, signature_ed25519="0" * 88)
    return UnlockProof(**unsigned, signature_ed25519=approver_keypair.sign(DOMAIN_UNLOCK, stub.signing_body()))


def queue_clearance_body(cmd: SignedLedgerCommand) -> dict:
    """Everything the queue vouches for, including the validity window: an unattended clearance carries
    no signature of its own, so the seal is the only thing that keeps its 60 seconds from being rewritten."""
    auth = cmd.authorization
    return {
        "record_id": cmd.queue_record_id,
        "idempotency_key": cmd.idempotency_key,
        "erp_external_ref": cmd.erp_external_ref,
        "content_hash_sha256": cmd.content_hash_sha256,
        "initiator_id": cmd.initiator_id,
        "charter_hash_sha256": auth.charter_hash_sha256,
        "mode": auth.mode,
        "principal_id": auth.principal_id,
        "nonce": auth.nonce,
        "issued_at_utc": auth.issued_at_utc.isoformat(),
        "expires_at_utc": auth.expires_at_utc.isoformat(),
        "reason_code": auth.reason_code,
        "sod_override_reason": auth.sod_override_reason,
        "signature_ed25519": auth.signature_ed25519,
    }


def verify_queue_clearance(clearance_key: bytes, cmd: SignedLedgerCommand) -> bool:
    """True only for a command sealed by a queue holding `clearance_key`."""
    if not cmd.queue_record_id:
        return False
    return verify_domain_hmac(clearance_key, DOMAIN_QUEUE_CLEARANCE, queue_clearance_body(cmd), cmd.queue_clearance_mac)
