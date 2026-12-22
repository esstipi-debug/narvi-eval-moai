"""Shared domain-agnostic autonomy enforcement (T1-T3) & Agent Fleet telemetry.

Lifts Narvi Rule 7 ("every agent only proposes; autonomy tiers T1-T3 and signing
pass through the shared core") into ``nosilo_core`` so every product pack reuses
identical tier enforcement, 120 s irreversible TTL parity, canary write fencing,
and integer/basis-point-only ``event-envelope/1`` agent-fleet telemetry.

Pure Python stdlib + relative ``nosilo_core`` imports only (enforced by
``tests/test_core_boundary.py``).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from . import escalation, writeback
from .governance_limits import (
    BREAKER_SATURATED_PAUSE,
    BREAKER_THROTTLED_DIGEST,
    InterventionLock,
    ShiftLoadAssessment,
    WorkflowDeploymentEnvelope,
    cap_tier_for_deployment,
)
from .guided import GuidedOutcome, HandoffPacket, as_executed, as_handoff
from .sobre import a_utc, sellar_flujo

TIER_T1 = "T1"
TIER_T2 = "T2"
TIER_T3 = "T3"
VALID_AUTONOMY_TIERS: tuple[str, str, str] = (TIER_T1, TIER_T2, TIER_T3)

STATUS_AUTO_EXECUTED = "auto_executed"
STATUS_PENDING = "pending"
STATUS_ACKNOWLEDGED = "acknowledged"
STATUS_ESCALATED = "escalated"
STATUS_EXPIRED = "expired"
STATUS_APPLYING = "applying"
STATUS_APPLIED = "applied"
STATUS_REJECTED = "rejected"
STATUS_DEFERRED_DIGEST = "deferred_digest"

RISK_ANALYSIS = "analysis"
VALID_OUTCOMES = frozenset({"accepted", "overridden", "rejected", "unwound", "auto_executed", "escalated"})


def _require_non_bool_int(name: str, value: Any, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer (no floats/bools), got {type(value).__name__}")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def _slug(value: str, fallback: str = "agent") -> str:
    cleaned = "".join(c if c.isascii() and (c.isalnum() or c == "-") else "-" for c in value.strip().lower())
    cleaned = "-".join(part for part in cleaned.split("-") if part)
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"{fallback}-{cleaned}" if cleaned else fallback
    if len(cleaned) < 2:
        cleaned = f"{cleaned}-0"
    return cleaned[:40]


def resolve_risk_tier_ttl(
    risk_tier: str,
    *,
    ttl_seconds: float | None = None,
    policy: writeback.TTLPolicy = writeback.RISK_TIER_TTL_POLICY,
) -> float:
    """Resolve and validate approval TTL seconds with 120 s irreversible parity."""
    if risk_tier == RISK_ANALYSIS:
        if ttl_seconds is None:
            return float(policy.reversible_default_seconds)
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0")
        return float(ttl_seconds)
    if ttl_seconds is None:
        if risk_tier == writeback.TIER_IRREVERSIBLE:
            return policy.validate(risk_tier, policy.irreversible_default_seconds)
        return policy.validate(risk_tier, policy.default_for(risk_tier))
    return policy.validate(risk_tier, ttl_seconds)


@dataclass(frozen=True)
class AutonomyDecision:
    """Deterministic tier-enforcement verdict shared across Narvi products."""

    tier: str
    status: str
    requires_human_signature: bool
    ttl_seconds: float | None
    reason_code: str
    escalated: bool
    outcome: GuidedOutcome
    proposed_tier: str | None = None
    applied_tier: str | None = None


def _intervention_lock_decision(
    *,
    tier: str,
    summary: str,
    action_label: str,
    target: str,
    record_id: str,
    payload: Mapping[str, Any] | None,
    lock: InterventionLock,
) -> AutonomyDecision:
    if tier == TIER_T3:
        outcome = escalation.escalate(
            summary,
            escalation.OPERATIONAL,
            f"Human intervention lock {lock.lock_id} active on {target}: {lock.reason_code}.",
            recommendation=summary,
        )
        return AutonomyDecision(
            tier=tier,
            status=STATUS_ESCALATED,
            requires_human_signature=True,
            ttl_seconds=None,
            reason_code="human_intervention_lock_active",
            escalated=True,
            outcome=outcome,
            proposed_tier=tier,
            applied_tier=tier,
        )
    handoff = HandoffPacket(
        title=f"Blocked by lock {lock.lock_id} ({target})",
        steps=[
            f"Manual lock {lock.lock_id} ({lock.reason_code}) protects {record_id or action_label} on {target}.",
            "Release the lock with ASSURE/SHAPE authority before retrying automated action.",
        ],
        data={"lock_id": lock.lock_id, "target": target, "record_id": record_id, **dict(payload or {})},
        risk_if_skipped="Automated cycle would overwrite an active human intervention.",
    )
    return AutonomyDecision(
        tier=tier,
        status=STATUS_REJECTED,
        requires_human_signature=True,
        ttl_seconds=None,
        reason_code="human_intervention_lock_active",
        escalated=False,
        outcome=as_handoff(f"Intervention lock active: {summary}", [handoff]),
        proposed_tier=tier,
        applied_tier=None,
    )


def enforce_tier_policy(
    tier: str,
    *,
    risk_tier: str,
    summary: str,
    action_label: str,
    target: str,
    record_id: str = "",
    payload: Mapping[str, Any] | None = None,
    ttl_seconds: float | None = None,
    policy: writeback.TTLPolicy = writeback.RISK_TIER_TTL_POLICY,
    canary: bool = False,
    deployment_envelope: WorkflowDeploymentEnvelope | None = None,
    shift_load: ShiftLoadAssessment | None = None,
    exposure_minor: int | None = None,
    active_intervention_lock: InterventionLock | None = None,
    now_epoch: int | None = None,
) -> AutonomyDecision:
    """Enforce T1-T3 autonomy rules deterministically (fail-closed)."""
    if tier not in VALID_AUTONOMY_TIERS:
        raise ValueError(f"Unknown autonomy tier {tier!r}; expected one of {VALID_AUTONOMY_TIERS}")
    if risk_tier not in (RISK_ANALYSIS, writeback.TIER_REVERSIBLE, writeback.TIER_IRREVERSIBLE):
        raise ValueError(f"Unknown risk_tier {risk_tier!r}")
    if not summary.strip():
        raise ValueError("summary must be non-empty")

    is_external_write = risk_tier in (writeback.TIER_REVERSIBLE, writeback.TIER_IRREVERSIBLE)
    if canary and is_external_write:
        handoff = HandoffPacket(
            title=f"Canary blocked before {target}",
            steps=[f"Inspect canary decision for {action_label} in sandbox only; never commit to {target}."],
            data=dict(payload or {}),
            risk_if_skipped="Canary transaction would contaminate external system of record.",
        )
        return AutonomyDecision(
            tier=tier,
            status=STATUS_REJECTED,
            requires_human_signature=True,
            ttl_seconds=None,
            reason_code="canary_write_blocked",
            escalated=False,
            outcome=as_handoff(f"Canary write blocked: {summary}", [handoff]),
            proposed_tier=tier,
            applied_tier=None,
        )

    if active_intervention_lock is not None and active_intervention_lock.is_active(now_epoch):
        entity = str((payload or {}).get("entity_id") or record_id or "*")
        raw_field = (payload or {}).get("field")
        field_name = str(raw_field) if raw_field is not None else None
        if active_intervention_lock.matches(target, entity, field_name):
            return _intervention_lock_decision(
                tier=tier,
                summary=summary,
                action_label=action_label,
                target=target,
                record_id=record_id,
                payload=payload,
                lock=active_intervention_lock,
            )

    if tier == TIER_T3:
        outcome = escalation.escalate(
            summary,
            escalation.OPERATIONAL,
            f"Tier T3 requires named human decision before acting on {target}.",
            recommendation=summary,
        )
        return AutonomyDecision(
            tier=tier,
            status=STATUS_ESCALATED,
            requires_human_signature=True,
            ttl_seconds=None,
            reason_code="t3_escalated",
            escalated=True,
            outcome=outcome,
            proposed_tier=tier,
            applied_tier=tier,
        )

    effective_tier = tier
    dep_reason: str | None = None
    if deployment_envelope is not None:
        effective_tier, dep_reason, blocks_write = cap_tier_for_deployment(tier, risk_tier, deployment_envelope)
        if blocks_write:
            handoff = HandoffPacket(
                title=f"Deployment level blocks write ({target})",
                steps=[
                    f"Workflow {deployment_envelope.workflow_id} is at {deployment_envelope.current_level.name}.",
                    "Promote deployment envelope with signed evidence before enabling writes.",
                ],
                data={"workflow_id": deployment_envelope.workflow_id, "target": target, **dict(payload or {})},
                risk_if_skipped="Write would bypass structural workflow deployment envelope.",
            )
            return AutonomyDecision(
                tier=tier,
                status=STATUS_REJECTED,
                requires_human_signature=True,
                ttl_seconds=None,
                reason_code=dep_reason or "deployment_level_blocks_write",
                escalated=False,
                outcome=as_handoff(f"Deployment level blocks write: {summary}", [handoff]),
                proposed_tier=tier,
                applied_tier=None,
            )

    resolved_ttl = resolve_risk_tier_ttl(risk_tier, ttl_seconds=ttl_seconds, policy=policy)

    if effective_tier == TIER_T1 and risk_tier != writeback.TIER_IRREVERSIBLE:
        return AutonomyDecision(
            tier=effective_tier,
            status=STATUS_AUTO_EXECUTED,
            requires_human_signature=False,
            ttl_seconds=resolved_ttl,
            reason_code="t1_auto_executed",
            escalated=False,
            outcome=as_executed(summary),
            proposed_tier=tier,
            applied_tier=effective_tier,
        )

    final_applied_tier = (
        TIER_T2
        if (effective_tier == TIER_T1 and risk_tier == writeback.TIER_IRREVERSIBLE)
        else effective_tier
    )
    if shift_load is not None and shift_load.state in (BREAKER_THROTTLED_DIGEST, BREAKER_SATURATED_PAUSE):
        low_materiality = (
            risk_tier != writeback.TIER_IRREVERSIBLE
            and exposure_minor is not None
            and not isinstance(exposure_minor, bool)
            and isinstance(exposure_minor, int)
            and exposure_minor < shift_load.materiality_floor_minor
        )
        if risk_tier == writeback.TIER_IRREVERSIBLE:
            reason_code = "shift_load_priority_lane"
            status = STATUS_PENDING
        elif low_materiality:
            reason_code = "shift_load_deferred_digest"
            status = STATUS_DEFERRED_DIGEST
        elif shift_load.state == BREAKER_SATURATED_PAUSE:
            outcome = escalation.escalate(
                summary,
                escalation.OPERATIONAL,
                f"Shift {shift_load.workflow_class}:{shift_load.shift_id} is SATURATED_PAUSE; escalate {target}.",
                recommendation=summary,
            )
            return AutonomyDecision(
                tier=effective_tier,
                status=STATUS_ESCALATED,
                requires_human_signature=True,
                ttl_seconds=None,
                reason_code="shift_load_saturated_escalated",
                escalated=True,
                outcome=outcome,
                proposed_tier=tier,
                applied_tier=final_applied_tier,
            )
        else:
            reason_code = "shift_load_priority_lane"
            status = STATUS_PENDING

        digest_note = (
            f"Grouped into {shift_load.digest_window_seconds}s shift digest (never auto-executed)"
            if status == STATUS_DEFERRED_DIGEST
            else f"Signature expires in {int(resolved_ttl)}s"
        )
        handoff = HandoffPacket(
            title=f"Approve {action_label} ({target})",
            steps=[
                f"Review staged proposal {record_id or action_label} targeting {target}.",
                digest_note,
            ],
            data={
                "record_id": record_id,
                "target": target,
                "risk_tier": risk_tier,
                "shift_state": shift_load.state,
                **dict(payload or {}),
            },
            deadline=digest_note,
            risk_if_skipped="Staged proposal expires unapplied; no external write occurs.",
        )
        return AutonomyDecision(
            tier=effective_tier,
            status=status,
            requires_human_signature=True,
            ttl_seconds=resolved_ttl,
            reason_code=reason_code,
            escalated=False,
            outcome=as_handoff(summary, [handoff]),
            proposed_tier=tier,
            applied_tier=final_applied_tier,
        )

    reason_code = dep_reason or (
        "t1_irreversible_downgraded_to_t2"
        if tier == TIER_T1 and risk_tier == writeback.TIER_IRREVERSIBLE
        else "t2_pending_signature"
    )
    deadline_note = f"Signature expires in {int(resolved_ttl)}s"
    handoff = HandoffPacket(
        title=f"Approve {action_label} ({target})",
        steps=[
            f"Review staged proposal {record_id or action_label} targeting {target}.",
            f"Sign within {int(resolved_ttl)}s or reject explicitly.",
        ],
        data={"record_id": record_id, "target": target, "risk_tier": risk_tier, **dict(payload or {})},
        deadline=deadline_note,
        risk_if_skipped="Staged proposal expires unapplied; no external write occurs.",
    )
    return AutonomyDecision(
        tier=effective_tier,
        status=STATUS_PENDING,
        requires_human_signature=True,
        ttl_seconds=resolved_ttl,
        reason_code=reason_code,
        escalated=False,
        outcome=as_handoff(summary, [handoff]),
        proposed_tier=tier,
        applied_tier=final_applied_tier,
    )


@dataclass(frozen=True)
class AgentTelemetryRecord:
    """Single integer-only agent proposal/execution telemetry record."""

    agent_id: str
    producer: str
    tier: str
    outcome: str
    prompt_tokens: int
    completion_tokens: int
    cost_micro_usd: int
    latency_ms: int
    unwind_cost_minor: int = 0
    occurred_at: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.agent_id, str) or not self.agent_id.strip():
            raise ValueError("agent_id must be a non-empty string")
        if self.tier not in VALID_AUTONOMY_TIERS:
            raise ValueError(f"Unknown tier {self.tier!r}")
        if self.outcome not in VALID_OUTCOMES:
            raise ValueError(f"Unknown outcome {self.outcome!r}")
        _require_non_bool_int("prompt_tokens", self.prompt_tokens)
        _require_non_bool_int("completion_tokens", self.completion_tokens)
        _require_non_bool_int("cost_micro_usd", self.cost_micro_usd)
        _require_non_bool_int("latency_ms", self.latency_ms)
        _require_non_bool_int("unwind_cost_minor", self.unwind_cost_minor)


@dataclass(frozen=True)
class AgentFleetSummary:
    """Float-free integer/basis-point aggregate per agent for event-envelope/1."""

    agent_id: str
    producer: str
    total_proposals: int
    accepted_count: int
    overridden_count: int
    rejected_count: int
    unwound_count: int
    auto_executed_count: int
    escalated_count: int
    accept_rate_bps: int
    override_rate_bps: int
    reject_rate_bps: int
    unwind_rate_bps: int
    total_tokens: int
    token_budget: int | None
    budget_exceeded: bool
    total_cost_micro_usd: int
    avg_latency_ms: int
    total_unwind_cost_minor: int

    def to_payload(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "producer": self.producer,
            "total_proposals": self.total_proposals,
            "accepted_count": self.accepted_count,
            "overridden_count": self.overridden_count,
            "rejected_count": self.rejected_count,
            "unwound_count": self.unwound_count,
            "auto_executed_count": self.auto_executed_count,
            "escalated_count": self.escalated_count,
            "accept_rate_bps": self.accept_rate_bps,
            "override_rate_bps": self.override_rate_bps,
            "reject_rate_bps": self.reject_rate_bps,
            "unwind_rate_bps": self.unwind_rate_bps,
            "total_tokens": self.total_tokens,
            "token_budget": self.token_budget,
            "budget_exceeded": self.budget_exceeded,
            "total_cost_micro_usd": self.total_cost_micro_usd,
            "avg_latency_ms": self.avg_latency_ms,
            "total_unwind_cost_minor": self.total_unwind_cost_minor,
        }


def _rate_bps(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        return 0
    return (numerator * 10_000) // denominator


class AgentTelemetryLedger:
    """In-memory uniform per-agent fleet telemetry aggregator and envelope emitter."""

    def __init__(self, *, token_budgets: Mapping[str, int] | None = None) -> None:
        self._records: list[AgentTelemetryRecord] = []
        self._token_budgets: dict[str, int] = {}
        for agent_id, budget in (token_budgets or {}).items():
            self._token_budgets[str(agent_id)] = _require_non_bool_int("token_budget", budget, minimum=1)

    def record(
        self,
        *,
        agent_id: str,
        producer: str,
        tier: str,
        outcome: str,
        prompt_tokens: int,
        completion_tokens: int,
        cost_micro_usd: int,
        latency_ms: int,
        unwind_cost_minor: int = 0,
        occurred_at: str | None = None,
    ) -> AgentTelemetryRecord:
        ts = occurred_at or a_utc(datetime.now(timezone.utc))
        rec = AgentTelemetryRecord(
            agent_id=agent_id,
            producer=producer,
            tier=tier,
            outcome=outcome,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_micro_usd=cost_micro_usd,
            latency_ms=latency_ms,
            unwind_cost_minor=unwind_cost_minor,
            occurred_at=ts,
        )
        self._records.append(rec)
        return rec

    @property
    def records(self) -> tuple[AgentTelemetryRecord, ...]:
        return tuple(self._records)

    def summarize_fleet(self) -> list[AgentFleetSummary]:
        grouped: dict[tuple[str, str], list[AgentTelemetryRecord]] = defaultdict(list)
        for rec in self._records:
            grouped[(rec.agent_id, rec.producer)].append(rec)

        summaries: list[AgentFleetSummary] = []
        for (agent_id, producer), items in sorted(grouped.items()):
            total = len(items)
            accepted = sum(1 for r in items if r.outcome == "accepted")
            overridden = sum(1 for r in items if r.outcome == "overridden")
            rejected = sum(1 for r in items if r.outcome == "rejected")
            unwound = sum(1 for r in items if r.outcome == "unwound")
            auto_exec = sum(1 for r in items if r.outcome == "auto_executed")
            escalated = sum(1 for r in items if r.outcome == "escalated")
            total_tokens = sum(r.prompt_tokens + r.completion_tokens for r in items)
            total_cost = sum(r.cost_micro_usd for r in items)
            avg_latency = sum(r.latency_ms for r in items) // total
            total_unwind_cost = sum(r.unwind_cost_minor for r in items)
            budget = self._token_budgets.get(agent_id)
            budget_exceeded = budget is not None and total_tokens > budget

            summaries.append(
                AgentFleetSummary(
                    agent_id=agent_id,
                    producer=producer,
                    total_proposals=total,
                    accepted_count=accepted,
                    overridden_count=overridden,
                    rejected_count=rejected,
                    unwound_count=unwound,
                    auto_executed_count=auto_exec,
                    escalated_count=escalated,
                    accept_rate_bps=_rate_bps(accepted, total),
                    override_rate_bps=_rate_bps(overridden, total),
                    reject_rate_bps=_rate_bps(rejected, total),
                    unwind_rate_bps=_rate_bps(unwound, total),
                    total_tokens=total_tokens,
                    token_budget=budget,
                    budget_exceeded=budget_exceeded,
                    total_cost_micro_usd=total_cost,
                    avg_latency_ms=avg_latency,
                    total_unwind_cost_minor=total_unwind_cost,
                )
            )
        return summaries

    def to_event_envelopes(
        self,
        *,
        producer: str,
        stream: str = "agent-fleet",
        occurred_at: str | None = None,
    ) -> list[dict[str, Any]]:
        """Emit sealed float-free ``event-envelope/1`` records/alerts per agent."""
        ts = occurred_at or a_utc(datetime.now(timezone.utc))
        prod_slug = _slug(producer, "narvi")
        stream_slug = _slug(stream, "agent-fleet")
        raw_events: list[dict[str, Any]] = []

        for summary in self.summarize_fleet():
            is_alert = summary.budget_exceeded or summary.unwind_rate_bps > 0
            kind = "alert" if is_alert else "record"
            event_type = "agent.fleet.alert" if is_alert else "agent.fleet.telemetry"
            agent_slug = _slug(summary.agent_id, "agent")
            desc = (
                f"Agent {summary.agent_id}: {summary.total_proposals} proposals, "
                f"accept {summary.accept_rate_bps}bps, override {summary.override_rate_bps}bps, "
                f"unwind {summary.unwind_rate_bps}bps, tokens {summary.total_tokens}."
            )
            if summary.budget_exceeded:
                desc = f"Budget exceeded for {desc}"
            raw_events.append(
                {
                    "producer": prod_slug,
                    "stream": stream_slug,
                    "event_id": f"fleet:{agent_slug}:{summary.total_proposals}",
                    "event_type": event_type,
                    "kind": kind,
                    "actor": {"type": "system", "role": "agent-fleet-governor", "seal": None},
                    "objects": [{"type": "agent", "id": summary.agent_id}],
                    "summary": desc[:280],
                    "occurred_at": ts,
                    "recorded_at": ts,
                    "signature_ref": None,
                    "payload": summary.to_payload(),
                }
            )
        return sellar_flujo(raw_events)
