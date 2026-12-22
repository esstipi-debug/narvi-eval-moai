"""Chaos & hardening regressions for Block 4A (freshness, writeback evidence/leases, lag, telemetry)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from nosilo_core import autonomy, governance_limits, writeback
from src.trunk import CanonicalWorldState, load_level0_from_rows


def test_world_state_freshness_respects_delta_age_plus_sync_skew() -> None:
    sales = [{"sku": "SKU-1", "qty": 10, "unit_price": 100, "unit_cost": 50}]
    stock = [{"sku": "SKU-1", "on_hand": 20}]
    base_state = load_level0_from_rows(sales_rows=sales, stock_rows=stock)
    assert isinstance(base_state, CanonicalWorldState)

    missing_obs = base_state.assess_freshness(max_age_hours=24.0)
    assert missing_obs.status == "CLOCK_SKEW_OR_MISSING_OBSERVATION"
    assert missing_obs.evaluable is False

    obs_utc = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    state = load_level0_from_rows(
        sales_rows=sales,
        stock_rows=stock,
        observed_at_utc=obs_utc,
        max_age_hours=4.0,
        sync_skew_hours=0.5,
    )
    # Preserves canonical fingerprint invariance when compared against untimed build only if identical payload
    assert state.canonical_fingerprint() == base_state.canonical_fingerprint()

    fresh = state.assess_freshness(reference_utc=obs_utc + timedelta(hours=3.25))
    assert fresh.status == "FRESH"
    assert fresh.evaluable is True

    # Delta_age = 3.75 <= 4.0 alone, but Delta_age + sync_skew = 4.25 > 4.0 -> STALE_NOT_EVALUABLE
    stale_due_to_skew = state.assess_freshness(reference_utc=obs_utc + timedelta(hours=3.75))
    assert stale_due_to_skew.status == "STALE_NOT_EVALUABLE"
    assert stale_due_to_skew.evaluable is False

    naive_state = load_level0_from_rows(
        sales_rows=sales,
        stock_rows=stock,
        observed_at_utc=datetime(2026, 12, 14, 10, 0),
        max_age_hours=4.0,
    )
    naive_res = naive_state.assess_freshness(reference_utc=obs_utc)
    assert naive_res.status == "CLOCK_SKEW_OR_MISSING_OBSERVATION"
    assert naive_res.evaluable is False


def test_reconcile_ambiguous_requires_typed_evidence_and_handles_present_confirmed() -> None:
    store = writeback.InMemoryStore({"SKU-1": {"price": 10}})
    cs = writeback.stage(
        store,
        "erp",
        {"SKU-1": {"price": 25}},
        risk_tier=writeback.TIER_REVERSIBLE,
        idempotency_key="k-rec-1",
    )
    token = store.claim_fenced("k-rec-1", now=100.0)
    assert token is not None

    with pytest.raises(writeback.WritebackRefused) as no_ev_exc:
        writeback.reconcile_ambiguous(store, cs, now=100.0, auto_apply_reversible=True)
    assert no_ev_exc.value.reason_code == writeback.REASON_MISSING_RECONCILIATION_EVIDENCE
    assert store.read("SKU-1")["price"] == 10

    wrong_key_ev = writeback.ReconciliationEvidence(
        idempotency_key="other-key",
        probe_source="erp:probe",
        observed_at_epoch=100.0,
        upstream_state="ABSENT_CONFIRMED",
    )
    with pytest.raises(writeback.WritebackRefused) as bad_key_exc:
        writeback.reconcile_ambiguous(
            store,
            cs,
            now=100.0,
            auto_apply_reversible=True,
            reconciliation_evidence=wrong_key_ev,
        )
    assert bad_key_exc.value.reason_code == writeback.REASON_MISSING_RECONCILIATION_EVIDENCE

    present_ev = writeback.ReconciliationEvidence(
        idempotency_key="k-rec-1",
        probe_source="erp:probe",
        observed_at_epoch=101.0,
        upstream_state="PRESENT_CONFIRMED",
        probe_digest="abc123",
    )
    skipped = writeback.reconcile_ambiguous(
        store,
        cs,
        now=101.0,
        auto_apply_reversible=True,
        reconciliation_evidence=present_ev,
    )
    assert skipped == writeback.ApplyResult(applied=False, idempotent_skip=True, audit_id="k-rec-1")
    assert store.read("SKU-1")["price"] == 10

    absent_ev = writeback.ReconciliationEvidence(
        idempotency_key="k-rec-1",
        probe_source="erp:probe",
        observed_at_epoch=102.0,
        upstream_state="ABSENT_CONFIRMED",
    )
    applied = writeback.reconcile_ambiguous(
        store,
        cs,
        now=102.0,
        auto_apply_reversible=True,
        reconciliation_evidence=absent_ev,
    )
    assert applied == writeback.ApplyResult(applied=True, idempotent_skip=False, audit_id="k-rec-1")
    assert store.read("SKU-1")["price"] == 25


def test_reconcile_ambiguous_monotonic_lease_and_stalled_monitor() -> None:
    store = writeback.InMemoryStore({"SKU-1": {"price": 10}})
    cs = writeback.stage(
        store,
        "erp",
        {"SKU-1": {"price": 25}},
        risk_tier=writeback.TIER_REVERSIBLE,
        idempotency_key="k-lease-1",
    )
    assert store.claim_fenced("k-lease-1", now=100.0) is not None
    ev = writeback.ReconciliationEvidence(
        idempotency_key="k-lease-1",
        probe_source="erp:probe",
        observed_at_epoch=100.0,
        upstream_state="ABSENT_CONFIRMED",
    )
    lease = writeback.MonotonicLeaseWindow(
        lease_ttl_seconds=30.0,
        eps_sync_seconds=2.0,
        max_observation_stall_seconds=10.0,
        started_monotonic_ns=1_000_000_000,
    )
    # Observation stalled: 9s elapsed + 2s skew = 11s > 10s
    with pytest.raises(writeback.WritebackRefused) as stall_exc:
        writeback.reconcile_ambiguous(
            store,
            cs,
            now=109.0,
            auto_apply_reversible=True,
            reconciliation_evidence=ev,
            lease_window=lease,
            now_monotonic_ns=10_000_000_000,
        )
    assert stall_exc.value.reason_code == writeback.REASON_STALLED_MONITOR_OR_CLOCK_SKEW

    # Heartbeat refreshes observation window; total elapsed 12s + 2s skew <= 30s -> succeeds
    lease.record_observation(monotonic_ns=9_000_000_000)
    res = writeback.reconcile_ambiguous(
        store,
        cs,
        now=112.0,
        auto_apply_reversible=True,
        reconciliation_evidence=ev,
        lease_window=lease,
        now_monotonic_ns=13_000_000_000,
    )
    assert res.applied is True


def test_workflow_deployment_envelope_staging_lag_and_autonomy_dual_tier_telemetry() -> None:
    env = governance_limits.WorkflowDeploymentEnvelope(
        workflow_id="wf-replenish",
        current_level=governance_limits.DeploymentLevel.L1_NO_AI,
        max_allowed_level=governance_limits.DeploymentLevel.L3_WORKFLOW_AUGMENT,
        min_clean_cycles_for_promotion=5,
        consecutive_clean_cycles=5,
        min_staging_lag_seconds=86_400,
        last_promotion_epoch=1_000_000,
    )
    ok_early, reason_early = governance_limits.can_promote(
        env,
        signed_approval_ref="CISO-SIG-1",
        now_epoch=1_050_000,
    )
    assert ok_early is False
    assert reason_early == "deployment_staging_lag_not_elapsed"

    with pytest.raises(ValueError, match="deployment_staging_lag_not_elapsed"):
        governance_limits.promote_level(
            env,
            signed_approval_ref="CISO-SIG-1",
            now_epoch=1_050_000,
        )

    promoted = governance_limits.promote_level(
        env,
        signed_approval_ref="CISO-SIG-1",
        now_epoch=1_086_400,
    )
    assert promoted.current_level == governance_limits.DeploymentLevel.L2_TASK_AUGMENT
    assert promoted.last_promotion_epoch == 1_086_400

    downgraded = autonomy.enforce_tier_policy(
        autonomy.TIER_T1,
        risk_tier=writeback.TIER_IRREVERSIBLE,
        summary="Send PO to supplier",
        action_label="send_po",
        target="odoo.purchase.order",
    )
    assert downgraded.proposed_tier == autonomy.TIER_T1
    assert downgraded.applied_tier == autonomy.TIER_T2
    assert downgraded.reason_code == "t1_irreversible_downgraded_to_t2"

    # Deployment envelope at L1_NO_AI blocks external write completely (applied_tier=None)
    blocked_l1 = autonomy.enforce_tier_policy(
        autonomy.TIER_T1,
        risk_tier=writeback.TIER_REVERSIBLE,
        summary="Update safety stock",
        action_label="update_ss",
        target="odoo.orderpoint",
        deployment_envelope=env,
    )
    assert blocked_l1.proposed_tier == autonomy.TIER_T1
    assert blocked_l1.applied_tier is None
    assert blocked_l1.status == autonomy.STATUS_REJECTED

    # Promoted L2_TASK_AUGMENT envelope caps T1 reversible -> T2 applied_tier
    capped = autonomy.enforce_tier_policy(
        autonomy.TIER_T1,
        risk_tier=writeback.TIER_REVERSIBLE,
        summary="Update safety stock",
        action_label="update_ss",
        target="odoo.orderpoint",
        deployment_envelope=promoted,
    )
    assert capped.proposed_tier == autonomy.TIER_T1
    assert capped.applied_tier == autonomy.TIER_T2
    assert capped.tier == autonomy.TIER_T2

    canary_blocked = autonomy.enforce_tier_policy(
        autonomy.TIER_T1,
        risk_tier=writeback.TIER_REVERSIBLE,
        summary="Update safety stock",
        action_label="update_ss",
        target="odoo.orderpoint",
        canary=True,
    )
    assert canary_blocked.proposed_tier == autonomy.TIER_T1
    assert canary_blocked.applied_tier is None
    assert canary_blocked.status == autonomy.STATUS_REJECTED
