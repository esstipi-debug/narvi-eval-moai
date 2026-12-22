"""Signed executive Charter, its persistent version anchor, and the deterministic policy evaluator.

- `SignedCharter` is Ed25519-signed under `DOMAIN_CHARTER`. A Charter without signers never verifies.
- `anchor_charter` pins one Charter lineage per control-plane database and ratchets its version:
  an older version, a same-version substitute or a different `charter_id` is a rollback.
- `PolicyEvaluator` decides straight-through (T1) versus human review. It enforces the hard loss
  cap for everyone and the rolling 24 h cumulative cap for T1; exposure above an operation's
  envelope ceiling can only be approved by that envelope's owner.

Review times are whole seconds (integers), so the signed Charter body carries no floats.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import sqlite3
from typing import TYPE_CHECKING, Any

from .crypto import DOMAIN_CHARTER, KeyPair, PublicKeyRegistry, canonical_hash
from .tx import sqlite_tx
from .wire import (
    LedgerOperation,
    RiskTier,
    Taint,
    derive_risk_tier,
    ensure_utc,
    line_amount_minor,
    normalize_decimal_str,
    parse_decimal,
)

if TYPE_CHECKING:
    from .subledger import StagedOperationProposal

RESERVED_SIGNER_IDS = frozenset({"anonymous", "auto", "operator", "system", "llm"})
STANDING_PRINCIPAL_PREFIX = "STANDING_CHARTER:"
MAX_CHARTER_ID_CHARS = 32
TIER_T1 = "T1"
TIER_T2 = "T2"
T1_WINDOW_SECONDS = 24 * 3600.0


class GovernanceError(Exception):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def is_reserved_principal(principal_id: str) -> bool:
    """Role-like names can never act as a named human, whatever their casing or padding."""
    pid = principal_id.strip().lower()
    return not pid or pid in RESERVED_SIGNER_IDS or pid.startswith(STANDING_PRINCIPAL_PREFIX.lower())


@dataclass(frozen=True)
class OperationEnvelope:
    operation: LedgerOperation
    owner: str
    max_exposure_minor: int
    min_review_seconds: int
    allow_t1_straight_through: bool
    max_supplier_sku_exposure_minor: int | None = None
    max_supplier_sku_qty_decimal: str | None = None
    supplier_sku_window_seconds: int | None = None
    supplier_sku_cooldown_seconds: int | None = None


@dataclass(frozen=True)
class SupplierSkuUsage:
    """Active in-flight + recently cleared/applied T1 exposure and qty per (supplier, sku)."""

    supplier_tax_id: str
    sku: str
    uom_code: str
    in_flight_exposure_minor: int
    in_flight_qty_decimal: str
    latest_ts_epoch: float | None = None


def _envelope_canonical_dict(envelope: OperationEnvelope) -> dict[str, Any]:
    body: dict[str, object] = {
        "operation": envelope.operation.value,
        "owner": envelope.owner,
        "max_exposure_minor": envelope.max_exposure_minor,
        "min_review_seconds": envelope.min_review_seconds,
        "allow_t1_straight_through": envelope.allow_t1_straight_through,
    }
    if envelope.max_supplier_sku_exposure_minor is not None:
        body["max_supplier_sku_exposure_minor"] = envelope.max_supplier_sku_exposure_minor
    if envelope.max_supplier_sku_qty_decimal is not None:
        body["max_supplier_sku_qty_decimal"] = envelope.max_supplier_sku_qty_decimal
    if envelope.supplier_sku_window_seconds is not None:
        body["supplier_sku_window_seconds"] = envelope.supplier_sku_window_seconds
    if envelope.supplier_sku_cooldown_seconds is not None:
        body["supplier_sku_cooldown_seconds"] = envelope.supplier_sku_cooldown_seconds
    return body


@dataclass(frozen=True)
class SignedCharter:
    """Ed25519-signed executive Charter: who may sign, how much, and what may run unattended."""

    charter_id: str
    signed_by: str
    version: int
    max_loss_minor: int
    min_review_seconds: int
    signers: tuple[str, ...]
    envelopes: tuple[OperationEnvelope, ...]
    signature_ed25519: str
    require_sod_for_untrusted_ai: bool = True

    def canonical_body(self) -> dict[str, Any]:
        return {
            "charter_id": self.charter_id,
            "signed_by": self.signed_by,
            "version": self.version,
            "max_loss_minor": self.max_loss_minor,
            "min_review_seconds": self.min_review_seconds,
            "require_sod_for_untrusted_ai": self.require_sod_for_untrusted_ai,
            "signers": sorted(self.signers),
            "envelopes": [
                _envelope_canonical_dict(e)
                for e in sorted(self.envelopes, key=lambda x: x.operation.value)
            ],
        }

    def charter_hash(self) -> str:
        return canonical_hash(self.canonical_body())

    def verify(self, executive_keys: PublicKeyRegistry) -> bool:
        """Fail-closed: an empty signer list is never a valid Charter, whatever the signature says."""
        if len(self.signers) < 1 or not isinstance(self.require_sod_for_untrusted_ai, bool):
            return False
        return executive_keys.verify_principal(
            self.signed_by, DOMAIN_CHARTER, self.canonical_body(), self.signature_ed25519
        )

    def envelope_for(self, operation: LedgerOperation) -> OperationEnvelope | None:
        return next((e for e in self.envelopes if e.operation == operation), None)

    @property
    def standing_principal_id(self) -> str:
        """Who an unattended (T1) command is attributed to: the Charter itself, never a person."""
        return f"{STANDING_PRINCIPAL_PREFIX}{self.charter_id}:v{self.version}"

    @classmethod
    def mint(
        cls,
        *,
        executive_keypair: KeyPair,
        charter_id: str,
        version: int,
        max_loss_minor: int,
        min_review_seconds: int,
        signers: list[str],
        envelopes: list[OperationEnvelope],
        require_sod_for_untrusted_ai: bool = True,
    ) -> "SignedCharter":
        _validate_charter_terms(charter_id, min_review_seconds, signers, envelopes)
        if not isinstance(require_sod_for_untrusted_ai, bool):
            raise GovernanceError("CHARTER_SOD_POLICY_INVALID", "require_sod_for_untrusted_ai must be boolean.")
        stub = cls(
            charter_id=charter_id,
            signed_by=executive_keypair.principal_id,
            version=version,
            max_loss_minor=max_loss_minor,
            min_review_seconds=min_review_seconds,
            signers=tuple(sorted(signers)),
            envelopes=tuple(sorted(envelopes, key=lambda x: x.operation.value)),
            signature_ed25519="",
            require_sod_for_untrusted_ai=require_sod_for_untrusted_ai,
        )
        signature = executive_keypair.sign(DOMAIN_CHARTER, stub.canonical_body())
        return cls(
            charter_id=stub.charter_id,
            signed_by=stub.signed_by,
            version=stub.version,
            max_loss_minor=stub.max_loss_minor,
            min_review_seconds=stub.min_review_seconds,
            signers=stub.signers,
            envelopes=stub.envelopes,
            signature_ed25519=signature,
            require_sod_for_untrusted_ai=stub.require_sod_for_untrusted_ai,
        )


def _validate_charter_terms(
    charter_id: str, min_review_seconds: int, signers: list[str], envelopes: list[OperationEnvelope]
) -> None:
    if not signers:
        raise GovernanceError("CHARTER_WITHOUT_SIGNERS", "A Charter must name at least one signer.")
    if not charter_id or len(charter_id) > MAX_CHARTER_ID_CHARS or ":" in charter_id:
        raise GovernanceError(
            "CHARTER_ID_INVALID", f"charter_id must be 1-{MAX_CHARTER_ID_CHARS} characters without ':'."
        )
    review_times = [min_review_seconds, *(e.min_review_seconds for e in envelopes)]
    if any(isinstance(t, bool) or not isinstance(t, int) or t < 0 for t in review_times):
        raise GovernanceError("CHARTER_REVIEW_SECONDS_INVALID", "Review times are whole, non-negative seconds.")
    operations = [e.operation for e in envelopes]
    if len(operations) != len(set(operations)):
        raise GovernanceError("CHARTER_DUPLICATE_ENVELOPE", "At most one envelope per operation.")
    strangers = sorted({e.owner for e in envelopes} - set(signers))
    if strangers:
        raise GovernanceError("CHARTER_OWNER_NOT_SIGNER", f"Envelope owner(s) {strangers} are not signers.")
    for env in envelopes:
        _validate_envelope_sku_limits(env)


def _validate_positive_int_opt(value: int | None, field: str) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise GovernanceError("CHARTER_CAP_INVALID", f"{field} must be a positive integer.")


def _validate_envelope_sku_limits(env: OperationEnvelope) -> None:
    _validate_positive_int_opt(env.max_supplier_sku_exposure_minor, "max_supplier_sku_exposure_minor")
    _validate_positive_int_opt(env.supplier_sku_window_seconds, "supplier_sku_window_seconds")
    _validate_positive_int_opt(env.supplier_sku_cooldown_seconds, "supplier_sku_cooldown_seconds")
    if env.max_supplier_sku_qty_decimal is not None:
        try:
            normalize_decimal_str(env.max_supplier_sku_qty_decimal, allow_zero=False)
        except ValueError as exc:
            raise GovernanceError("CHARTER_CAP_INVALID", f"max_supplier_sku_qty_decimal invalid: {exc}") from exc


# ---------------------------------------------------------------------------
# Persistent anchor: one Charter lineage per control plane, version only moves forward
# ---------------------------------------------------------------------------

_ANCHOR_SCHEMA = """
CREATE TABLE IF NOT EXISTS charter_anchors (
    charter_id TEXT PRIMARY KEY,
    min_version INTEGER NOT NULL,
    charter_hash TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);
"""


def anchor_charter(
    conn: sqlite3.Connection, charter: SignedCharter, executive_keys: PublicKeyRegistry, *, now_utc: datetime
) -> None:
    """Load a Charter into this control plane, rejecting any rollback or substitution."""
    if not charter.verify(executive_keys):
        raise GovernanceError("CHARTER_SIGNATURE_INVALID", "Charter has no signers or its signature is invalid.")
    conn.executescript(_ANCHOR_SCHEMA)
    charter_hash = charter.charter_hash()
    stamp = ensure_utc(now_utc).isoformat()
    with sqlite_tx(conn):
        rows = conn.execute("SELECT charter_id, min_version, charter_hash FROM charter_anchors").fetchall()
        if not rows:
            conn.execute(
                "INSERT INTO charter_anchors (charter_id, min_version, charter_hash, updated_at_utc) "
                "VALUES (?, ?, ?, ?)",
                (charter.charter_id, charter.version, charter_hash, stamp),
            )
            return
        anchored_id, min_version, anchored_hash = rows[0]
        if anchored_id != charter.charter_id:
            raise GovernanceError(
                "CHARTER_ROLLBACK_DETECTED",
                f"Control plane is anchored to {anchored_id!r}, got {charter.charter_id!r}.",
            )
        if charter.version < min_version or (charter.version == min_version and charter_hash != anchored_hash):
            raise GovernanceError(
                "CHARTER_ROLLBACK_DETECTED",
                f"Charter v{charter.version} is older than, or a substitute for, anchored v{min_version}.",
            )
        if charter.version > min_version:
            conn.execute(
                "UPDATE charter_anchors SET min_version = ?, charter_hash = ?, updated_at_utc = ? WHERE charter_id = ?",
                (charter.version, charter_hash, stamp, charter.charter_id),
            )


# ---------------------------------------------------------------------------
# Policy evaluation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PolicyVerdict:
    straight_through: bool
    breaches: tuple[str, ...]
    min_review_seconds: int
    charter_hash: str
    owner_only: bool


def _aggregate_sku_lines(staged: StagedOperationProposal) -> tuple[dict[str, tuple[str, Decimal, int]], list[str]]:
    per_sku: dict[str, tuple[str, Decimal, int]] = {}
    mismatches: list[str] = []
    for ln in staged.lines:
        qty = parse_decimal(ln.qty_decimal)
        exp = line_amount_minor(qty, ln.unit_price_minor)
        prev = per_sku.get(ln.sku)
        if prev is None:
            per_sku[ln.sku] = (ln.uom_code, qty, exp)
            continue
        prev_uom, prev_qty, prev_exp = prev
        if prev_uom != ln.uom_code:
            reason = f"T1_SUPPLIER_SKU_UOM_MISMATCH:{ln.sku}"
            if reason not in mismatches:
                mismatches.append(reason)
            continue
        per_sku[ln.sku] = (prev_uom, prev_qty + qty, prev_exp + exp)
    return per_sku, mismatches


def _supplier_sku_breaches(
    staged: StagedOperationProposal,
    envelope: OperationEnvelope,
    supplier_sku_usage: Mapping[tuple[str, str], SupplierSkuUsage] | None,
    now_epoch: float | None,
) -> list[str]:
    has_cap = (
        envelope.max_supplier_sku_exposure_minor is not None
        or envelope.max_supplier_sku_qty_decimal is not None
        or envelope.supplier_sku_cooldown_seconds is not None
    )
    per_sku, breaches = _aggregate_sku_lines(staged)
    usage_map = supplier_sku_usage or {}
    for sku in sorted(per_sku):
        uom, line_qty, line_exp = per_sku[sku]
        usage = usage_map.get((staged.supplier_tax_id, sku))
        if usage is not None and usage.uom_code != uom:
            breaches.append(f"T1_SUPPLIER_SKU_UOM_MISMATCH:{sku}")
            continue
        if not has_cap:
            continue
        prior_exp = usage.in_flight_exposure_minor if usage is not None else 0
        prior_qty = parse_decimal(usage.in_flight_qty_decimal) if usage is not None else Decimal("0.0000")
        if (
            usage is not None
            and envelope.supplier_sku_cooldown_seconds is not None
            and usage.latest_ts_epoch is not None
            and now_epoch is not None
            and (now_epoch - usage.latest_ts_epoch) < envelope.supplier_sku_cooldown_seconds
        ):
            breaches.append(f"T1_SUPPLIER_SKU_COLLISION_WINDOW:{sku}")
        if (
            envelope.max_supplier_sku_exposure_minor is not None
            and prior_exp + line_exp > envelope.max_supplier_sku_exposure_minor
        ):
            breaches.append(f"T1_SUPPLIER_SKU_CAP_EXCEEDED:{sku}")
        if (
            envelope.max_supplier_sku_qty_decimal is not None
            and prior_qty + line_qty > parse_decimal(envelope.max_supplier_sku_qty_decimal)
        ):
            breaches.append(f"T1_SUPPLIER_SKU_QTY_CAP_EXCEEDED:{sku}")
    return breaches


class PolicyEvaluator:
    """Deterministic fail-closed evaluator for staged operations against a SignedCharter."""

    def __init__(self, charter: SignedCharter, executive_keys: PublicKeyRegistry) -> None:
        self.charter = charter
        self._exec_keys = executive_keys

    def evaluate(
        self,
        staged: StagedOperationProposal,
        *,
        route_tier: str,
        t1_window_exposure_minor: int,
        t1_envelope_window_exposure_minor: int = 0,
        supplier_sku_usage: Mapping[tuple[str, str], SupplierSkuUsage] | None = None,
        now_epoch: float | None = None,
    ) -> PolicyVerdict:
        """Raise on anything nobody may approve; otherwise say whether a human must, and which one."""
        charter = self.charter
        if not charter.verify(self._exec_keys):
            raise GovernanceError("CHARTER_SIGNATURE_INVALID", "Charter has no signers or its signature is invalid.")
        if staged.risk_tier != derive_risk_tier(staged.operation):
            raise GovernanceError(
                "RISK_TIER_MISMATCH", f"{staged.operation.value} cannot be declared {staged.risk_tier.value}."
            )
        envelope = charter.envelope_for(staged.operation)
        if envelope is None:
            raise GovernanceError("NO_ENVELOPE_FOR_OPERATION", f"Charter has no envelope for {staged.operation.value}.")
        exposure = staged.computed_exposure_minor
        if exposure > charter.max_loss_minor:
            raise GovernanceError(
                "EXCEEDS_CHARTER_MAX_LOSS",
                f"Exposure {exposure} exceeds the Charter cap {charter.max_loss_minor}; no signer can approve it.",
            )

        single_over_envelope = exposure > envelope.max_exposure_minor
        global_cumulative_exceeded = (t1_window_exposure_minor + exposure) > charter.max_loss_minor
        cumulative_over_envelope = (
            (not single_over_envelope)
            and t1_envelope_window_exposure_minor > 0
            and (t1_envelope_window_exposure_minor + exposure) > envelope.max_exposure_minor
        )
        owner_only = single_over_envelope or cumulative_over_envelope
        emit_envelope_cumulative = cumulative_over_envelope and (
            envelope.max_exposure_minor < charter.max_loss_minor or not global_cumulative_exceeded
        )
        reasons_for_a_human = {
            f"ROUTE_TIER_{route_tier}_REQUIRES_HUMAN": route_tier != TIER_T1,
            "RISK_IRREVERSIBLE_ALWAYS_HUMAN": staged.risk_tier == RiskTier.IRREVERSIBLE,
            "UNTRUSTED_AI_FORBIDDEN_IN_T1": staged.source_taint == Taint.UNTRUSTED_AI,
            f"ENVELOPE_DISALLOWS_T1:{staged.operation.value}": not envelope.allow_t1_straight_through,
            f"EXPOSURE_{exposure}_EXCEEDS_ENVELOPE_{envelope.max_exposure_minor}": single_over_envelope,
        }
        breaches = [reason for reason, applies in reasons_for_a_human.items() if applies]
        if emit_envelope_cumulative:
            breaches.append("T1_ENVELOPE_CUMULATIVE_CAP_EXCEEDED")
        if global_cumulative_exceeded and not any(reasons_for_a_human.values()):
            breaches.append("T1_CUMULATIVE_CAP_EXCEEDED")
        if not breaches:
            breaches.extend(_supplier_sku_breaches(staged, envelope, supplier_sku_usage, now_epoch))

        return PolicyVerdict(
            straight_through=not breaches,
            breaches=tuple(breaches),
            min_review_seconds=max(charter.min_review_seconds, envelope.min_review_seconds),
            charter_hash=charter.charter_hash(),
            owner_only=owner_only,
        )
