"""Sociotechnical governance limits shared across Narvi packs (pure stdlib).

Implements three cross-domain control-plane guardrails in ``nosilo_core``:

1. **WorkflowDeploymentEnvelope (5-rung deployment cap):** bounds route-level
   autonomy by workflow maturity (``L0_UNMAPPED``..``L5_E2E_EXCEPTIONS_ONLY``)
   with asymmetric Golden-Rule-11 transitions (evidence + signature to ascend
   by one step; immediate multi-step demotion on fault).
2. **ShiftReviewLoadBreaker (shift-only attention breaker):** monitors queue,
   hourly review throughput, TTL expiry rate, and after-hours share strictly by
   ``(workflow_class, shift_id)`` — failing closed on personal identifiers
   (BetrVG §87) — and routes only verified low-materiality reversible items
   into a deferred digest while keeping high-materiality and irreversible items
   in the priority lane.
3. **DutyClass & InterventionLock (EXPLOIT/RUN/SHAPE/ASSURE + human lock):**
   blocks ``RUN`` actors from self-assuring or reshaping controls, and enforces
   bounded-TTL signed locks after human intervention so subsequent automated
   cycles cannot overwrite human judgment silently.

Pure Python stdlib + relative ``nosilo_core`` imports only (enforced by
``tests/test_core_boundary.py``).
"""

from __future__ import annotations

import hashlib
import re
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum, IntEnum
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from . import writeback
from .sobre import a_utc, sellar, sellar_flujo
from .state_machine import StateMachineSpec

#: Default maximum TTL for a human intervention lock (72 hours = 259,200 s).
DEFAULT_MAX_LOCK_TTL_SECONDS = 259_200

#: BetrVG §87 invariant: shift load telemetry must never carry individual identifiers.
FORBIDDEN_PERSON_KEYS: frozenset[str] = frozenset(
    {
        "user",
        "user_id",
        "usuario",
        "usuario_resolutor",
        "operator",
        "operator_id",
        "person",
        "person_id",
        "employee",
        "employee_id",
        "approver",
        "approver_id",
        "worker",
        "worker_id",
        "nombre",
        "name",
        "email",
    }
)

BREAKER_NORMAL = "NORMAL"
BREAKER_THROTTLED_DIGEST = "THROTTLED_DIGEST"
BREAKER_SATURATED_PAUSE = "SATURATED_PAUSE"

_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _require_non_empty_str(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _require_int(
    name: str,
    value: Any,
    *,
    minimum: int = 0,
    maximum: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer (no floats/bools), got {type(value).__name__}")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}, got {value}")
    return value


def _rate_bps(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        return 0
    return (numerator * 10_000) // denominator


def _slug(value: str, fallback: str = "narvi") -> str:
    cleaned = "".join(c if c.isascii() and (c.isalnum() or c == "-") else "-" for c in value.strip().lower())
    cleaned = "-".join(part for part in cleaned.split("-") if part)
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"{fallback}-{cleaned}" if cleaned else fallback
    if len(cleaned) < 2:
        cleaned = f"{cleaned}-0"
    return cleaned[:40].rstrip("-") or fallback


def _opaque_seal(raw: str | None) -> str | None:
    if raw is None:
        return None
    val = raw.strip()
    if not val:
        return None
    if _HEX64.match(val):
        return val
    return hashlib.sha256(val.encode("utf-8")).hexdigest()


def reject_person_identifiers(value: Any, *, context: str = "payload") -> None:
    """Fail closed if any nested mapping contains a forbidden personal-identifier key."""
    if isinstance(value, Mapping):
        for raw_key, item in value.items():
            key_norm = str(raw_key).strip().lower()
            if key_norm in FORBIDDEN_PERSON_KEYS:
                raise ValueError(
                    f"{context}: forbidden personal-identifier key {raw_key!r} (BetrVG §87 shift-only invariant)"
                )
            reject_person_identifiers(item, context=f"{context}.{raw_key}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            reject_person_identifiers(item, context=f"{context}[{idx}]")


# ---------------------------------------------------------------------------
# Module A: 5-Rung Workflow Deployment Envelope
# ---------------------------------------------------------------------------


class DeploymentLevel(IntEnum):
    """Five-rung operational AI deployment ceiling (plus unmapped L0)."""

    L0_UNMAPPED = 0
    L1_NO_AI = 1
    L2_TASK_AUGMENT = 2
    L3_WORKFLOW_AUGMENT = 3
    L4_E2E_SUPERVISED = 4
    L5_E2E_EXCEPTIONS_ONLY = 5


_LEVEL_NAMES = tuple(lvl.name for lvl in DeploymentLevel)


def _build_deployment_transitions() -> dict[str, tuple[str, ...]]:
    transitions: dict[str, tuple[str, ...]] = {}
    levels = list(DeploymentLevel)
    for lvl in levels:
        targets: list[str] = [other.name for other in levels if other.value < lvl.value]
        if lvl.value + 1 <= DeploymentLevel.L5_E2E_EXCEPTIONS_ONLY.value:
            targets.append(DeploymentLevel(lvl.value + 1).name)
        transitions[lvl.name] = tuple(targets)
    return transitions


DEPLOYMENT_ENVELOPE_MACHINE = StateMachineSpec(
    name="workflow_deployment_envelope",
    states=_LEVEL_NAMES,
    initial=DeploymentLevel.L0_UNMAPPED.name,
    transitions=_build_deployment_transitions(),
)


@dataclass(frozen=True)
class WorkflowDeploymentEnvelope:
    """Structural AI maturity ceiling per workflow with asymmetric promotion/demotion."""

    workflow_id: str
    current_level: DeploymentLevel
    max_allowed_level: DeploymentLevel
    allow_l5: bool = False
    min_clean_cycles_for_promotion: int = 10
    consecutive_clean_cycles: int = 0
    max_unwind_rate_bps: int = 200
    last_transition_ref: str | None = None
    min_staging_lag_seconds: int = 0
    last_promotion_epoch: int | None = None

    def __post_init__(self) -> None:
        wf = _require_non_empty_str("workflow_id", self.workflow_id)
        object.__setattr__(self, "workflow_id", wf)
        if not isinstance(self.current_level, DeploymentLevel):
            object.__setattr__(self, "current_level", DeploymentLevel(self.current_level))
        if not isinstance(self.max_allowed_level, DeploymentLevel):
            object.__setattr__(self, "max_allowed_level", DeploymentLevel(self.max_allowed_level))
        if not isinstance(self.allow_l5, bool):
            raise TypeError("allow_l5 must be a bool")
        if self.max_allowed_level == DeploymentLevel.L5_E2E_EXCEPTIONS_ONLY and not self.allow_l5:
            raise ValueError("max_allowed_level=L5_E2E_EXCEPTIONS_ONLY requires allow_l5=True")
        if self.current_level > self.max_allowed_level:
            raise ValueError(
                f"current_level {self.current_level.name} exceeds max_allowed_level {self.max_allowed_level.name}"
            )
        _require_int("min_clean_cycles_for_promotion", self.min_clean_cycles_for_promotion, minimum=1)
        _require_int("consecutive_clean_cycles", self.consecutive_clean_cycles, minimum=0)
        _require_int("max_unwind_rate_bps", self.max_unwind_rate_bps, minimum=0, maximum=10_000)
        _require_int("min_staging_lag_seconds", self.min_staging_lag_seconds, minimum=0)
        if self.last_promotion_epoch is not None:
            _require_int("last_promotion_epoch", self.last_promotion_epoch, minimum=0)


def can_promote(
    env: WorkflowDeploymentEnvelope,
    *,
    signed_approval_ref: str | None,
    observed_unwind_rate_bps: int = 0,
    now_epoch: int | None = None,
) -> tuple[bool, str]:
    """Return ``(allowed, reason_code)`` for stepping ``env.current_level`` up by +1."""
    _require_int("observed_unwind_rate_bps", observed_unwind_rate_bps, minimum=0, maximum=10_000)
    if env.current_level >= env.max_allowed_level:
        return False, "deployment_at_max_allowed_level"
    next_level = DeploymentLevel(env.current_level.value + 1)
    if next_level == DeploymentLevel.L5_E2E_EXCEPTIONS_ONLY and not env.allow_l5:
        return False, "deployment_l5_not_permitted"
    if not isinstance(signed_approval_ref, str) or not signed_approval_ref.strip():
        return False, "deployment_promotion_requires_signature"
    if env.min_staging_lag_seconds > 0 and env.last_promotion_epoch is not None:
        if now_epoch is None:
            return False, "deployment_staging_lag_not_elapsed"
        _require_int("now_epoch", now_epoch, minimum=0)
        if (now_epoch - env.last_promotion_epoch) < env.min_staging_lag_seconds:
            return False, "deployment_staging_lag_not_elapsed"
    if env.consecutive_clean_cycles < env.min_clean_cycles_for_promotion:
        return False, "deployment_insufficient_clean_cycles"
    if observed_unwind_rate_bps > env.max_unwind_rate_bps:
        return False, "deployment_unwind_rate_exceeded"
    return True, "deployment_promotion_eligible"


def promote_level(
    env: WorkflowDeploymentEnvelope,
    *,
    signed_approval_ref: str,
    observed_unwind_rate_bps: int = 0,
    now_epoch: int | None = None,
) -> WorkflowDeploymentEnvelope:
    """Promote workflow deployment level strictly by +1 under Golden Rule 11."""
    allowed, reason = can_promote(
        env,
        signed_approval_ref=signed_approval_ref,
        observed_unwind_rate_bps=observed_unwind_rate_bps,
        now_epoch=now_epoch,
    )
    if not allowed:
        raise ValueError(f"Cannot promote {env.workflow_id}: {reason}")
    target = DeploymentLevel(env.current_level.value + 1)
    DEPLOYMENT_ENVELOPE_MACHINE.require_transition(
        env.current_level.name,
        target.name,
        entity_id=env.workflow_id,
    )
    return replace(
        env,
        current_level=target,
        consecutive_clean_cycles=0,
        last_transition_ref=signed_approval_ref.strip(),
        last_promotion_epoch=env.last_promotion_epoch if now_epoch is None else now_epoch,
    )


def demote_level(
    env: WorkflowDeploymentEnvelope,
    *,
    target_level: DeploymentLevel,
    reason_code: str,
) -> WorkflowDeploymentEnvelope:
    """Immediately demote workflow deployment level (single or multi-step)."""
    target = DeploymentLevel(target_level)
    reason = _require_non_empty_str("reason_code", reason_code)
    if target >= env.current_level:
        raise ValueError(
            f"Demotion requires target_level < current_level ({target.name} >= {env.current_level.name})"
        )
    DEPLOYMENT_ENVELOPE_MACHINE.require_transition(
        env.current_level.name,
        target.name,
        entity_id=env.workflow_id,
    )
    return replace(
        env,
        current_level=target,
        consecutive_clean_cycles=0,
        last_transition_ref=reason,
    )


def cap_tier_for_deployment(
    tier: str,
    risk_tier: str,
    env: WorkflowDeploymentEnvelope,
) -> tuple[str, str | None, bool]:
    """Return ``(effective_tier, reason_code, blocks_write)`` for ``env.current_level``."""
    is_external_write = risk_tier in (writeback.TIER_REVERSIBLE, writeback.TIER_IRREVERSIBLE)
    if env.current_level in (DeploymentLevel.L0_UNMAPPED, DeploymentLevel.L1_NO_AI):
        if is_external_write:
            return tier, "deployment_level_blocks_write", True
        if tier == "T1":
            return "T2", "deployment_level_capped_to_t2", False
        return tier, None, False
    if env.current_level == DeploymentLevel.L2_TASK_AUGMENT:
        if is_external_write and tier == "T1":
            return "T2", "deployment_level_capped_to_t2", False
        return tier, None, False
    return tier, None, False


def build_deployment_envelope_events(
    events: Sequence[Mapping[str, Any]],
    *,
    producer: str = "narvi-core",
    stream: str = "governance-limits",
    occurred_at: str | None = None,
) -> list[dict[str, Any]]:
    """Build sealed float-free ``event-envelope/1`` records for deployment level transitions."""
    ts = occurred_at or a_utc(datetime.now(timezone.utc))
    prod_slug = _slug(producer, "narvi-core")
    stream_slug = _slug(stream, "governance-limits")
    raw: list[dict[str, Any]] = []
    for idx, item in enumerate(events, start=1):
        action = _require_non_empty_str("action", item.get("action"))
        wf_id = _require_non_empty_str("workflow_id", item.get("workflow_id"))
        level = _require_int("level", item.get("level"), minimum=0, maximum=5)
        max_level = _require_int("max_allowed_level", item.get("max_allowed_level"), minimum=0, maximum=5)
        reason = _require_non_empty_str("reason_code", item.get("reason_code"))
        sig_ref = item.get("signature_ref")
        role_slug = _slug(str(item.get("actor_role") or "governance-engine"), "governance-engine")
        seal = _opaque_seal(item.get("actor_seal"))

        if action == "promoted":
            if not isinstance(sig_ref, str) or not sig_ref.strip():
                raise ValueError("promoted deployment event requires non-empty signature_ref")
            kind = "signature"
            event_type = "governance.deployment_level.promoted"
            actor_type = "person"
        elif action == "demoted":
            kind = "alert"
            event_type = "governance.deployment_level.demoted"
            actor_type = "system"
            sig_ref = None
        elif action == "capped":
            kind = "record"
            event_type = "governance.deployment_level.capped"
            actor_type = "system"
            sig_ref = None
        else:
            raise ValueError(f"Unknown deployment envelope event action {action!r}")

        summary = f"Workflow {wf_id} {action} at L{level} (max L{max_level}): {reason}"
        raw.append(
            {
                "producer": prod_slug,
                "stream": stream_slug,
                "event_id": f"dep:{_slug(wf_id, 'wf')}:{action}:{idx}",
                "event_type": event_type,
                "kind": kind,
                "actor": {"type": actor_type, "role": role_slug, "seal": seal},
                "objects": [{"type": "workflow", "id": wf_id}],
                "summary": summary[:280],
                "occurred_at": ts,
                "recorded_at": ts,
                "signature_ref": sig_ref.strip() if isinstance(sig_ref, str) else None,
                "payload": {
                    "workflow_id": wf_id,
                    "action": action,
                    "level": level,
                    "max_allowed_level": max_level,
                    "reason_code": reason,
                },
            }
        )
    return sellar_flujo(raw)


# ---------------------------------------------------------------------------
# Module B: Shift-Only Review Load Breaker (BetrVG §87 compliant)
# ---------------------------------------------------------------------------


SHIFT_LOAD_BREAKER_MACHINE = StateMachineSpec(
    name="shift_review_load_breaker",
    states=(BREAKER_NORMAL, BREAKER_THROTTLED_DIGEST, BREAKER_SATURATED_PAUSE),
    initial=BREAKER_NORMAL,
    transitions={
        BREAKER_NORMAL: (BREAKER_NORMAL, BREAKER_THROTTLED_DIGEST, BREAKER_SATURATED_PAUSE),
        BREAKER_THROTTLED_DIGEST: (BREAKER_NORMAL, BREAKER_THROTTLED_DIGEST, BREAKER_SATURATED_PAUSE),
        BREAKER_SATURATED_PAUSE: (BREAKER_NORMAL, BREAKER_THROTTLED_DIGEST, BREAKER_SATURATED_PAUSE),
    },
)


@dataclass(frozen=True)
class ShiftCapacityPolicy:
    """Per-shift review attention budget (strictly aggregated, never per person)."""

    workflow_class: str
    shift_id: str
    max_pending_t2_per_shift: int
    max_reviews_per_hour: int
    max_ttl_expiry_rate_bps: int = 2000
    max_after_hours_share_bps: int = 1000
    materiality_floor_minor: int = 0
    digest_window_seconds: int = 3600
    saturation_queue_pct: int = 150
    saturation_expiry_rate_bps: int = 5000

    def __post_init__(self) -> None:
        object.__setattr__(self, "workflow_class", _require_non_empty_str("workflow_class", self.workflow_class))
        object.__setattr__(self, "shift_id", _require_non_empty_str("shift_id", self.shift_id))
        _require_int("max_pending_t2_per_shift", self.max_pending_t2_per_shift, minimum=1)
        _require_int("max_reviews_per_hour", self.max_reviews_per_hour, minimum=1)
        _require_int("max_ttl_expiry_rate_bps", self.max_ttl_expiry_rate_bps, minimum=0, maximum=10_000)
        _require_int("max_after_hours_share_bps", self.max_after_hours_share_bps, minimum=0, maximum=10_000)
        _require_int("materiality_floor_minor", self.materiality_floor_minor, minimum=0)
        _require_int("digest_window_seconds", self.digest_window_seconds, minimum=60)
        _require_int("saturation_queue_pct", self.saturation_queue_pct, minimum=101)
        _require_int("saturation_expiry_rate_bps", self.saturation_expiry_rate_bps, minimum=0, maximum=10_000)


@dataclass(frozen=True)
class ShiftLoadSnapshot:
    """Shift-level telemetry snapshot checked fail-closed against person identifiers."""

    workflow_class: str
    shift_id: str
    pending_t2_count: int
    reviews_last_hour: int
    expired_count_in_window: int
    total_decided_or_expired_in_window: int
    after_hours_count_in_window: int
    total_events_in_window: int
    observed_at_utc: str
    metadata: Mapping[str, Any] = MappingProxyType({})

    def __post_init__(self) -> None:
        object.__setattr__(self, "workflow_class", _require_non_empty_str("workflow_class", self.workflow_class))
        object.__setattr__(self, "shift_id", _require_non_empty_str("shift_id", self.shift_id))
        object.__setattr__(self, "observed_at_utc", _require_non_empty_str("observed_at_utc", self.observed_at_utc))
        _require_int("pending_t2_count", self.pending_t2_count, minimum=0)
        _require_int("reviews_last_hour", self.reviews_last_hour, minimum=0)
        exp = _require_int("expired_count_in_window", self.expired_count_in_window, minimum=0)
        tot_dec = _require_int(
            "total_decided_or_expired_in_window",
            self.total_decided_or_expired_in_window,
            minimum=0,
        )
        if exp > tot_dec:
            raise ValueError("expired_count_in_window cannot exceed total_decided_or_expired_in_window")
        ah = _require_int("after_hours_count_in_window", self.after_hours_count_in_window, minimum=0)
        tot_ev = _require_int("total_events_in_window", self.total_events_in_window, minimum=0)
        if ah > tot_ev:
            raise ValueError("after_hours_count_in_window cannot exceed total_events_in_window")
        reject_person_identifiers(self.metadata, context="ShiftLoadSnapshot.metadata")
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class ShiftLoadAssessment:
    """Deterministic integer-only shift load breaker verdict."""

    workflow_class: str
    shift_id: str
    state: str
    trigger_reasons: tuple[str, ...]
    pending_t2_count: int
    reviews_last_hour: int
    ttl_expiry_rate_bps: int
    after_hours_share_bps: int
    digest_window_seconds: int
    materiality_floor_minor: int
    observed_at_utc: str


def evaluate_shift_load(
    policy: ShiftCapacityPolicy,
    snapshot: ShiftLoadSnapshot,
) -> ShiftLoadAssessment:
    """Evaluate shift review load without any floating-point arithmetic or person tracking."""
    if (policy.workflow_class, policy.shift_id) != (snapshot.workflow_class, snapshot.shift_id):
        raise ValueError(
            f"Shift mismatch: policy ({policy.workflow_class}, {policy.shift_id}) != "
            f"snapshot ({snapshot.workflow_class}, {snapshot.shift_id})"
        )
    expiry_bps = _rate_bps(
        snapshot.expired_count_in_window,
        snapshot.total_decided_or_expired_in_window,
    )
    after_hours_bps = _rate_bps(
        snapshot.after_hours_count_in_window,
        snapshot.total_events_in_window,
    )

    sat_reasons: list[str] = []
    if snapshot.pending_t2_count * 100 >= policy.max_pending_t2_per_shift * policy.saturation_queue_pct:
        sat_reasons.append("pending_t2_saturation_threshold")
    if expiry_bps >= policy.saturation_expiry_rate_bps:
        sat_reasons.append("ttl_expiry_saturation_threshold")

    throttle_reasons: list[str] = []
    if snapshot.pending_t2_count > policy.max_pending_t2_per_shift:
        throttle_reasons.append("pending_t2_above_budget")
    if snapshot.reviews_last_hour > policy.max_reviews_per_hour:
        throttle_reasons.append("hourly_review_rate_above_budget")
    if expiry_bps > policy.max_ttl_expiry_rate_bps:
        throttle_reasons.append("ttl_expiry_rate_above_budget")
    if after_hours_bps > policy.max_after_hours_share_bps:
        throttle_reasons.append("after_hours_share_above_budget")

    if sat_reasons:
        state = BREAKER_SATURATED_PAUSE
        reasons = tuple(sat_reasons + [r for r in throttle_reasons if r not in sat_reasons])
    elif throttle_reasons:
        state = BREAKER_THROTTLED_DIGEST
        reasons = tuple(throttle_reasons)
    else:
        state = BREAKER_NORMAL
        reasons = ()

    return ShiftLoadAssessment(
        workflow_class=policy.workflow_class,
        shift_id=policy.shift_id,
        state=state,
        trigger_reasons=reasons,
        pending_t2_count=snapshot.pending_t2_count,
        reviews_last_hour=snapshot.reviews_last_hour,
        ttl_expiry_rate_bps=expiry_bps,
        after_hours_share_bps=after_hours_bps,
        digest_window_seconds=policy.digest_window_seconds,
        materiality_floor_minor=policy.materiality_floor_minor,
        observed_at_utc=snapshot.observed_at_utc,
    )


def build_shift_load_envelope(
    assessment: ShiftLoadAssessment,
    *,
    producer: str = "narvi-core",
    stream: str = "governance-limits",
    seq: int = 1,
    previous: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a sealed ``event-envelope/1`` alert for a throttled or saturated shift."""
    if assessment.state not in (BREAKER_THROTTLED_DIGEST, BREAKER_SATURATED_PAUSE):
        raise ValueError(f"Shift load alert only applies to THROTTLED/SATURATED states, got {assessment.state!r}")
    is_sat = assessment.state == BREAKER_SATURATED_PAUSE
    event_type = "governance.shift_load.saturated" if is_sat else "governance.shift_load.throttled"
    shift_key = f"{assessment.workflow_class}:{assessment.shift_id}"
    summary = (
        f"Shift {shift_key} {assessment.state}: pending={assessment.pending_t2_count}, "
        f"expiry={assessment.ttl_expiry_rate_bps}bps, after_hours={assessment.after_hours_share_bps}bps"
    )
    event = {
        "producer": _slug(producer, "narvi-core"),
        "stream": _slug(stream, "governance-limits"),
        "event_id": f"shift:{_slug(assessment.workflow_class, 'wf')}:{_slug(assessment.shift_id, 'sh')}:{seq}",
        "event_type": event_type,
        "kind": "alert",
        "actor": {"type": "system", "role": "shift-load-breaker", "seal": None},
        "objects": [{"type": "shift", "id": shift_key}],
        "summary": summary[:280],
        "occurred_at": assessment.observed_at_utc,
        "recorded_at": assessment.observed_at_utc,
        "signature_ref": None,
        "payload": {
            "workflow_class": assessment.workflow_class,
            "shift_id": assessment.shift_id,
            "state": assessment.state,
            "trigger_reasons": list(assessment.trigger_reasons),
            "pending_t2_count": assessment.pending_t2_count,
            "reviews_last_hour": assessment.reviews_last_hour,
            "ttl_expiry_rate_bps": assessment.ttl_expiry_rate_bps,
            "after_hours_share_bps": assessment.after_hours_share_bps,
            "materiality_floor_minor": assessment.materiality_floor_minor,
        },
    }
    return sellar(event, previous)


# ---------------------------------------------------------------------------
# Module C: EXPLOIT / RUN / SHAPE / ASSURE Duty Separation & InterventionLock
# ---------------------------------------------------------------------------


class DutyClass(str, Enum):
    """WEF Table 5.1 AI task & authority classes."""

    EXPLOIT = "exploit"
    RUN = "run"
    SHAPE = "shape"
    ASSURE = "assure"


_LOCK_AUTHORITY_DUTIES = frozenset({DutyClass.ASSURE, DutyClass.SHAPE})


def _normalize_duty(value: DutyClass | str) -> DutyClass | None:
    if isinstance(value, DutyClass):
        return value
    if not isinstance(value, str):
        return None
    try:
        return DutyClass(value.strip().lower())
    except ValueError:
        return None


def evaluate_duty_separation(
    actor_duty: DutyClass | str,
    target_duty: DutyClass | str,
    *,
    actor_seal: str | None = None,
    producer_seal: str | None = None,
) -> str | None:
    """Return refusal reason code on duty conflict, or ``None`` when permitted."""
    actor = _normalize_duty(actor_duty)
    target = _normalize_duty(target_duty)
    if actor is None or target is None:
        return "duty_unknown_fail_closed"
    if actor == DutyClass.RUN and target == DutyClass.ASSURE:
        return "duty_conflict_run_cannot_assure"
    if actor == DutyClass.RUN and target == DutyClass.SHAPE:
        return "duty_conflict_run_cannot_shape"
    if (
        target == DutyClass.ASSURE
        and actor_seal is not None
        and producer_seal is not None
        and actor_seal.strip()
        and actor_seal.strip() == producer_seal.strip()
    ):
        return "duty_conflict_self_assurance"
    return None


def format_lock_key(target: str, entity_id: str, field: str) -> str:
    """Canonical composite lock key for ``PreToolGate`` / ``ExecutionContext``."""
    return f"{_require_non_empty_str('target', target)}:{_require_non_empty_str('entity_id', entity_id)}:{_require_non_empty_str('field', field)}"


@dataclass(frozen=True)
class InterventionLock:
    """Bounded-TTL human intervention lock preventing silent automated overwrites."""

    lock_id: str
    target: str
    entity_id: str
    field: str
    locked_by_role: str
    duty_class: DutyClass
    reason_code: str
    created_at_epoch: int
    expires_at_epoch: int
    signature_ref: str
    locked_by_seal: str | None = None
    max_ttl_seconds: int = DEFAULT_MAX_LOCK_TTL_SECONDS

    def __post_init__(self) -> None:
        object.__setattr__(self, "lock_id", _require_non_empty_str("lock_id", self.lock_id))
        object.__setattr__(self, "target", _require_non_empty_str("target", self.target))
        object.__setattr__(self, "entity_id", _require_non_empty_str("entity_id", self.entity_id))
        object.__setattr__(self, "field", _require_non_empty_str("field", self.field))
        object.__setattr__(self, "locked_by_role", _require_non_empty_str("locked_by_role", self.locked_by_role))
        object.__setattr__(self, "reason_code", _require_non_empty_str("reason_code", self.reason_code))
        object.__setattr__(self, "signature_ref", _require_non_empty_str("signature_ref", self.signature_ref))

        duty = _normalize_duty(self.duty_class)
        if duty not in _LOCK_AUTHORITY_DUTIES:
            raise ValueError(
                f"InterventionLock requires duty_class in (ASSURE, SHAPE), got {self.duty_class!r}"
            )
        object.__setattr__(self, "duty_class", duty)

        created = _require_int("created_at_epoch", self.created_at_epoch, minimum=0)
        expires = _require_int("expires_at_epoch", self.expires_at_epoch, minimum=1)
        max_ttl = _require_int("max_ttl_seconds", self.max_ttl_seconds, minimum=1)
        ttl = expires - created
        if ttl <= 0:
            raise ValueError("expires_at_epoch must be strictly greater than created_at_epoch")
        if ttl > max_ttl:
            raise ValueError(f"InterventionLock TTL {ttl}s exceeds max_ttl_seconds {max_ttl}s")

    def matches(self, target: str, entity_id: str, field: str | None = None) -> bool:
        if self.target != target:
            return False
        if self.entity_id != "*" and entity_id != "*" and self.entity_id != entity_id:
            return False
        if field is None or self.field == "*" or field == "*":
            return True
        return self.field == field

    def is_active(self, now_epoch: int | None) -> bool:
        """Fail-closed: without a trusted integer clock, treat the lock as active."""
        if now_epoch is None:
            return True
        now_i = _require_int("now_epoch", now_epoch, minimum=0)
        return self.created_at_epoch <= now_i < self.expires_at_epoch

    def lock_key(self) -> str:
        return format_lock_key(self.target, self.entity_id, self.field)


@runtime_checkable
class InterventionLockStore(Protocol):
    """Storage protocol for human intervention locks (in-memory in Phase 1)."""

    def acquire(self, lock: InterventionLock) -> InterventionLock: ...

    def active_locks(
        self,
        *,
        target: str,
        entity_id: str,
        field: str | None = None,
        now_epoch: int | None = None,
    ) -> tuple[InterventionLock, ...]: ...

    def lock_keys(self, *, now_epoch: int | None = None) -> frozenset[str]: ...

    def release(
        self,
        lock_id: str,
        *,
        released_by_duty: DutyClass | str,
        reason: str,
        signature_ref: str,
        now_epoch: int,
    ) -> InterventionLock: ...


class InMemoryInterventionLockStore:
    """Thread-safe in-memory reference store for ``InterventionLock`` records."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._locks: dict[str, InterventionLock] = {}
        self._released: dict[str, tuple[int, str, str]] = {}

    def acquire(self, lock: InterventionLock) -> InterventionLock:
        with self._lock:
            if lock.lock_id in self._locks and lock.lock_id not in self._released:
                raise ValueError(f"Active InterventionLock already exists for lock_id={lock.lock_id!r}")
            self._locks[lock.lock_id] = lock
            self._released.pop(lock.lock_id, None)
            return lock

    def active_locks(
        self,
        *,
        target: str,
        entity_id: str,
        field: str | None = None,
        now_epoch: int | None = None,
    ) -> tuple[InterventionLock, ...]:
        with self._lock:
            matched: list[InterventionLock] = []
            for lock_id, lock in sorted(self._locks.items()):
                if lock_id in self._released:
                    continue
                if lock.is_active(now_epoch) and lock.matches(target, entity_id, field):
                    matched.append(lock)
            return tuple(matched)

    def lock_keys(self, *, now_epoch: int | None = None) -> frozenset[str]:
        with self._lock:
            keys: set[str] = set()
            for lock_id, lock in self._locks.items():
                if lock_id in self._released:
                    continue
                if lock.is_active(now_epoch):
                    keys.add(lock.lock_key())
            return frozenset(keys)

    def release(
        self,
        lock_id: str,
        *,
        released_by_duty: DutyClass | str,
        reason: str,
        signature_ref: str,
        now_epoch: int,
    ) -> InterventionLock:
        lid = _require_non_empty_str("lock_id", lock_id)
        duty = _normalize_duty(released_by_duty)
        if duty not in _LOCK_AUTHORITY_DUTIES:
            raise ValueError(
                f"Only ASSURE or SHAPE authority may release a human intervention lock, got {released_by_duty!r}"
            )
        reason_clean = _require_non_empty_str("reason", reason)
        sig_clean = _require_non_empty_str("signature_ref", signature_ref)
        released_at = _require_int("now_epoch", now_epoch, minimum=0)
        with self._lock:
            if lid not in self._locks or lid in self._released:
                raise KeyError(f"No active lock found for {lid!r}")
            self._released[lid] = (released_at, reason_clean, sig_clean)
            return self._locks[lid]


def build_intervention_lock_events(
    events: Iterable[Mapping[str, Any]],
    *,
    producer: str = "narvi-core",
    stream: str = "governance-limits",
) -> list[dict[str, Any]]:
    """Build sealed float-free ``event-envelope/1`` records for intervention locks."""
    prod_slug = _slug(producer, "narvi-core")
    stream_slug = _slug(stream, "governance-limits")
    raw: list[dict[str, Any]] = []
    for idx, item in enumerate(events, start=1):
        action = _require_non_empty_str("action", item.get("action"))
        lock = item["lock"]
        if not isinstance(lock, InterventionLock):
            raise TypeError("item['lock'] must be an InterventionLock")
        ts_epoch = _require_int("occurred_at_epoch", item.get("occurred_at_epoch", lock.created_at_epoch), minimum=0)
        ts = a_utc(ts_epoch)
        role_slug = _slug(lock.locked_by_role, "operator-assure")
        seal = _opaque_seal(lock.locked_by_seal)

        if action == "acquired":
            kind = "signature"
            event_type = "governance.intervention_lock.acquired"
            actor_type = "person"
            sig_ref = lock.signature_ref
            summary = f"Intervention lock {lock.lock_id} acquired on {lock.target}:{lock.entity_id}.{lock.field}"
        elif action == "blocked_overwrite":
            kind = "alert"
            event_type = "governance.intervention_lock.blocked_overwrite"
            actor_type = "system"
            role_slug = "governance-engine"
            seal = None
            sig_ref = None
            summary = f"Blocked automated overwrite against active lock {lock.lock_id} ({lock.reason_code})"
        elif action == "released":
            sig_ref_raw = _require_non_empty_str("signature_ref", item.get("signature_ref"))
            kind = "signature"
            event_type = "governance.intervention_lock.released"
            actor_type = "person"
            sig_ref = sig_ref_raw
            summary = f"Intervention lock {lock.lock_id} released on {lock.target}:{lock.entity_id}.{lock.field}"
        else:
            raise ValueError(f"Unknown intervention lock event action {action!r}")

        raw.append(
            {
                "producer": prod_slug,
                "stream": stream_slug,
                "event_id": f"lock:{_slug(lock.lock_id, 'lk')}:{action}:{idx}",
                "event_type": event_type,
                "kind": kind,
                "actor": {"type": actor_type, "role": role_slug, "seal": seal},
                "objects": [{"type": "entity", "id": f"{lock.target}:{lock.entity_id}"}],
                "summary": summary[:280],
                "occurred_at": ts,
                "recorded_at": ts,
                "signature_ref": sig_ref,
                "payload": {
                    "lock_id": lock.lock_id,
                    "target": lock.target,
                    "entity_id": lock.entity_id,
                    "field": lock.field,
                    "duty_class": lock.duty_class.value,
                    "reason_code": lock.reason_code,
                    "created_at_epoch": lock.created_at_epoch,
                    "expires_at_epoch": lock.expires_at_epoch,
                },
            }
        )
    return sellar_flujo(raw)
