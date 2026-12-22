"""Safe-staging writeback control plane (capability M15).

The agent never mutates a client's system of record directly. It:
  1. STAGES a dry-run ``Changeset`` (field-level before/after) without writing;
  2. classifies it by RISK TIER (read / reversible / irreversible);
  3. requires a valid, matching, unexpired ``Approval`` for anything that is not
     auto-applicable under policy;
  4. APPLIES idempotently (the same idempotency_key never lands twice);
  5. records an AUDIT entry so any applied changeset can be ROLLED BACK.

This module is pure and ships an ``InMemoryStore`` reference implementation that
stands in for a real connector (ERP / Excel / DB). Real connectors implement the
same read/applied_keys/claim/release/commit/rollback surface; the safety logic
here is connector-agnostic.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import inspect
import json
import math
import os
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from . import taint
from .approver_keys import APPROVER_KEYS_ENV, configured_approver_keys
from .state_machine import StateMachineSpec, StateSnapshot

# Risk tiers, by reversibility/impact.
TIER_READ = "read"
TIER_REVERSIBLE = "reversible"        # a write that can be cleanly undone (e.g. set a field)
TIER_IRREVERSIBLE = "irreversible"    # a write that cannot be safely undone (e.g. send a PO)

# Canonical writeback lifecycle states and machine-readable refusal codes.
STATE_UNSEEN = "unseen"
STATE_STAGED = "staged"
STATE_APPROVED = "approved"
STATE_CLAIMED = "claimed"
STATE_APPLIED = "applied"
STATE_ROLLED_BACK = "rolled_back"
STATE_EXPIRED = "expired"

REASON_TAINTED_INPUT = "tainted_input_refused"
REASON_SECRET_NOT_CONFIGURED = "secret_not_configured"
REASON_APPROVAL_MISSING = "approval_missing"
REASON_APPROVAL_MISMATCHED = "approval_mismatched"
REASON_APPROVAL_EXPIRED = "approval_expired"
REASON_APPROVAL_TTL_EXCEEDED = "approval_ttl_exceeded"
REASON_NO_AMBIGUOUS_CLAIM = "no_ambiguous_claim"
REASON_MISSING_RECONCILIATION_EVIDENCE = "missing_reconciliation_evidence"
REASON_STALLED_MONITOR_OR_CLOCK_SKEW = "stalled_monitor_or_clock_skew"

VALID_UPSTREAM_STATES = frozenset({"ABSENT_CONFIRMED", "PARTIAL_OR_UNADOPTED", "PRESENT_CONFIRMED"})


@dataclass(frozen=True)
class ReconciliationEvidence:
    """Typed upstream-state probe evidence required before reconciling an ambiguous write."""

    idempotency_key: str
    probe_source: str
    observed_at_epoch: float
    upstream_state: Literal["ABSENT_CONFIRMED", "PARTIAL_OR_UNADOPTED", "PRESENT_CONFIRMED"]
    probe_digest: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.idempotency_key, str) or not self.idempotency_key.strip():
            raise ValueError("idempotency_key must be a non-empty string")
        if not isinstance(self.probe_source, str) or not self.probe_source.strip():
            raise ValueError("probe_source must be a non-empty string")
        if isinstance(self.observed_at_epoch, bool) or not isinstance(self.observed_at_epoch, (int, float)):
            raise TypeError("observed_at_epoch must be finite int or float")
        if not math.isfinite(float(self.observed_at_epoch)) or float(self.observed_at_epoch) < 0.0:
            raise ValueError("observed_at_epoch must be finite and >= 0")
        if self.upstream_state not in VALID_UPSTREAM_STATES:
            raise ValueError(f"Unsupported upstream_state {self.upstream_state!r}")


class MonotonicLeaseWindow:
    """In-memory monotonic lease and monitor-heartbeat guard (never persisted across processes)."""

    def __init__(
        self,
        *,
        lease_ttl_seconds: float,
        eps_sync_seconds: float = 0.0,
        max_observation_stall_seconds: float | None = None,
        started_monotonic_ns: int | None = None,
    ) -> None:
        if (
            isinstance(lease_ttl_seconds, bool)
            or not isinstance(lease_ttl_seconds, (int, float))
            or not math.isfinite(float(lease_ttl_seconds))
            or float(lease_ttl_seconds) <= 0.0
        ):
            raise ValueError("lease_ttl_seconds must be finite and > 0")
        if (
            isinstance(eps_sync_seconds, bool)
            or not isinstance(eps_sync_seconds, (int, float))
            or not math.isfinite(float(eps_sync_seconds))
            or float(eps_sync_seconds) < 0.0
        ):
            raise ValueError("eps_sync_seconds must be finite and >= 0")
        if max_observation_stall_seconds is not None and (
            isinstance(max_observation_stall_seconds, bool)
            or not isinstance(max_observation_stall_seconds, (int, float))
            or not math.isfinite(float(max_observation_stall_seconds))
            or float(max_observation_stall_seconds) <= 0.0
        ):
            raise ValueError("max_observation_stall_seconds must be finite and > 0 when supplied")
        self.lease_ttl_seconds = float(lease_ttl_seconds)
        self.eps_sync_seconds = float(eps_sync_seconds)
        self.max_observation_stall_seconds = (
            None if max_observation_stall_seconds is None else float(max_observation_stall_seconds)
        )
        start_ns = time.monotonic_ns() if started_monotonic_ns is None else started_monotonic_ns
        if isinstance(start_ns, bool) or not isinstance(start_ns, int) or start_ns < 0:
            raise ValueError("started_monotonic_ns must be non-negative int")
        self._started_ns = start_ns
        self._last_heartbeat_ns = start_ns

    def record_observation(self, monotonic_ns: int | None = None) -> None:
        obs_ns = time.monotonic_ns() if monotonic_ns is None else monotonic_ns
        if isinstance(obs_ns, bool) or not isinstance(obs_ns, int) or obs_ns < self._started_ns:
            raise ValueError("monotonic observation timestamp regressed before lease start")
        if obs_ns > self._last_heartbeat_ns:
            self._last_heartbeat_ns = obs_ns

    def check_active(self, *, now_monotonic_ns: int | None = None) -> tuple[bool, str]:
        current_ns = time.monotonic_ns() if now_monotonic_ns is None else now_monotonic_ns
        if isinstance(current_ns, bool) or not isinstance(current_ns, int):
            return False, "invalid_monotonic_clock"
        if current_ns < self._started_ns or current_ns < self._last_heartbeat_ns:
            return False, "clock_regression"
        elapsed_s = (current_ns - self._started_ns) / 1_000_000_000.0
        if elapsed_s + self.eps_sync_seconds > self.lease_ttl_seconds:
            return False, "lease_expired_with_sync_skew"
        if self.max_observation_stall_seconds is not None:
            stall_s = (current_ns - self._last_heartbeat_ns) / 1_000_000_000.0
            if stall_s + self.eps_sync_seconds > self.max_observation_stall_seconds:
                return False, "monitor_observation_stalled"
        return True, "lease_active"

DEFAULT_REVERSIBLE_TTL_SECONDS = 900.0
MAX_REVERSIBLE_TTL_SECONDS = 900.0
DEFAULT_IRREVERSIBLE_TTL_SECONDS = 120.0
MAX_IRREVERSIBLE_TTL_SECONDS = 120.0

IN_MEMORY_CLAIM_STALE_SECONDS = 300.0

WRITEBACK_MACHINE = StateMachineSpec(
    name="writeback_changeset",
    states=(
        STATE_UNSEEN,
        STATE_STAGED,
        STATE_APPROVED,
        STATE_CLAIMED,
        STATE_APPLIED,
        STATE_ROLLED_BACK,
        STATE_EXPIRED,
    ),
    initial=STATE_UNSEEN,
    transitions={
        STATE_UNSEEN: (STATE_STAGED,),
        STATE_STAGED: (STATE_APPROVED, STATE_CLAIMED),
        STATE_APPROVED: (STATE_CLAIMED, STATE_EXPIRED),
        STATE_CLAIMED: (STATE_APPLIED, STATE_STAGED),
        STATE_APPLIED: (STATE_ROLLED_BACK,),
        STATE_ROLLED_BACK: (STATE_CLAIMED,),
        STATE_EXPIRED: (),
    },
    terminal=frozenset({STATE_EXPIRED}),
    actions={
        "stage": ((STATE_UNSEEN,), STATE_STAGED),
        "approve": ((STATE_STAGED,), STATE_APPROVED),
        "claim": ((STATE_STAGED, STATE_APPROVED, STATE_ROLLED_BACK), STATE_CLAIMED),
        "commit": ((STATE_CLAIMED,), STATE_APPLIED),
        "release": ((STATE_CLAIMED,), STATE_STAGED),
        "rollback": ((STATE_APPLIED,), STATE_ROLLED_BACK),
        "expire": ((STATE_APPROVED,), STATE_EXPIRED),
    },
)


class WritebackRefused(Exception):
    """Raised when an apply is blocked by the safety policy (missing/invalid approval)."""

    def __init__(self, message: str, *, reason_code: str = REASON_APPROVAL_MISSING) -> None:
        super().__init__(message)
        self.reason_code = reason_code


class StaleChangeset(WritebackRefused):
    """Raised when the target system-of-record diverged from ``Change.before`` prior to commit."""


class RollbackConflict(WritebackRefused):
    """Raised when ``rollback()`` detects a subsequent write overwrote the value this entry wrote."""


class LeaseRevoked(WritebackRefused):
    """Raised when a worker lost its claim fencing token before recording completion."""


class NonceReplayDetected(WritebackRefused):
    """Raised when a single-use approval nonce is replayed after already being consumed."""


class AmbiguousCommitError(RuntimeError):
    """Raised when a remote write may have executed and its outcome is unknown.

    Callers MUST NOT release the claim/fencing token on this exception; leaving the claim
    held prevents an automatic duplicate retry until an operator reconciles the remote state.
    """


class ApprovalSecretNotConfigured(WritebackRefused):
    """``apply()`` refused an approval-gated change because ``LINCHPIN_APPROVAL_SECRET``
    is unset. Without it an approval minted by ``approve()`` and one signed by hand
    carry the same signature, so neither can be trusted and neither is applied.

    A deployment's configuration problem rather than a problem with any one approval,
    which is why a caller (an HTTP route) may report it apart from a missing,
    mismatched or expired approval. Still a ``WritebackRefused``, so every existing
    ``except WritebackRefused`` keeps catching it.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message, reason_code=REASON_SECRET_NOT_CONFIGURED)


class ApprovalSchemeNotConfigured(ApprovalSecretNotConfigured):
    """``apply()`` refused an approval-gated change because the deployment named an
    approval scheme it cannot honor: ``LINCHPIN_APPROVAL_SCHEME`` is not a known scheme,
    or the scheme is Ed25519 and the approver key registry (``LINCHPIN_APPROVER_KEYS``)
    is missing, unreadable, or the ``cryptography`` package is not installed.
    """


class ApproverKeyNotRegistered(WritebackRefused):
    """Under the Ed25519 scheme, the approval names an approver with no public key in the
    registry. Fail closed until their key is registered."""


def requires_approval(tier: str, *, auto_apply_reversible: bool = False) -> bool:
    """Whether a tier needs explicit human approval before it can be applied."""
    if tier == TIER_READ:
        return False
    if tier == TIER_REVERSIBLE:
        return not auto_apply_reversible
    return True  # irreversible always needs a human in the loop


@dataclass(frozen=True)
class TTLPolicy:
    """Risk-tier-aware approval TTL policy shared across writeback & autonomy."""

    reversible_default_seconds: float = DEFAULT_REVERSIBLE_TTL_SECONDS
    reversible_max_seconds: float = MAX_REVERSIBLE_TTL_SECONDS
    irreversible_default_seconds: float = DEFAULT_IRREVERSIBLE_TTL_SECONDS
    irreversible_max_seconds: float = MAX_IRREVERSIBLE_TTL_SECONDS
    enforce_max: bool = True

    def default_for(self, risk_tier: str) -> float:
        """Default approval TTL (seconds) for ``risk_tier``."""
        if risk_tier == TIER_IRREVERSIBLE:
            return float(self.irreversible_default_seconds)
        return float(self.reversible_default_seconds)

    def max_for(self, risk_tier: str) -> float:
        """Maximum permitted approval TTL (seconds) for ``risk_tier``."""
        if risk_tier == TIER_IRREVERSIBLE:
            return float(self.irreversible_max_seconds)
        return float(self.reversible_max_seconds)

    def validate(self, risk_tier: str, ttl_seconds: float) -> float:
        """Validate ``ttl_seconds`` against ``risk_tier`` bounds; raise ``WritebackRefused`` on breach."""
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)):
            raise WritebackRefused(
                f"invalid approval ttl_seconds={ttl_seconds!r} for tier '{risk_tier}'",
                reason_code=REASON_APPROVAL_TTL_EXCEEDED,
            )
        ttl = float(ttl_seconds)
        if not math.isfinite(ttl) or ttl <= 0.0:
            raise WritebackRefused(
                f"approval ttl_seconds must be positive and finite for tier '{risk_tier}', got {ttl_seconds!r}",
                reason_code=REASON_APPROVAL_TTL_EXCEEDED,
            )
        max_ttl = self.max_for(risk_tier)
        if self.enforce_max and ttl > max_ttl:
            raise WritebackRefused(
                f"approval ttl_seconds ({ttl:g}s) exceeds maximum ({max_ttl:g}s) for tier '{risk_tier}'",
                reason_code=REASON_APPROVAL_TTL_EXCEEDED,
            )
        return ttl


RISK_TIER_TTL_POLICY = TTLPolicy(
    reversible_default_seconds=DEFAULT_REVERSIBLE_TTL_SECONDS,
    reversible_max_seconds=MAX_REVERSIBLE_TTL_SECONDS,
    irreversible_default_seconds=DEFAULT_IRREVERSIBLE_TTL_SECONDS,
    irreversible_max_seconds=MAX_IRREVERSIBLE_TTL_SECONDS,
    enforce_max=True,
)

COMPAT_TTL_POLICY = TTLPolicy(
    reversible_default_seconds=DEFAULT_REVERSIBLE_TTL_SECONDS,
    reversible_max_seconds=MAX_REVERSIBLE_TTL_SECONDS,
    irreversible_default_seconds=DEFAULT_IRREVERSIBLE_TTL_SECONDS,
    irreversible_max_seconds=DEFAULT_REVERSIBLE_TTL_SECONDS,
    enforce_max=True,
)


@dataclass(frozen=True)
class Change:
    """A single field-level edit, as a dry-run before/after pair."""

    entity_id: str
    field: str
    before: object
    after: object

    @property
    def is_noop(self) -> bool:
        if isinstance(self.before, bool) != isinstance(self.after, bool):
            return False
        if isinstance(self.before, (int, float)) and isinstance(self.after, (int, float)):
            return self.before == self.after
        return type(self.before) is type(self.after) and self.before == self.after


def _content_hash(target: str, risk_tier: str, changes: tuple[Change, ...]) -> str:
    """Stable hash of what a changeset actually does (not its idempotency_key).

    Binding an ``Approval`` to this - not just to ``idempotency_key`` - closes the
    "approve X, apply Y" gap: a caller can no longer approve one set of edits and
    then apply a different changeset that happens to reuse the same key.
    """
    payload = repr((target, risk_tier, tuple((c.entity_id, c.field, c.before, c.after) for c in changes)))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def derive_idempotency_key(prefix: str, edits: Mapping[str, Mapping[str, Any]]) -> str:
    """Una clave de idempotencia derivada de lo que el cambio HACE.

    La regla que hace util a una clave son dos cosas a la vez, y una constante rompe
    la segunda: tiene que ser **estable** para un reintento de la MISMA operacion
    logica -- ese es el sentido de la idempotencia, un timeout seguido de un retry no
    puede aplicar dos veces -- y **distinta** para una operacion distinta.

    Medido antes de que existiera esta funcion: con la constante que traia
    ``channel_replenishment_job``, dos reposiciones genuinamente distintas del mismo
    cliente (+50 de un SKU, y despues +999 de otro) compartian clave, y la segunda
    salia ``applied=False, idempotent_skip=True`` -- o sea descartada **en silencio**,
    y con la senal que significa "esto era un reintento, todo bien". El punto de
    reorden nunca aterrizaba.

    El material del hash son los ``edits`` completos: que entidad, que campo y a que
    valor. No incluye el estado actual porque ``stage`` todavia no lo leyo; lo que el
    ``content_hash`` del ``Changeset`` SI incluye (via ``Change.before``) es esa otra
    mitad, y por eso los dos conviven: esta clave separa operaciones, y el
    ``content_hash`` ata la aprobacion al contenido exacto.

    ``prefix`` nombra al emisor para que un audit log se pueda leer, y porque dos
    emisores distintos con el mismo conjunto de ediciones siguen siendo dos
    operaciones.
    """
    canonical = repr((prefix, sorted(
        (str(entidad), sorted((str(k), campos[k]) for k in campos))
        for entidad, campos in edits.items()
    )))
    return f"{prefix}-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class Changeset:
    """A staged, not-yet-applied set of changes against one target system."""

    target: str
    changes: tuple[Change, ...]
    risk_tier: str
    idempotency_key: str
    reason: str = ""

    @property
    def is_noop(self) -> bool:
        return all(c.is_noop for c in self.changes)

    @property
    def content_hash(self) -> str:
        return _content_hash(self.target, self.risk_tier, self.changes)

    def summary(self) -> str:
        n = sum(1 for c in self.changes if not c.is_noop)
        return f"{n} change(s) to {self.target} [{self.risk_tier}] key={self.idempotency_key}"


#: Explicit opt-in to apply approvals while no ``LINCHPIN_APPROVAL_SECRET`` is set.
#: Local development and tests only; it never weakens a configured secret.
UNSIGNED_APPROVALS_ENV = "LINCHPIN_ALLOW_UNSIGNED_APPROVALS"


def _approval_secret() -> str:
    """Server-side secret used to sign approvals.

    Unset or blank does NOT disable this gate. ``LINCHPIN_API_KEY`` and
    ``LINCHPIN_RATE_LIMIT`` in ``webapp/security.py`` read empty as "no gate"; here
    empty means "no write". An approval signed with an empty key is one anybody can
    reproduce, so ``apply()`` refuses every approval-gated change until this is set,
    unless ``unsigned_approvals_allowed()``.
    """
    return os.environ.get("LINCHPIN_APPROVAL_SECRET", "").strip()


def unsigned_approvals_allowed() -> bool:
    """Whether ``LINCHPIN_ALLOW_UNSIGNED_APPROVALS`` explicitly opts into applying
    approvals while no secret is configured (local development, tests).

    Same truthy spelling as ``LINCHPIN_REQUIRE_SECURE`` (``1``/``true``/``yes``);
    anything else, ``0`` and ``false`` included, keeps writes closed. Read at call
    time, like the secret.
    """
    return os.environ.get(UNSIGNED_APPROVALS_ENV, "").strip().lower() in ("1", "true", "yes")


#: Signed with the server's shared secret (``approve()``).
SCHEME_HMAC = "hmac"
#: Signed by each approver with their own Ed25519 private key (``sign_approval()``).
SCHEME_ED25519 = "ed25519"
APPROVAL_SCHEME_ENV = "LINCHPIN_APPROVAL_SCHEME"
#: Default signature lifetime once the human has inspected and signed a staged change.
APPROVAL_TTL_SECONDS = 120.0


def approval_scheme() -> str:
    """The approval scheme this deployment verifies under, read at call time."""
    named = os.environ.get(APPROVAL_SCHEME_ENV, "").strip().lower()
    if named:
        return named
    return SCHEME_ED25519 if os.environ.get(APPROVER_KEYS_ENV, "").strip() else SCHEME_HMAC


def _sign_approval(
    changeset_key: str,
    content_hash: str,
    approved_by: str,
    expires_at: float,
    *,
    issued_at: float | None = None,
    nonce: str = "",
) -> str:
    """HMAC-SHA256 over the approval's bound fields, ``issued_at``, ``expires_at``, and ``nonce``."""
    secret = _approval_secret()
    payload = json.dumps(
        [
            "nosilo-core/approval-hmac",
            2,
            changeset_key,
            content_hash,
            approved_by,
            repr(float(issued_at)) if issued_at is not None else "",
            repr(float(expires_at)),
            nonce,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


def approval_payload(
    changeset_key: str,
    content_hash: str,
    approved_by: str,
    expires_at: float,
    *,
    issued_at: float | None = None,
    nonce: str = "",
) -> bytes:
    """Canonical JSON bytes an approver signs under the Ed25519 scheme."""
    return json.dumps(
        [
            "nosilo-core/approval",
            2,
            changeset_key,
            content_hash,
            approved_by,
            repr(float(issued_at)) if issued_at is not None else "",
            repr(float(expires_at)),
            nonce,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _ed25519_signature_ok(approval: Approval, keys: dict[str, Any]) -> bool:
    """Verify Ed25519 signature, registered key, issued_at/nonce binding, and <=120s TTL."""
    if approval.scheme != SCHEME_ED25519 or not isinstance(approval.approved_by, str):
        return False
    if approval.issued_at is None or not approval.nonce:
        return False
    ttl = approval.expires_at - approval.issued_at
    if ttl <= 0 or ttl > APPROVAL_TTL_SECONDS:
        return False
    public_key = keys.get(approval.approved_by)
    if public_key is None:
        return False
    from cryptography.exceptions import InvalidSignature

    try:
        signature = base64.b64decode(approval.signature, validate=True)
        payload = approval_payload(
            approval.changeset_key,
            approval.content_hash,
            approval.approved_by,
            approval.expires_at,
            issued_at=approval.issued_at,
            nonce=approval.nonce,
        )
        public_key.verify(signature, payload)
    except (InvalidSignature, TypeError, ValueError, OverflowError):
        return False
    return True


@dataclass(frozen=True)
class Approval:
    """A time-boxed, single-use signed authorization bound to one changeset's key AND content."""

    changeset_key: str
    content_hash: str
    approved_by: str
    expires_at: float
    signature: str
    scheme: str = SCHEME_HMAC
    issued_at: float | None = None
    nonce: str = ""

    def is_valid_at(self, now: float) -> bool:
        if self.issued_at is not None and now < self.issued_at:
            return False
        return now < self.expires_at

    def matches(self, changeset: Changeset) -> bool:
        """Whether this approval was genuinely signed under the active scheme for this changeset."""
        scheme = approval_scheme()
        keys: dict[str, Any] | None = None
        if scheme == SCHEME_ED25519:
            try:
                keys = configured_approver_keys()
            except (ImportError, ValueError):
                return False
        return self._signed_for(changeset, scheme, keys)

    def _signed_for(self, changeset: Changeset, scheme: str, keys: dict[str, Any] | None) -> bool:
        if self.changeset_key != changeset.idempotency_key or self.content_hash != changeset.content_hash:
            return False
        if scheme == SCHEME_ED25519:
            return _ed25519_signature_ok(self, keys or {})
        if scheme != SCHEME_HMAC or self.scheme != SCHEME_HMAC:
            return False
        if self.issued_at is None or not self.nonce:
            return False
        expected = _sign_approval(
            self.changeset_key,
            self.content_hash,
            self.approved_by,
            self.expires_at,
            issued_at=self.issued_at,
            nonce=self.nonce,
        )
        return hmac.compare_digest(self.signature, expected)


@dataclass(frozen=True)
class AuditEntry:
    """What was applied, by whom, how to undo it, and what values it wrote (for conditional rollback)."""

    idempotency_key: str
    target: str
    approved_by: str
    restore: tuple[tuple[str, str, object], ...]  # (entity_id, field, original_value)
    applied: tuple[tuple[str, str, object], ...] = ()  # (entity_id, field, written_value)


@dataclass(frozen=True)
class ApplyResult:
    applied: bool
    idempotent_skip: bool = False
    audit_id: str | None = None


def approve(
    changeset: Changeset,
    approved_by: str,
    *,
    now: float | None = None,
    ttl_seconds: float | None = None,
    ttl_policy: TTLPolicy | None = None,
    nonce: str | None = None,
) -> Approval:
    """Mint an HMAC-signed approval bound to ``changeset`` and ``nonce``.

    When ``ttl_seconds`` is omitted, defaults from ``ttl_policy or RISK_TIER_TTL_POLICY``
    (``120.0s`` for ``TIER_IRREVERSIBLE``, ``900.0s`` for ``TIER_REVERSIBLE``). When an
    explicit ``ttl_seconds`` is supplied with a ``ttl_policy``, it is validated against
    ``ttl_policy``; when ``ttl_policy`` is ``None``, ``float(ttl_seconds)`` is used
    directly to preserve legacy signature compatibility (enforcement happens when
    ``ttl_policy`` is supplied here, in ``apply()``, or in downstream gates).
    """
    if now is None:
        now = time.time()
    issued_at = float(now)
    if ttl_seconds is None:
        policy = ttl_policy or RISK_TIER_TTL_POLICY
        ttl = policy.validate(changeset.risk_tier, policy.default_for(changeset.risk_tier))
    elif ttl_policy is not None:
        ttl = ttl_policy.validate(changeset.risk_tier, ttl_seconds)
    else:
        ttl = float(ttl_seconds)
    expires_at = issued_at + ttl
    nonce_val = secrets.token_hex(16) if nonce is None else nonce
    signature = _sign_approval(
        changeset.idempotency_key,
        changeset.content_hash,
        approved_by,
        expires_at,
        issued_at=issued_at,
        nonce=nonce_val,
    )
    return Approval(
        changeset.idempotency_key,
        changeset.content_hash,
        approved_by,
        expires_at,
        signature,
        scheme=SCHEME_HMAC,
        issued_at=issued_at,
        nonce=nonce_val,
    )


def sign_approval(
    changeset: Changeset,
    approved_by: str,
    private_key: Any,
    *,
    now: float | None = None,
    ttl_seconds: float = APPROVAL_TTL_SECONDS,
    nonce: str | None = None,
) -> Approval:
    """Sign an approval using ``approved_by``'s own Ed25519 private key (max TTL 120s)."""
    if ttl_seconds <= 0 or ttl_seconds > APPROVAL_TTL_SECONDS:
        raise ValueError(f"Ed25519 approval ttl_seconds must be in (0, {APPROVAL_TTL_SECONDS}], got {ttl_seconds}")
    if now is None:
        now = time.time()
    issued_at = float(now)
    expires_at = issued_at + float(ttl_seconds)
    nonce_val = secrets.token_hex(16) if nonce is None else nonce
    payload = approval_payload(
        changeset.idempotency_key,
        changeset.content_hash,
        approved_by,
        expires_at,
        issued_at=issued_at,
        nonce=nonce_val,
    )
    signature = base64.b64encode(private_key.sign(payload)).decode("ascii")
    return Approval(
        changeset.idempotency_key,
        changeset.content_hash,
        approved_by,
        expires_at,
        signature,
        scheme=SCHEME_ED25519,
        issued_at=issued_at,
        nonce=nonce_val,
    )


def values_match(a: object, b: object, *, none_is_absent: bool = False) -> bool:
    """Compare two stored/staged field values strictly (distinguishing ``bool`` vs ``int`` and ``ABSENT``)."""
    left = ABSENT if (none_is_absent and a is None) else a
    right = ABSENT if (none_is_absent and b is None) else b
    if left is ABSENT or right is ABSENT:
        return left is right
    if (type(left) is bool) != (type(right) is bool):
        return False
    return bool(left == right)


def assert_cas_before(
    changeset: Changeset,
    read_fn: Callable[[str], dict[str, Any]],
    *,
    none_is_absent: bool = False,
    partial_overrides: dict[tuple[str, str], object] | None = None,
) -> tuple[tuple[str, str, object], ...]:
    """Verify current store state still equals ``Change.before`` for every change in ``changeset``."""
    cache: dict[str, dict[str, Any]] = {}
    restore: list[tuple[str, str, object]] = []
    for c in changeset.changes:
        if c.entity_id not in cache:
            cache[c.entity_id] = dict(read_fn(c.entity_id))
        current = cache[c.entity_id]
        actual = current.get(c.field, ABSENT)
        if not values_match(actual, c.before, none_is_absent=none_is_absent):
            key = (c.entity_id, c.field)
            if partial_overrides is not None and key in partial_overrides:
                if values_match(actual, partial_overrides[key], none_is_absent=none_is_absent):
                    restore.append((c.entity_id, c.field, c.before))
                    continue
            raise StaleChangeset(
                f"CAS mismatch for {c.entity_id}.{c.field}: expected before={c.before!r}, found actual={actual!r}"
            )
        restore.append((c.entity_id, c.field, actual))
    return tuple(restore)


def assert_cas_rollback(
    entry: AuditEntry,
    read_fn: Callable[[str], dict[str, Any]],
    *,
    force: bool = False,
    none_is_absent: bool = False,
) -> None:
    """Verify current store values still match what ``entry`` wrote unless ``force=True``."""
    if force or not entry.applied:
        return
    cache: dict[str, dict[str, Any]] = {}
    for entity_id, fld, written in entry.applied:
        if entity_id not in cache:
            cache[entity_id] = dict(read_fn(entity_id))
        actual = cache[entity_id].get(fld, ABSENT)
        if not values_match(actual, written, none_is_absent=none_is_absent):
            raise RollbackConflict(
                f"cannot rollback {entry.idempotency_key}: {entity_id}.{fld} is now {actual!r}, expected {written!r}"
            )


class AuditBookkeeping:
    """Shared applied/audit bookkeeping for a writeback store."""

    def __init__(self, ledger: Any | None = None) -> None:
        self._ledger = ledger
        self._applied: dict[str, AuditEntry] = {}
        self._claims: dict[str, int] = {}
        self._claim_times: dict[str, float] = {}
        self._next_token: int = 0
        self._used_nonces: set[str] = set()
        self._rolled_back: set[str] = set()
        self._claims_lock = threading.RLock()

    def applied_keys(self) -> set[str]:
        return set(self._ledger.applied_keys()) if self._ledger is not None else set(self._applied)

    def claim_fenced(self, idempotency_key: str, *, now: float | None = None) -> int | None:
        if self._ledger is not None:
            token: int | None = self._ledger.claim_fenced(idempotency_key, now=now)
            return token
        moment = time.time() if now is None else float(now)
        with self._claims_lock:
            if idempotency_key in self._applied:
                return None
            claimed_at = self._claim_times.get(idempotency_key)
            if (
                idempotency_key in self._claims
                and claimed_at is not None
                and (moment - claimed_at) < IN_MEMORY_CLAIM_STALE_SECONDS
            ):
                return None
            self._next_token += 1
            self._claims[idempotency_key] = self._next_token
            self._claim_times[idempotency_key] = moment
            return self._next_token

    def claim(self, idempotency_key: str, *, now: float | None = None) -> bool:
        """Atomically reserve ``idempotency_key`` BEFORE any side-effecting write."""
        if self._ledger is not None:
            return bool(self._ledger.claim(idempotency_key, now=now))
        return self.claim_fenced(idempotency_key, now=now) is not None

    def claim_token(self, idempotency_key: str) -> int | None:
        if self._ledger is not None:
            tok: int | None = self._ledger.claim_token(idempotency_key)
            return tok
        with self._claims_lock:
            return self._claims.get(idempotency_key)

    def release_fenced(self, idempotency_key: str, fencing_token: int) -> bool:
        if self._ledger is not None:
            return bool(self._ledger.release_fenced(idempotency_key, fencing_token))
        with self._claims_lock:
            if self._claims.get(idempotency_key) != fencing_token:
                return False
            del self._claims[idempotency_key]
            self._claim_times.pop(idempotency_key, None)
            return True

    def release(self, idempotency_key: str) -> None:
        """Release a claim that will NOT be followed by ``record()``."""
        if self._ledger is not None:
            self._ledger.release(idempotency_key)
        else:
            with self._claims_lock:
                self._claims.pop(idempotency_key, None)
                self._claim_times.pop(idempotency_key, None)

    def nonce_used(self, nonce: str) -> bool:
        if self._ledger is not None:
            return bool(self._ledger.nonce_used(nonce))
        with self._claims_lock:
            return nonce in self._used_nonces

    def record_fenced(
        self,
        entry: AuditEntry,
        fencing_token: int,
        *,
        nonce: str | None = None,
        nonce_expires_at: float | None = None,
    ) -> None:
        if self._ledger is not None:
            self._ledger.record_fenced(entry, fencing_token, nonce=nonce, nonce_expires_at=nonce_expires_at)
            return
        with self._claims_lock:
            if self._claims.get(entry.idempotency_key) != fencing_token:
                raise LeaseRevoked(f"lease lost for {entry.idempotency_key!r} (held token {fencing_token})")
            if nonce:
                if nonce in self._used_nonces:
                    raise NonceReplayDetected(f"approval nonce {nonce!r} was already consumed")
                self._used_nonces.add(nonce)
            self.record(entry)

    def record(self, entry: AuditEntry) -> None:
        if self._ledger is not None:
            self._ledger.record(entry)
        else:
            with self._claims_lock:
                self._applied[entry.idempotency_key] = entry
                self._claims.pop(entry.idempotency_key, None)
                self._claim_times.pop(entry.idempotency_key, None)
                self._rolled_back.discard(entry.idempotency_key)

    def get(self, idempotency_key: str) -> AuditEntry | None:
        if self._ledger is not None:
            entry: AuditEntry | None = self._ledger.get(idempotency_key)
            return entry
        return self._applied.get(idempotency_key)

    def forget(self, idempotency_key: str) -> None:
        if self._ledger is not None:
            self._ledger.forget(idempotency_key)
        else:
            with self._claims_lock:
                del self._applied[idempotency_key]
                self._rolled_back.add(idempotency_key)

    def status_snapshot(self, idempotency_key: str, *, now: float | None = None) -> StateSnapshot:
        """Inspect the canonical writeback lifecycle state for ``idempotency_key``."""
        if self._ledger is not None and hasattr(self._ledger, "status_snapshot"):
            return self._ledger.status_snapshot(idempotency_key, now=now)
        moment = time.time() if now is None else now
        with self._claims_lock:
            if idempotency_key in self._applied:
                return WRITEBACK_MACHINE.snapshot(STATE_APPLIED)
            claimed_at = self._claim_times.get(idempotency_key)
            if claimed_at is not None and (moment - claimed_at) < IN_MEMORY_CLAIM_STALE_SECONDS:
                return WRITEBACK_MACHINE.snapshot(STATE_CLAIMED)
            if idempotency_key in self._rolled_back:
                return WRITEBACK_MACHINE.snapshot(STATE_ROLLED_BACK)
            return WRITEBACK_MACHINE.snapshot(STATE_UNSEEN)

    def preflight_commit(
        self,
        idempotency_key: str,
        *,
        fencing_token: int | None = None,
        consume_nonce: tuple[str, float] | None = None,
    ) -> None:
        """Verify claim lease ownership and unused single-use nonce before remote side effects."""
        if fencing_token is not None and self.claim_token(idempotency_key) != fencing_token:
            raise LeaseRevoked(f"lease lost before commit for {idempotency_key!r}")
        if consume_nonce is not None and consume_nonce[0] and self.nonce_used(consume_nonce[0]):
            raise NonceReplayDetected(f"approval nonce {consume_nonce[0]!r} was already consumed")

    def finalize_commit(
        self,
        entry: AuditEntry,
        *,
        fencing_token: int | None = None,
        consume_nonce: tuple[str, float] | None = None,
    ) -> None:
        """Persist ``entry`` using fenced lease check and single-use nonce consumption when fenced."""
        if fencing_token is not None:
            nonce_str = consume_nonce[0] if consume_nonce else None
            nonce_exp = consume_nonce[1] if consume_nonce else None
            self.record_fenced(entry, fencing_token, nonce=nonce_str, nonce_expires_at=nonce_exp)
        else:
            self.record(entry)


class InMemoryStore:
    """Reference system-of-record. Real connectors mirror read/claim/release/_commit/rollback."""

    def __init__(self, records: dict[str, dict[str, Any]] | None = None, *, ledger: Any | None = None) -> None:
        self._records: dict[str, dict[str, Any]] = {k: dict(v) for k, v in (records or {}).items()}
        self._audit = AuditBookkeeping(ledger)
        self._lock = threading.RLock()

    def read(self, entity_id: str) -> dict[str, Any]:
        with self._lock:
            return dict(self._records.get(entity_id, {}))

    def applied_keys(self) -> set[str]:
        return self._audit.applied_keys()

    def claim_fenced(self, idempotency_key: str, *, now: float | None = None) -> int | None:
        return self._audit.claim_fenced(idempotency_key, now=now)

    def claim(self, idempotency_key: str, *, now: float | None = None) -> bool:
        return self._audit.claim(idempotency_key, now=now)

    def claim_token(self, idempotency_key: str) -> int | None:
        return self._audit.claim_token(idempotency_key)

    def release_fenced(self, idempotency_key: str, fencing_token: int) -> bool:
        return self._audit.release_fenced(idempotency_key, fencing_token)

    def release(self, idempotency_key: str) -> None:
        self._audit.release(idempotency_key)

    def nonce_used(self, nonce: str) -> bool:
        return self._audit.nonce_used(nonce)

    def commit(
        self,
        changeset: Changeset,
        approved_by: str,
        *,
        fencing_token: int | None = None,
        consume_nonce: tuple[str, float] | None = None,
    ) -> AuditEntry:
        with self._lock:
            if fencing_token is not None and self._audit.claim_token(changeset.idempotency_key) != fencing_token:
                raise LeaseRevoked(f"lease lost before commit for {changeset.idempotency_key!r}")
            if consume_nonce is not None and consume_nonce[0] and self._audit.nonce_used(consume_nonce[0]):
                raise NonceReplayDetected(f"approval nonce {consume_nonce[0]!r} was already consumed")
            restore = assert_cas_before(changeset, self.read, none_is_absent=True)
            applied_vals = tuple((c.entity_id, c.field, c.after) for c in changeset.changes)
            for c in changeset.changes:
                self._records.setdefault(c.entity_id, {})[c.field] = c.after
            entry = AuditEntry(
                changeset.idempotency_key,
                changeset.target,
                approved_by,
                restore,
                applied=applied_vals,
            )
            if fencing_token is not None:
                nonce_str = consume_nonce[0] if consume_nonce else None
                nonce_exp = consume_nonce[1] if consume_nonce else None
                self._audit.record_fenced(entry, fencing_token, nonce=nonce_str, nonce_expires_at=nonce_exp)
            else:
                self._audit.record(entry)
            return entry

    def rollback(self, idempotency_key: str, *, force: bool = False) -> None:
        with self._lock:
            entry = self._audit.get(idempotency_key)
            if entry is None:
                raise KeyError(idempotency_key)
            assert_cas_rollback(entry, self.read, force=force, none_is_absent=True)
            for entity_id, fld, original in entry.restore:
                if original is ABSENT:
                    self._records.get(entity_id, {}).pop(fld, None)
                else:
                    self._records.setdefault(entity_id, {})[fld] = original
            self._audit.forget(idempotency_key)

    def status_snapshot(self, idempotency_key: str, *, now: float | None = None) -> StateSnapshot:
        """Inspect the canonical writeback lifecycle state for ``idempotency_key``."""
        return self._audit.status_snapshot(idempotency_key, now=now)


# Shared "this field did not exist before the change" sentinel. Public (not
# module-private) so any real connector's system-of-record wrapper - and any
# persistent ledger serializing a `restore` tuple - can recognize it by
# identity instead of every store inventing its own equivalent sentinel.
ABSENT = object()


_ABSENT_MARKER_KEY = "__writeback_absent__"


def _json_scalar(value: object, where: str) -> object:
    """``value`` tal como se guarda en JSON, o ``ValueError`` si JSON no lo devuelve igual.

    El ``content_hash`` de un changeset sale de ``repr`` de sus valores: un ``Decimal`` que vuelve como
    ``float``, una fecha que vuelve como texto o un ``NaN`` que vuelve como otra cosa cambian el hash, y
    la aprobacion firmada sobre lo que el humano vio ya no calza con lo que se aplicaria. Mejor
    rechazarlo al guardar que descubrirlo al aprobar.
    """
    if value is ABSENT:
        return {_ABSENT_MARKER_KEY: True}
    # Tipos exactos, no isinstance: np.float64 o un IntEnum pasan isinstance pero su
    # repr no sobrevive la ida y vuelta, y el content_hash cambia.
    if value is None or type(value) in (bool, str, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    raise ValueError(f"{where}: el valor {value!r} ({type(value).__name__}) no se puede guardar sin cambiarlo")


def _from_json_scalar(value: object) -> object:
    if isinstance(value, dict) and value.get(_ABSENT_MARKER_KEY) is True:
        return ABSENT
    return value


def changeset_to_dict(changeset: Changeset) -> dict[str, Any]:
    """Un changeset como dict apto para JSON, para que pueda esperar en una cola (ver
    ``scm_agent.autonomy``) y volver identico: ``changeset_from_dict(changeset_to_dict(cs)) == cs``."""
    return {
        "target": _json_scalar(changeset.target, "target"),
        "risk_tier": _json_scalar(changeset.risk_tier, "risk_tier"),
        "idempotency_key": _json_scalar(changeset.idempotency_key, "idempotency_key"),
        "reason": _json_scalar(changeset.reason, "reason"),
        "changes": [
            {
                "entity_id": _json_scalar(c.entity_id, "entity_id"),
                "field": _json_scalar(c.field, "field"),
                "before": _json_scalar(c.before, f"{c.entity_id}.{c.field} (antes)"),
                "after": _json_scalar(c.after, f"{c.entity_id}.{c.field} (despues)"),
            }
            for c in changeset.changes
        ],
    }


def changeset_from_dict(data: dict[str, Any]) -> Changeset:
    """La vuelta de ``changeset_to_dict``. Una forma que no reconoce es ``ValueError``, nunca un
    changeset a medias."""
    try:
        changes = tuple(
            Change(c["entity_id"], c["field"], _from_json_scalar(c["before"]), _from_json_scalar(c["after"]))
            for c in data["changes"]
        )
        return Changeset(data["target"], changes, data["risk_tier"], data["idempotency_key"], data.get("reason", ""))
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"changeset guardado invalido: {exc!r}") from exc


def stage(
    store: Any,
    target: str,
    edits: Mapping[str, Mapping[str, Any]],
    *,
    risk_tier: str,
    idempotency_key: str,
    reason: str = "",
) -> Changeset:
    """Compute a dry-run Changeset from current store values. Does NOT write."""
    try:
        taint.assert_no_unpromoted_taint(
            {"target": target, "edits": edits},
            context="writeback.stage",
        )
    except taint.TaintViolationError as exc:
        raise WritebackRefused(str(exc), reason_code=REASON_TAINTED_INPUT) from exc
    clean_target = taint.unwrap_verified_tree(target)
    clean_edits = taint.unwrap_verified_tree(edits)
    changes: list[Change] = []
    for entity_id, fields in clean_edits.items():
        current = store.read(entity_id)
        for fld, after in fields.items():
            changes.append(Change(entity_id, fld, current.get(fld), after))
    return Changeset(clean_target, tuple(changes), risk_tier, idempotency_key, reason)


def _classify_approval_refusal(
    changeset: Changeset,
    approval: Approval | None,
    now: float,
    *,
    scheme: str | None = None,
    keys: dict[str, Any] | None = None,
) -> str | None:
    if approval is None:
        return REASON_APPROVAL_MISSING
    matched = approval._signed_for(changeset, scheme, keys) if scheme is not None else approval.matches(changeset)
    if not matched:
        return REASON_APPROVAL_MISMATCHED
    if not approval.is_valid_at(now):
        return REASON_APPROVAL_EXPIRED
    return None


def _enforce_ttl_policy(
    changeset: Changeset,
    approval: Approval | None,
    now: float,
    ttl_policy: TTLPolicy | None,
) -> None:
    if ttl_policy is None or not ttl_policy.enforce_max or approval is None:
        return
    remaining_ttl = approval.expires_at - now
    max_ttl = ttl_policy.max_for(changeset.risk_tier)
    if not math.isfinite(remaining_ttl) or remaining_ttl > max_ttl:
        raise WritebackRefused(
            f"approval TTL ({remaining_ttl:g}s remaining) exceeds policy maximum "
            f"({max_ttl:g}s) for tier '{changeset.risk_tier}'",
            reason_code=REASON_APPROVAL_TTL_EXCEEDED,
        )


def _approval_gate(changeset: Changeset, approval: Approval | None) -> tuple[str, dict[str, Any] | None]:
    """The active verification scheme and, for Ed25519, the registered approver public keys."""
    scheme = approval_scheme()
    if scheme == SCHEME_ED25519:
        try:
            keys = configured_approver_keys()
        except ImportError as exc:
            raise ApprovalSchemeNotConfigured(
                f"approval required for tier '{changeset.risk_tier}' under the {SCHEME_ED25519} scheme, "
                "but the cryptography package is not installed"
            ) from exc
        except ValueError as exc:
            raise ApprovalSchemeNotConfigured(
                f"approval required for tier '{changeset.risk_tier}' under the {SCHEME_ED25519} scheme, "
                f"but {APPROVER_KEYS_ENV} cannot be used: {exc}"
            ) from exc
        if approval is not None and (not isinstance(approval.approved_by, str) or approval.approved_by not in keys):
            raise ApproverKeyNotRegistered(
                f"{approval.approved_by!r} has no public key in {APPROVER_KEYS_ENV}"
            )
        return scheme, keys
    if scheme != SCHEME_HMAC:
        raise ApprovalSchemeNotConfigured(
            f"{APPROVAL_SCHEME_ENV}={scheme!r} is not one of {SCHEME_HMAC!r}, {SCHEME_ED25519!r}"
        )
    if not _approval_secret() and not unsigned_approvals_allowed():
        raise ApprovalSecretNotConfigured(
            f"approval required for tier '{changeset.risk_tier}', but LINCHPIN_APPROVAL_SECRET "
            "is not set: an unsigned approval cannot be told apart from a forged one, so "
            "nothing approval-gated is applied. Set LINCHPIN_APPROVAL_SECRET, or "
            f"{UNSIGNED_APPROVALS_ENV}=1 for local development and tests only"
        )
    return scheme, None


def _call_commit(
    store: Any,
    changeset: Changeset,
    approved_by: str,
    *,
    fencing_token: int | None,
    consume_nonce: tuple[str, float] | None,
) -> AuditEntry:
    commit_fn = store.commit
    params: Mapping[str, inspect.Parameter]
    try:
        params = inspect.signature(commit_fn).parameters
    except (TypeError, ValueError):
        params = {}
    kwargs: dict[str, Any] = {}
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if fencing_token is not None and (accepts_var_kw or "fencing_token" in params):
        kwargs["fencing_token"] = fencing_token
    if consume_nonce is not None and (accepts_var_kw or "consume_nonce" in params):
        kwargs["consume_nonce"] = consume_nonce
    result: AuditEntry = commit_fn(changeset, approved_by, **kwargs)
    return result


def _uses_fenced_claim(store: Any) -> bool:
    claim_fenced = getattr(type(store), "claim_fenced", None)
    if not callable(claim_fenced):
        return False
    # Preserve subclasses (e.g. legacy test doubles) that override claim() without claim_fenced().
    custom_claim = getattr(type(store), "claim", None)
    return custom_claim is InMemoryStore.claim or "claim_fenced" in type(store).__dict__


def _authorize_apply(
    store: Any,
    changeset: Changeset,
    *,
    approval: Approval | None,
    now: float,
    auto_apply_reversible: bool,
    authorized_by: str | None,
    ttl_policy: TTLPolicy | None,
) -> tuple[str, tuple[str, float] | None]:
    """Validate approval/TTL/nonce policy and resolve the actor and nonce tuple."""
    gated = requires_approval(changeset.risk_tier, auto_apply_reversible=auto_apply_reversible)
    if gated:
        scheme, keys = _approval_gate(changeset, approval)
        refusal_reason = _classify_approval_refusal(changeset, approval, now, scheme=scheme, keys=keys)
        if refusal_reason is not None:
            raise WritebackRefused(
                f"approval required for tier '{changeset.risk_tier}' and is missing/mismatched/expired ({refusal_reason})",
                reason_code=refusal_reason,
            )
        _enforce_ttl_policy(changeset, approval, now, ttl_policy)
    verified = gated or (approval is not None and approval.matches(changeset) and approval.is_valid_at(now))
    consume_nonce: tuple[str, float] | None = None
    if verified and approval is not None and approval.nonce:
        if hasattr(store, "nonce_used") and store.nonce_used(approval.nonce):
            if changeset.idempotency_key not in store.applied_keys():
                raise NonceReplayDetected(f"approval nonce {approval.nonce!r} was already consumed")
        consume_nonce = (approval.nonce, approval.expires_at)

    approved_by = approval.approved_by if (verified and approval is not None) else (authorized_by or "auto")
    return approved_by, consume_nonce


def _release_store_claim(store: Any, idempotency_key: str, fencing_token: int | None) -> None:
    if fencing_token is not None:
        release_fenced = getattr(store, "release_fenced", None)
        if callable(release_fenced):
            release_fenced(idempotency_key, fencing_token)
            return
    store.release(idempotency_key)


def _commit_with_claim(
    store: Any,
    changeset: Changeset,
    approved_by: str,
    *,
    fencing_token: int | None,
    consume_nonce: tuple[str, float] | None,
    release_on_failure: bool = True,
) -> ApplyResult:
    try:
        entry = _call_commit(
            store,
            changeset,
            approved_by,
            fencing_token=fencing_token,
            consume_nonce=consume_nonce,
        )
    except AmbiguousCommitError:
        raise
    except BaseException:
        if release_on_failure:
            _release_store_claim(store, changeset.idempotency_key, fencing_token)
        raise
    return ApplyResult(applied=True, idempotent_skip=False, audit_id=entry.idempotency_key)


def _method_owner(cls: type[Any], name: str) -> type[Any] | None:
    for base in cls.__mro__:
        if name in base.__dict__:
            return base
    return None


def _has_own_method(store: Any, name: str, claim_owner: type[Any] | None) -> bool:
    if not callable(getattr(store, name, None)):
        return False
    owner = _method_owner(type(store), name)
    return owner is not None and (claim_owner is None or issubclass(owner, claim_owner))


def _has_active_unfenced_claim(store: Any, idempotency_key: str, *, now: float) -> bool:
    claim_owner = _method_owner(type(store), "claim")
    if _has_own_method(store, "claim_token", claim_owner):
        return store.claim_token(idempotency_key) is not None
    if _has_own_method(store, "status_snapshot", claim_owner):
        return bool(store.status_snapshot(idempotency_key, now=now).state == STATE_CLAIMED)
    claims_attr = getattr(store, "_claims", None)
    if isinstance(claims_attr, (set, frozenset, dict)):
        return idempotency_key in claims_attr
    return False


def apply(
    store: Any,
    changeset: Changeset,
    *,
    approval: Approval | None = None,
    now: float | None = None,
    auto_apply_reversible: bool = False,
    authorized_by: str | None = None,
    ttl_policy: TTLPolicy | None = None,
) -> ApplyResult:
    """Apply a staged changeset under the safety policy with fenced claim, CAS, and single-use nonce."""
    moment = time.time() if now is None else now
    approved_by, consume_nonce = _authorize_apply(
        store,
        changeset,
        approval=approval,
        now=moment,
        auto_apply_reversible=auto_apply_reversible,
        authorized_by=authorized_by,
        ttl_policy=ttl_policy,
    )

    if _uses_fenced_claim(store):
        token = store.claim_fenced(changeset.idempotency_key, now=moment)
        if token is None:
            return ApplyResult(applied=False, idempotent_skip=True, audit_id=changeset.idempotency_key)
        return _commit_with_claim(
            store,
            changeset,
            approved_by,
            fencing_token=token,
            consume_nonce=consume_nonce,
        )

    try:
        if not store.claim(changeset.idempotency_key, now=moment):
            return ApplyResult(applied=False, idempotent_skip=True, audit_id=changeset.idempotency_key)
    except AmbiguousCommitError:
        raise
    except BaseException:
        store.release(changeset.idempotency_key)
        raise
    return _commit_with_claim(
        store,
        changeset,
        approved_by,
        fencing_token=None,
        consume_nonce=consume_nonce,
    )


def reconcile_ambiguous(
    store: Any,
    changeset: Changeset,
    *,
    approval: Approval | None = None,
    now: float | None = None,
    auto_apply_reversible: bool = False,
    authorized_by: str | None = None,
    ttl_policy: TTLPolicy | None = None,
    reconciliation_evidence: ReconciliationEvidence | None = None,
    lease_window: MonotonicLeaseWindow | None = None,
    now_monotonic_ns: int | None = None,
) -> ApplyResult:
    """Reconcile and finalize an ambiguous commit that still holds an active claim."""
    moment = time.time() if now is None else now
    approved_by, consume_nonce = _authorize_apply(
        store,
        changeset,
        approval=approval,
        now=moment,
        auto_apply_reversible=auto_apply_reversible,
        authorized_by=authorized_by,
        ttl_policy=ttl_policy,
    )

    if changeset.idempotency_key in store.applied_keys():
        return ApplyResult(applied=False, idempotent_skip=True, audit_id=changeset.idempotency_key)

    token: str | None = None
    if _uses_fenced_claim(store):
        token = store.claim_token(changeset.idempotency_key)
        if token is None:
            raise WritebackRefused(
                f"no active ambiguous claim exists for idempotency_key={changeset.idempotency_key!r}",
                reason_code=REASON_NO_AMBIGUOUS_CLAIM,
            )
    elif not _has_active_unfenced_claim(store, changeset.idempotency_key, now=moment):
        raise WritebackRefused(
            f"no active ambiguous claim exists for idempotency_key={changeset.idempotency_key!r}",
            reason_code=REASON_NO_AMBIGUOUS_CLAIM,
        )

    if lease_window is not None:
        lease_ok, lease_reason = lease_window.check_active(now_monotonic_ns=now_monotonic_ns)
        if not lease_ok:
            raise WritebackRefused(
                f"lease/monitor check failed ({lease_reason}) for idempotency_key={changeset.idempotency_key!r}",
                reason_code=REASON_STALLED_MONITOR_OR_CLOCK_SKEW,
            )

    if reconciliation_evidence is None:
        raise WritebackRefused(
            f"reconciliation_evidence is required for idempotency_key={changeset.idempotency_key!r}",
            reason_code=REASON_MISSING_RECONCILIATION_EVIDENCE,
        )
    if reconciliation_evidence.idempotency_key != changeset.idempotency_key:
        raise WritebackRefused(
            f"reconciliation_evidence key mismatch ({reconciliation_evidence.idempotency_key!r} != {changeset.idempotency_key!r})",
            reason_code=REASON_MISSING_RECONCILIATION_EVIDENCE,
        )
    if reconciliation_evidence.upstream_state == "PRESENT_CONFIRMED":
        return ApplyResult(applied=False, idempotent_skip=True, audit_id=changeset.idempotency_key)

    return _commit_with_claim(
        store,
        changeset,
        approved_by,
        fencing_token=token,
        consume_nonce=consume_nonce,
        release_on_failure=False,
    )
