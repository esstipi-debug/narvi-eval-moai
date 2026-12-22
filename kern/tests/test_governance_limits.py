"""Tests for nosilo_core.governance_limits and its opt-in hooks across autonomy, edge_policy, and tool_gate."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

from nosilo_core import autonomy as core_autonomy
from nosilo_core import edge_policy, writeback
from nosilo_core.access import Capability
from nosilo_core.governance_limits import (
    BREAKER_NORMAL,
    BREAKER_SATURATED_PAUSE,
    BREAKER_THROTTLED_DIGEST,
    DEFAULT_MAX_LOCK_TTL_SECONDS,
    DeploymentLevel,
    DutyClass,
    InMemoryInterventionLockStore,
    InterventionLock,
    ShiftCapacityPolicy,
    ShiftLoadSnapshot,
    WorkflowDeploymentEnvelope,
    build_deployment_envelope_events,
    build_intervention_lock_events,
    build_shift_load_envelope,
    can_promote,
    demote_level,
    evaluate_duty_separation,
    evaluate_shift_load,
    format_lock_key,
    promote_level,
    reject_person_identifiers,
)
from nosilo_core.tool_gate import ExecutionContext, GateVerdict, PreToolGate, ToolPrecondition


def _load_mellon_envelope_validator():
    """Load public MIT event-envelope/1 reference verifier (never private cross-import)."""
    ref = Path(
        os.environ.get("NARVI_MELLON_CONTRACT_PATH")
        or (Path(__file__).resolve().parents[2] / "contracts" / "event-envelope" / "envelope.py")
    )
    if not ref.is_file():
        pytest.skip("Reference envelope.py not found on disk")
    spec = importlib.util.spec_from_file_location("mellon_envelope_ref_gov", ref)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# Module A: 5-Rung WorkflowDeploymentEnvelope
# ---------------------------------------------------------------------------


def test_deployment_envelope_rejects_illegal_construction() -> None:
    with pytest.raises(ValueError):
        WorkflowDeploymentEnvelope(
            workflow_id="replenishment",
            current_level=DeploymentLevel.L4_E2E_SUPERVISED,
            max_allowed_level=DeploymentLevel.L3_WORKFLOW_AUGMENT,
        )
    with pytest.raises(ValueError):
        WorkflowDeploymentEnvelope(
            workflow_id="replenishment",
            current_level=DeploymentLevel.L2_TASK_AUGMENT,
            max_allowed_level=DeploymentLevel.L5_E2E_EXCEPTIONS_ONLY,
            allow_l5=False,
        )
    with pytest.raises(TypeError):
        WorkflowDeploymentEnvelope(
            workflow_id="replenishment",
            current_level=DeploymentLevel.L2_TASK_AUGMENT,
            max_allowed_level=DeploymentLevel.L3_WORKFLOW_AUGMENT,
            consecutive_clean_cycles=True,  # type: ignore[arg-type]
        )


def test_deployment_envelope_asymmetric_promotion_and_demotion() -> None:
    env = WorkflowDeploymentEnvelope(
        workflow_id="replenishment",
        current_level=DeploymentLevel.L2_TASK_AUGMENT,
        max_allowed_level=DeploymentLevel.L4_E2E_SUPERVISED,
        min_clean_cycles_for_promotion=10,
        consecutive_clean_cycles=12,
        max_unwind_rate_bps=200,
    )

    ok_nosig, reason_nosig = can_promote(env, signed_approval_ref="")
    assert not ok_nosig and reason_nosig == "deployment_promotion_requires_signature"

    ok_unwind, reason_unwind = can_promote(
        env, signed_approval_ref="sig-exec-1", observed_unwind_rate_bps=250
    )
    assert not ok_unwind and reason_unwind == "deployment_unwind_rate_exceeded"

    promoted = promote_level(env, signed_approval_ref="sig-exec-1", observed_unwind_rate_bps=100)
    assert promoted.current_level == DeploymentLevel.L3_WORKFLOW_AUGMENT
    assert promoted.consecutive_clean_cycles == 0
    assert promoted.last_transition_ref == "sig-exec-1"

    # Cannot jump two steps or ascend without cycles
    with pytest.raises(ValueError):
        promote_level(promoted, signed_approval_ref="sig-exec-2")

    # Immediate multi-step demotion allowed on fault
    demoted = demote_level(
        promoted,
        target_level=DeploymentLevel.L1_NO_AI,
        reason_code="regression_detected",
    )
    assert demoted.current_level == DeploymentLevel.L1_NO_AI
    assert demoted.last_transition_ref == "regression_detected"


def test_autonomy_caps_t1_based_on_deployment_level() -> None:
    l0 = WorkflowDeploymentEnvelope(
        workflow_id="wf-1",
        current_level=DeploymentLevel.L0_UNMAPPED,
        max_allowed_level=DeploymentLevel.L3_WORKFLOW_AUGMENT,
    )
    d0 = core_autonomy.enforce_tier_policy(
        core_autonomy.TIER_T1,
        risk_tier=writeback.TIER_REVERSIBLE,
        summary="Update reorder point",
        action_label="set_reorder_point",
        target="erp",
        deployment_envelope=l0,
    )
    assert d0.status == core_autonomy.STATUS_REJECTED
    assert d0.requires_human_signature is True
    assert d0.reason_code == "deployment_level_blocks_write"

    l2 = WorkflowDeploymentEnvelope(
        workflow_id="wf-1",
        current_level=DeploymentLevel.L2_TASK_AUGMENT,
        max_allowed_level=DeploymentLevel.L4_E2E_SUPERVISED,
    )
    d2 = core_autonomy.enforce_tier_policy(
        core_autonomy.TIER_T1,
        risk_tier=writeback.TIER_REVERSIBLE,
        summary="Update reorder point",
        action_label="set_reorder_point",
        target="erp",
        deployment_envelope=l2,
    )
    assert d2.status == core_autonomy.STATUS_PENDING
    assert d2.tier == core_autonomy.TIER_T2
    assert d2.requires_human_signature is True
    assert d2.reason_code == "deployment_level_capped_to_t2"

    l5 = WorkflowDeploymentEnvelope(
        workflow_id="wf-1",
        current_level=DeploymentLevel.L5_E2E_EXCEPTIONS_ONLY,
        max_allowed_level=DeploymentLevel.L5_E2E_EXCEPTIONS_ONLY,
        allow_l5=True,
    )
    d5_rev = core_autonomy.enforce_tier_policy(
        core_autonomy.TIER_T1,
        risk_tier=writeback.TIER_REVERSIBLE,
        summary="Update reorder point",
        action_label="set_reorder_point",
        target="erp",
        deployment_envelope=l5,
    )
    assert d5_rev.status == core_autonomy.STATUS_AUTO_EXECUTED

    # Irreversible writes ALWAYS require human signature with 120s TTL even at L5
    d5_irrev = core_autonomy.enforce_tier_policy(
        core_autonomy.TIER_T1,
        risk_tier=writeback.TIER_IRREVERSIBLE,
        summary="Release PO",
        action_label="send_po",
        target="erp",
        deployment_envelope=l5,
    )
    assert d5_irrev.status == core_autonomy.STATUS_PENDING
    assert d5_irrev.requires_human_signature is True
    assert d5_irrev.ttl_seconds == 120.0


# ---------------------------------------------------------------------------
# Module B: ShiftReviewLoadBreaker (BetrVG §87 compliant)
# ---------------------------------------------------------------------------


def test_shift_load_rejects_personal_identifiers_fail_closed() -> None:
    for bad_key in ("operator_id", "approver_id", "user_id", "email", "nombre"):
        with pytest.raises(ValueError, match="BetrVG §87"):
            ShiftLoadSnapshot(
                workflow_class="replenishment",
                shift_id="shift-a",
                pending_t2_count=5,
                reviews_last_hour=3,
                expired_count_in_window=0,
                total_decided_or_expired_in_window=10,
                after_hours_count_in_window=0,
                total_events_in_window=10,
                observed_at_utc="2026-12-13T12:00:00Z",
                metadata={"nested": {bad_key: "alice"}},
            )
    with pytest.raises(ValueError):
        reject_person_identifiers([{"usuario_resolutor": "bob"}])


def test_shift_load_breaker_transitions_and_autonomy_routing_d2_a() -> None:
    policy = ShiftCapacityPolicy(
        workflow_class="replenishment",
        shift_id="shift-a",
        max_pending_t2_per_shift=20,
        max_reviews_per_hour=30,
        max_ttl_expiry_rate_bps=2000,
        max_after_hours_share_bps=1000,
        materiality_floor_minor=100_000,
    )

    normal = evaluate_shift_load(
        policy,
        ShiftLoadSnapshot(
            workflow_class="replenishment",
            shift_id="shift-a",
            pending_t2_count=10,
            reviews_last_hour=15,
            expired_count_in_window=1,
            total_decided_or_expired_in_window=10,
            after_hours_count_in_window=1,
            total_events_in_window=20,
            observed_at_utc="2026-12-13T12:00:00Z",
        ),
    )
    assert normal.state == BREAKER_NORMAL
    assert normal.trigger_reasons == ()

    throttled = evaluate_shift_load(
        policy,
        ShiftLoadSnapshot(
            workflow_class="replenishment",
            shift_id="shift-a",
            pending_t2_count=22,
            reviews_last_hour=20,
            expired_count_in_window=2,
            total_decided_or_expired_in_window=10,
            after_hours_count_in_window=1,
            total_events_in_window=20,
            observed_at_utc="2026-12-13T13:00:00Z",
        ),
    )
    assert throttled.state == BREAKER_THROTTLED_DIGEST
    assert "pending_t2_above_budget" in throttled.trigger_reasons

    # Low materiality reversible goes to DEFERRED_DIGEST (never auto-executed)
    dec_low = core_autonomy.enforce_tier_policy(
        core_autonomy.TIER_T2,
        risk_tier=writeback.TIER_REVERSIBLE,
        summary="Minor safety stock trim",
        action_label="set_safety_stock",
        target="erp",
        shift_load=throttled,
        exposure_minor=50_000,
    )
    assert dec_low.status == core_autonomy.STATUS_DEFERRED_DIGEST
    assert dec_low.requires_human_signature is True
    assert dec_low.reason_code == "shift_load_deferred_digest"

    # Unknown or >= floor exposure MUST NOT enter digest (fail-closed priority lane)
    dec_unknown = core_autonomy.enforce_tier_policy(
        core_autonomy.TIER_T2,
        risk_tier=writeback.TIER_REVERSIBLE,
        summary="Unknown exposure edit",
        action_label="set_safety_stock",
        target="erp",
        shift_load=throttled,
        exposure_minor=None,
    )
    assert dec_unknown.status == core_autonomy.STATUS_PENDING
    assert dec_unknown.reason_code == "shift_load_priority_lane"

    # Irreversible MUST NEVER enter digest under throttled
    dec_irrev_throt = core_autonomy.enforce_tier_policy(
        core_autonomy.TIER_T2,
        risk_tier=writeback.TIER_IRREVERSIBLE,
        summary="Small PO release",
        action_label="send_po",
        target="erp",
        shift_load=throttled,
        exposure_minor=1_000,
    )
    assert dec_irrev_throt.status == core_autonomy.STATUS_PENDING
    assert dec_irrev_throt.ttl_seconds == 120.0
    assert dec_irrev_throt.reason_code == "shift_load_priority_lane"

    # Saturated pause (>=150% queue = 30)
    saturated = evaluate_shift_load(
        policy,
        ShiftLoadSnapshot(
            workflow_class="replenishment",
            shift_id="shift-a",
            pending_t2_count=30,
            reviews_last_hour=35,
            expired_count_in_window=6,
            total_decided_or_expired_in_window=10,
            after_hours_count_in_window=4,
            total_events_in_window=20,
            observed_at_utc="2026-12-13T14:00:00Z",
        ),
    )
    assert saturated.state == BREAKER_SATURATED_PAUSE

    # D2 = A: irreversible stays in priority T2 lane with 120s TTL even during SATURATED_PAUSE
    dec_irrev_sat = core_autonomy.enforce_tier_policy(
        core_autonomy.TIER_T2,
        risk_tier=writeback.TIER_IRREVERSIBLE,
        summary="Urgent stockout PO",
        action_label="send_po",
        target="erp",
        shift_load=saturated,
        exposure_minor=500_000,
    )
    assert dec_irrev_sat.status == core_autonomy.STATUS_PENDING
    assert dec_irrev_sat.ttl_seconds == 120.0
    assert dec_irrev_sat.reason_code == "shift_load_priority_lane"

    # High materiality reversible escalates to T3 under SATURATED_PAUSE
    dec_rev_sat = core_autonomy.enforce_tier_policy(
        core_autonomy.TIER_T2,
        risk_tier=writeback.TIER_REVERSIBLE,
        summary="Large parameter change",
        action_label="set_reorder_point",
        target="erp",
        shift_load=saturated,
        exposure_minor=250_000,
    )
    assert dec_rev_sat.status == core_autonomy.STATUS_ESCALATED
    assert dec_rev_sat.escalated is True
    assert dec_rev_sat.reason_code == "shift_load_saturated_escalated"


# ---------------------------------------------------------------------------
# Module C: EXPLOIT/RUN/SHAPE/ASSURE Duty Separation & InterventionLock
# ---------------------------------------------------------------------------


def test_duty_separation_blocks_run_assure_shape_and_self_assurance() -> None:
    assert evaluate_duty_separation(DutyClass.RUN, DutyClass.ASSURE) == "duty_conflict_run_cannot_assure"
    assert evaluate_duty_separation("run", "shape") == "duty_conflict_run_cannot_shape"
    assert (
        evaluate_duty_separation(
            DutyClass.ASSURE,
            DutyClass.ASSURE,
            actor_seal="a" * 64,
            producer_seal="a" * 64,
        )
        == "duty_conflict_self_assurance"
    )
    assert evaluate_duty_separation("invalid", DutyClass.ASSURE) == "duty_unknown_fail_closed"
    assert evaluate_duty_separation(DutyClass.ASSURE, DutyClass.RUN) is None
    assert evaluate_duty_separation(DutyClass.SHAPE, DutyClass.ASSURE, actor_seal="a" * 64, producer_seal="b" * 64) is None


def test_intervention_lock_ttl_store_and_fail_closed_clock() -> None:
    assert DEFAULT_MAX_LOCK_TTL_SECONDS == 259_200

    # Reject RUN/EXPLOIT acquiring lock
    with pytest.raises(ValueError):
        InterventionLock(
            lock_id="lk-1",
            target="erp",
            entity_id="SKU-1",
            field="reorder_point",
            locked_by_role="shift-lead",
            duty_class=DutyClass.RUN,
            reason_code="manual_override",
            created_at_epoch=1000,
            expires_at_epoch=5000,
            signature_ref="sig-1",
        )

    # Reject TTL > 72h (259,200s)
    with pytest.raises(ValueError):
        InterventionLock(
            lock_id="lk-1",
            target="erp",
            entity_id="SKU-1",
            field="reorder_point",
            locked_by_role="shift-lead",
            duty_class=DutyClass.ASSURE,
            reason_code="manual_override",
            created_at_epoch=1000,
            expires_at_epoch=1000 + DEFAULT_MAX_LOCK_TTL_SECONDS + 1,
            signature_ref="sig-1",
        )

    lock = InterventionLock(
        lock_id="lk-1",
        target="erp",
        entity_id="SKU-1",
        field="reorder_point",
        locked_by_role="shift-lead",
        duty_class=DutyClass.ASSURE,
        reason_code="floor_stock_discrepancy",
        created_at_epoch=1000,
        expires_at_epoch=4600,
        signature_ref="sig-human-1",
    )
    assert lock.is_active(None) is True  # fail-closed without clock
    assert lock.is_active(2000) is True
    assert lock.is_active(4600) is False

    store = InMemoryInterventionLockStore()
    store.acquire(lock)
    assert len(store.active_locks(target="erp", entity_id="SKU-1", field="reorder_point", now_epoch=2000)) == 1
    assert format_lock_key("erp", "SKU-1", "reorder_point") in store.lock_keys(now_epoch=2000)

    # RUN cannot release lock
    with pytest.raises(ValueError):
        store.release("lk-1", released_by_duty=DutyClass.RUN, reason="done", signature_ref="sig-2", now_epoch=2500)

    # ASSURE can release with reason + signature
    store.release(
        "lk-1",
        released_by_duty=DutyClass.ASSURE,
        reason="physical_count_confirmed",
        signature_ref="sig-human-2",
        now_epoch=2500,
    )
    assert store.active_locks(target="erp", entity_id="SKU-1", field="reorder_point", now_epoch=2600) == ()


def test_edge_policy_pretool_gate_and_autonomy_honor_intervention_lock_and_preserve_charter() -> None:
    charter = edge_policy.Charter("C1", "exec.a", 1, 5000.0, frozenset({"reorder_point"}))
    canonical_before = charter.canonical_body()
    pol = edge_policy.EdgePolicy(
        charter,
        {"reorder_point": edge_policy.Envelope("reorder_point", "ops.lead", 1, 0.0, max_pct_change=0.30, max_loss=2000.0)},
    )
    store = writeback.InMemoryStore({"SKU-1": {"reorder_point": 100}})
    cs = writeback.stage(
        store,
        "erp",
        {"SKU-1": {"reorder_point": 110}},
        risk_tier=writeback.TIER_REVERSIBLE,
        idempotency_key="lock-test-1",
    )

    lock = InterventionLock(
        lock_id="lk-erp-1",
        target="erp",
        entity_id="SKU-1",
        field="*",
        locked_by_role="shift-lead",
        duty_class=DutyClass.ASSURE,
        reason_code="human_correction",
        created_at_epoch=1000,
        expires_at_epoch=5000,
        signature_ref="sig-lock-1",
    )

    # Active lock blocks straight-through in edge_policy (even with wildcard field and without clock)
    v_locked = edge_policy.evaluate(cs, pol, exposure=100.0, now=2000.0, intervention_locks=[lock])
    assert v_locked.straight_through is False
    assert any("INTERVENTION_LOCK_ACTIVE" in b for b in v_locked.breaches)

    v_no_clock = edge_policy.evaluate(cs, pol, exposure=100.0, now=None, intervention_locks=[lock])
    assert v_no_clock.straight_through is False

    # Expired lock permits straight-through
    v_expired = edge_policy.evaluate(cs, pol, exposure=100.0, now=6000.0, intervention_locks=[lock])
    assert v_expired.straight_through is True
    assert charter.canonical_body() == canonical_before

    # PreToolGate checks DutyClass separation and wildcard active_lock_keys without widening capability
    gate = PreToolGate(
        [
            ToolPrecondition(
                tool_key="audit_ai_outputs",
                required_actions=frozenset({"audit"}),
                duty_class=DutyClass.ASSURE.value,
            ),
            ToolPrecondition(
                tool_key="erp_write",
                required_actions=frozenset({"write"}),
                duty_class=DutyClass.RUN.value,
            ),
        ]
    )
    cap = Capability(tenant="t1", actions=frozenset({"audit", "write"}))
    ctx_run = ExecutionContext(
        tenant="t1",
        capability=cap,
        actor_duty=DutyClass.RUN.value,
        active_lock_keys=frozenset({lock.lock_key()}),
    )
    dec_duty = gate.evaluate("audit_ai_outputs", ctx_run)
    assert dec_duty.verdict is GateVerdict.FORBIDDEN
    assert dec_duty.reason_code == "duty_conflict_run_cannot_assure"

    dec_locked_tool = gate.evaluate("erp_write", ctx_run, target_lock_key="erp:SKU-1:reorder_point")
    assert dec_locked_tool.verdict is GateVerdict.FORBIDDEN
    assert dec_locked_tool.reason_code == "human_intervention_lock_active"

    # enforce_tier_policy blocks T1 overwrite against active lock
    dec_auto = core_autonomy.enforce_tier_policy(
        core_autonomy.TIER_T1,
        risk_tier=writeback.TIER_REVERSIBLE,
        summary="Auto update SKU-1",
        action_label="set_reorder_point",
        target="erp",
        record_id="SKU-1",
        payload={"entity_id": "SKU-1", "field": "reorder_point"},
        active_intervention_lock=lock,
        now_epoch=2000,
    )
    assert dec_auto.status == core_autonomy.STATUS_REJECTED
    assert dec_auto.reason_code == "human_intervention_lock_active"
    assert dec_auto.requires_human_signature is True


# ---------------------------------------------------------------------------
# Cross-Contract Public Verifier Parity (Mellon MIT event-envelope/1)
# ---------------------------------------------------------------------------


def test_governance_limits_envelopes_pass_mellon_reference_verifier() -> None:
    mellon_env = _load_mellon_envelope_validator()

    dep_stream = build_deployment_envelope_events(
        [
            {
                "action": "capped",
                "workflow_id": "replenishment",
                "level": 2,
                "max_allowed_level": 4,
                "reason_code": "deployment_level_capped_to_t2",
            },
            {
                "action": "promoted",
                "workflow_id": "replenishment",
                "level": 3,
                "max_allowed_level": 4,
                "reason_code": "clean_cycles_verified",
                "signature_ref": "sig-exec-01",
                "actor_role": "ops-director",
                "actor_seal": "director-secret-token",
            },
            {
                "action": "demoted",
                "workflow_id": "replenishment",
                "level": 1,
                "max_allowed_level": 4,
                "reason_code": "unwind_spike",
            },
        ],
        occurred_at="2026-12-13T12:00:00Z",
    )
    assert mellon_env.verify_stream(dep_stream) == []

    policy = ShiftCapacityPolicy(
        workflow_class="replenishment",
        shift_id="shift-a",
        max_pending_t2_per_shift=10,
        max_reviews_per_hour=20,
        materiality_floor_minor=50_000,
    )
    snap = ShiftLoadSnapshot(
        workflow_class="replenishment",
        shift_id="shift-a",
        pending_t2_count=16,
        reviews_last_hour=25,
        expired_count_in_window=6,
        total_decided_or_expired_in_window=10,
        after_hours_count_in_window=3,
        total_events_in_window=10,
        observed_at_utc="2026-12-13T12:05:00Z",
    )
    assessment = evaluate_shift_load(policy, snap)
    shift_ev = build_shift_load_envelope(assessment)
    assert mellon_env.verify_stream([shift_ev]) == []

    lock = InterventionLock(
        lock_id="lk-900",
        target="erp",
        entity_id="SKU-900",
        field="safety_stock",
        locked_by_role="shift-lead",
        locked_by_seal="b" * 64,
        duty_class=DutyClass.ASSURE,
        reason_code="manual_adjustment",
        created_at_epoch=1765627200,
        expires_at_epoch=1765630800,
        signature_ref="sig-lock-900",
    )
    lock_stream = build_intervention_lock_events(
        [
            {"action": "acquired", "lock": lock, "occurred_at_epoch": 1765627200},
            {"action": "blocked_overwrite", "lock": lock, "occurred_at_epoch": 1765627300},
            {"action": "released", "lock": lock, "occurred_at_epoch": 1765627400, "signature_ref": "sig-rel-900"},
        ]
    )
    assert mellon_env.verify_stream(lock_stream) == []
