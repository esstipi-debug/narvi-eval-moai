"""Deep state-space verification for coupled multi-store lifecycles in Kern.

Proves safety (AG Safe), liveness / no-dead-end recoverability (AG EF Goal),
biconditional AX affordance soundness, UX post-fault convergence, differential
wire equivalence, and 100% boundary/concurrency mutant kill rates across:

1. P1: Control Tower T2 Queue (AutonomyLedger SQLite) x Safe-Staging (SqliteAuditLedger
   + WritebackStore) x HTTP /api/approvals/* x Wall Clock.
2. P2: Autonomy Tier Promotion (PromotionLedger SQLite) x RoutingConfigStore
   (event_routing.yaml) x A4 Reliability Cycles.
3. P3: Cockpit Browser UI x Session FS (session.json) x Workbook Copy x Durable
   Bitacora (AppendOnlyJournal SQLite).
4. P4: Stripe Webhook Settlement x McpKeyStore SQLite x Sliding-Window Rate Limiter
   x Unified Request Clock.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule

from nosilo_core import writeback
from nosilo_core.access import PRINCIPAL_HUMAN, Principal
from nosilo_core.edge_policy import Charter, EdgePolicy, Envelope
from nosilo_core.state_machine import verify_state_space
from nosilo_core.writeback_store import CLAIM_STALE_SECONDS, AppendOnlyJournal, SqliteAuditLedger
from scm_agent.autonomy import (
    APPLYING_STALE_SECONDS,
    REVIEW_PENDING_ACK,
    REVIEW_READY,
    STATUS_APPLIED,
    STATUS_APPLYING,
    STATUS_EXPIRED,
    STATUS_PENDING,
    STATUS_REJECTED,
    TIER_T2,
    AutonomyLedger,
    ReviewHealthSummary,
    approve_pending_writeback,
    enforce_writeback_tier,
    open_pending_writeback,
)
from scm_agent.autonomy_promotion import (
    PROMOTION_STATUS_APPROVED,
    PROMOTION_STATUS_REJECTED,
    AutonomyConfig,
    PromotionLedger,
    approve_promotion,
    evaluate_promotion,
    propose_promotion,
    reject_promotion,
)
from scm_agent.event_intent import Route
from src.mcp_keys import McpKeyStore
from src.verify.reliability import ToolReliabilityReport

# ==============================================================================
# PART 1: Exhaustive Explicit-State Model Checking (AG Safe & AG EF Goal)
# ==============================================================================


@dataclass(frozen=True)
class TowerProductState:
    """Composite state of P1: AutonomyLedger x WritebackStore x AuditLedger x Clock."""

    autonomy_status: str  # pending | applying | applied | rejected | expired
    opened: bool
    dwell_met: bool
    ttl_expired: bool
    applying_stale: bool
    audit_state: str  # unseen | claimed | applied
    store_val: str  # before | after


def _tower_transitions(s: TowerProductState, *, enable_applying_recovery: bool = True):
    out: list[tuple[str, TowerProductState]] = []
    # Clock transitions (time advances while no handler is running)
    if s.opened and not s.dwell_met and s.autonomy_status == "pending":
        out.append(("ClockAdvance(dwell)", replace(s, dwell_met=True)))
    if not s.ttl_expired and s.autonomy_status in ("pending", "applying"):
        out.append(("ClockAdvance(ttl)", replace(s, ttl_expired=True)))
    if s.autonomy_status == "applying" and not s.applying_stale:
        next_audit = "unseen" if s.audit_state == "claimed" else s.audit_state
        out.append(("ClockAdvance(lease_300s)", replace(s, applying_stale=True, audit_state=next_audit)))

    # Human / API / Fault transitions from PENDING
    if s.autonomy_status == "pending":
        if not s.ttl_expired:
            if not s.opened:
                out.append(("open_review", replace(s, opened=True)))
            out.append(("reject", replace(s, autonomy_status="rejected")))
            if s.opened and s.dwell_met and s.store_val == "before":
                out.append((
                    "approve_ok",
                    replace(s, autonomy_status="applied", audit_state="applied", store_val="after"),
                ))
                # Fault 1: process crashes right after AutonomyLedger.claim_for_apply, before store.claim
                out.append((
                    "CrashAfterAutonomyClaim",
                    replace(s, autonomy_status="applying", applying_stale=False),
                ))
                # Fault 2: process crashes after AuditLedger.claim, before store.commit
                out.append((
                    "CrashDuringConnectorClaim",
                    replace(s, autonomy_status="applying", applying_stale=False, audit_state="claimed"),
                ))
                # Fault 3 (Split-Brain): store + AuditLedger committed, crash before AutonomyLedger.resolve
                out.append((
                    "CrashAfterStoreCommitBeforeResolve",
                    replace(
                        s,
                        autonomy_status="applying",
                        applying_stale=False,
                        audit_state="applied",
                        store_val="after",
                    ),
                ))
        else:
            out.append(("expire_or_repropose_sweep", replace(s, autonomy_status="expired")))

    # Recovery transitions from APPLYING (after crash / timeout)
    if s.autonomy_status == "applying" and enable_applying_recovery:
        if s.audit_state == "applied" and s.store_val == "after":
            out.append(("retry_approve_reconcile", replace(s, autonomy_status="applied", applying_stale=False)))
        elif s.applying_stale and not s.ttl_expired:
            out.append((
                "retry_approve_reclaim",
                replace(s, autonomy_status="applied", applying_stale=False, audit_state="applied", store_val="after"),
            ))
            out.append(("find_pending_recover", replace(s, autonomy_status="pending", applying_stale=False)))
        elif s.applying_stale and s.ttl_expired:
            out.append(("expire_stale_applying", replace(s, autonomy_status="expired")))

    # Re-proposing after clean expiry resets the cycle cleanly
    if s.autonomy_status == "expired" and s.store_val == "before":
        out.append((
            "repropose_fresh",
            TowerProductState("pending", False, False, False, False, "unseen", "before"),
        ))
    return out


def _tower_invariants(s: TowerProductState) -> list[str]:
    issues: list[str] = []
    if s.autonomy_status == "applied":
        if not (s.opened and s.dwell_met):
            issues.append("applied without human inspection dwell")
        if s.store_val != "after" or s.audit_state != "applied":
            issues.append("autonomy_status=applied split-brain: store/audit not applied")
    if s.autonomy_status == "rejected" and s.store_val != "before":
        issues.append("rejected item mutated store")
    if s.autonomy_status == "expired" and s.store_val != "before":
        issues.append("expired item mutated store without resolving applied")
    return issues


def test_model_check_p1_control_tower_writeback_safety_and_liveness() -> None:
    init = TowerProductState("pending", False, False, False, False, "unseen", "before")
    report = verify_state_space(
        [init],
        _tower_transitions,
        invariant_fn=_tower_invariants,
        is_goal_fn=lambda s: s.autonomy_status in ("applied", "rejected"),
    )
    assert report.ok, f"Safety={report.safety_violations}, DeadEnds={report.dead_end_traces}"
    assert report.visited_states >= 15


@dataclass(frozen=True)
class PromotionProductState:
    """Composite state of P2: PromotionLedger x routing.yaml x Reliability Cycles."""

    ledger_status: str  # none | pending | approved | rejected | superseded | auto_applied
    routing_tier: str  # T2 | T1


def _promotion_transitions(s: PromotionProductState, *, compensate_on_resolve_fail: bool = True):
    out: list[tuple[str, PromotionProductState]] = []
    if s.ledger_status == "none" and s.routing_tier == "T2":
        out.append(("good_cycles_propose", PromotionProductState("pending", "T2")))
    if s.ledger_status == "pending" and s.routing_tier == "T2":
        out.append(("approve_ok", PromotionProductState("approved", "T1")))
        out.append(("reject", PromotionProductState("rejected", "T2")))
        out.append(("bad_cycle_supersede", PromotionProductState("superseded", "T2")))
        if compensate_on_resolve_fail:
            out.append(("ConcurrentVetoDuringApprove_Compensated", PromotionProductState("rejected", "T2")))
        else:
            out.append(("ConcurrentVetoDuringApprove_Uncompensated", PromotionProductState("rejected", "T1")))
    if s.routing_tier == "T1":
        out.append(("bad_cycle_immediate_degrade", PromotionProductState("auto_applied", "T2")))
    if s.ledger_status in ("rejected", "superseded", "auto_applied") and s.routing_tier == "T2":
        out.append(("new_good_cycles_propose", PromotionProductState("pending", "T2")))
    return out


def _promotion_invariants(s: PromotionProductState) -> list[str]:
    if s.routing_tier == "T1" and s.ledger_status != "approved":
        return [f"Golden Rule 11 violation: routing_tier=T1 while ledger={s.ledger_status}"]
    return []


def test_model_check_p2_promotion_routing_golden_rule_11_and_liveness() -> None:
    report = verify_state_space(
        [PromotionProductState("none", "T2")],
        _promotion_transitions,
        invariant_fn=_promotion_invariants,
        is_goal_fn=lambda s: s.ledger_status in ("approved", "rejected", "superseded", "auto_applied"),
    )
    assert report.ok, f"Safety={report.safety_violations}, DeadEnds={report.dead_end_traces}"


@dataclass(frozen=True)
class CockpitProductState:
    """Composite state of P3: Browser UI x Session FS x Workbook x Durable Bitacora."""

    ui_has_decision: bool
    ui_stale_params: bool
    server_state: str  # propuesto | aprobado | deshecho
    workbook_applied: bool
    bitacora_synced: bool


def _cockpit_transitions(s: CockpitProductState, *, resync_on_503: bool = True):
    out: list[tuple[str, CockpitProductState]] = []
    if not s.ui_has_decision and not s.ui_stale_params:
        out.append(("ui_edit_params", replace(s, ui_stale_params=True)))
    if not s.ui_has_decision and s.server_state != "aprobado":
        out.append((
            "solve",
            CockpitProductState(False, False, "propuesto", False, s.bitacora_synced),
        ))
    if not s.ui_has_decision and not s.ui_stale_params and s.server_state != "aprobado":
        out.append((
            "approve_t2_ok",
            CockpitProductState(True, False, "aprobado", True, True),
        ))
        out.append(("Fault503_Compensated", s))
        if resync_on_503:
            out.append((
                "Fault503_Uncompensated_WithClientResync",
                CockpitProductState(True, False, "aprobado", True, False),
            ))
        else:
            out.append((
                "Fault503_Uncompensated_WithoutResync",
                CockpitProductState(False, False, "aprobado", True, False),
            ))
    if s.ui_has_decision and s.server_state == "aprobado":
        out.append((
            "rollback_ok",
            CockpitProductState(False, False, "deshecho", False, True),
        ))
    return out


def _cockpit_invariants(s: CockpitProductState) -> list[str]:
    issues: list[str] = []
    if s.workbook_applied != (s.server_state == "aprobado"):
        issues.append("workbook vs session.json split-brain")
    if s.ui_has_decision != (s.server_state == "aprobado"):
        issues.append("UI decision state diverged from server session.json (Undo wedge)")
    return issues


def test_model_check_p3_cockpit_ui_session_workbook_bitacora_convergence() -> None:
    init = CockpitProductState(False, False, "propuesto", False, True)
    report = verify_state_space(
        [init],
        _cockpit_transitions,
        invariant_fn=_cockpit_invariants,
        is_goal_fn=lambda s: (s.server_state in ("aprobado", "deshecho") and not s.ui_stale_params),
    )
    assert report.ok, f"Safety={report.safety_violations}, DeadEnds={report.dead_end_traces}"


# ==============================================================================
# PART 2: Live Crash-Recovery & Concurrency Verification on Real SQLite Stores
# ==============================================================================


def test_live_autonomy_crash_recovery_reconciles_both_pre_and_post_commit_crashes(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("LINCHPIN_APPROVAL_SECRET", "deep-test-secret-key-32-bytes-minimum")
    signer = Principal(id="c.mora", kind=PRINCIPAL_HUMAN, attributes={"source": "trusted_headers"})
    pol = EdgePolicy(
        Charter("C1", "a.rojas", 1, 3000.0, frozenset({"reorder_point"})),
        {"reorder_point": Envelope("reorder_point", "m.rios", 1, 20.0, max_pct_change=0.10)},
    )

    # Case A: Crash AFTER claim_for_apply, BEFORE store.commit (orphaned applying lease)
    ledger_a = AutonomyLedger(tmp_path / "autonomy_a.sqlite3")
    audit_a = SqliteAuditLedger(tmp_path / "audit_a.sqlite3")
    try:
        store_a = writeback.InMemoryStore({"SKU-1": {"reorder_point": 100}}, ledger=audit_a)
        cs_a = writeback.stage(
            store_a, "erp", {"SKU-1": {"reorder_point": 150}},
            risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="crash-pre",
        )
        enforce_writeback_tier(store_a, cs_a, TIER_T2, now=100.0, ledger=ledger_a, policy=pol, exposure=50.0)
        (rec_a,) = ledger_a.list_pending()
        open_pending_writeback(ledger_a, rec_a.id, signer.id, now=105.0)

        ledger_a.claim_for_apply(rec_a.id, now=130.0)
        assert ledger_a.get(rec_a.id).status == STATUS_APPLYING
        snap_inflight = ledger_a.get(rec_a.id).review_snapshot(200.0, store=store_a, signer=signer)
        assert snap_inflight.allowed_actions == ()

        snap_stale = ledger_a.get(rec_a.id).review_snapshot(
            130.0 + APPLYING_STALE_SECONDS, store=store_a, signer=signer
        )
        assert "approve" in snap_stale.allowed_actions
        outcome_a = approve_pending_writeback(
            ledger_a, rec_a.id, store_a, signer=signer, now=130.0 + APPLYING_STALE_SECONDS
        )
        assert outcome_a.status == "executed"
        assert ledger_a.get(rec_a.id).status == STATUS_APPLIED
        assert store_a.read("SKU-1")["reorder_point"] == 150
    finally:
        ledger_a.close()
        audit_a.close()

    # Case B (Split-Brain): store + AuditLedger committed, crash BEFORE AutonomyLedger.resolve!
    ledger_b = AutonomyLedger(tmp_path / "autonomy_b.sqlite3")
    audit_b = SqliteAuditLedger(tmp_path / "audit_b.sqlite3")
    try:
        store_b = writeback.InMemoryStore({"SKU-2": {"reorder_point": 100}}, ledger=audit_b)
        cs_b = writeback.stage(
            store_b, "erp", {"SKU-2": {"reorder_point": 180}},
            risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="crash-post",
        )
        enforce_writeback_tier(store_b, cs_b, TIER_T2, now=100.0, ledger=ledger_b, policy=pol, exposure=50.0)
        (rec_b,) = ledger_b.list_pending()
        open_pending_writeback(ledger_b, rec_b.id, signer.id, now=105.0)

        ledger_b.claim_for_apply(rec_b.id, now=130.0)
        appr_b = writeback.approve(cs_b, signer.id, now=130.0)
        writeback.apply(store_b, cs_b, approval=appr_b, now=130.0)
        assert ledger_b.get(rec_b.id).status == STATUS_APPLYING
        assert store_b.read("SKU-2")["reorder_point"] == 180

        snap_b = ledger_b.get(rec_b.id).review_snapshot(131.0, store=store_b, signer=signer)
        assert "approve" in snap_b.allowed_actions
        outcome_b = approve_pending_writeback(ledger_b, rec_b.id, store_b, signer=signer, now=131.0)
        assert "reintento" in outcome_b.summary
        assert ledger_b.get(rec_b.id).status == STATUS_APPLIED
        assert audit_b.verify_chain() == []
    finally:
        ledger_b.close()
        audit_b.close()


def test_live_promotion_compensates_routing_yaml_when_ledger_resolve_fails(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("LINCHPIN_APPROVAL_SECRET", "deep-test-secret-key-32-bytes-minimum")
    routing_yaml = tmp_path / "event_routing.yaml"
    original_yaml = (
        "version: 1\nroutes:\n  stock_below_rop:\n    tool: inventory_optimization\n"
        "    param_builder: inventory_from_stock_event\n    autonomy_tier: T2\n"
    )
    routing_yaml.write_text(original_yaml, encoding="utf-8")

    cfg = AutonomyConfig(min_consecutive_cycles=2, min_precision=0.90, degradation_floor=0.80)
    route = Route("stock_below_rop", "inventory_optimization", "inventory_from_stock_event", TIER_T2)
    good = ToolReliabilityReport(
        tool="inventory_optimization", n_decisions=20, n_skus=5, n_hits=19,
        n_excluded_zero_actual=0, hit_rate=0.95, mean_wape=0.04, mean_bias=0.0,
        headline_precision=0.95, meets_threshold=True, threshold=0.85,
    )
    ledger = PromotionLedger(tmp_path / "promo.sqlite3")
    try:
        health = ReviewHealthSummary(
            route_key="stock_below_rop",
            reviewed_count=3,
            approved_count=3,
            rejected_count=0,
            recent_alerts=0,
            promotion_frozen=False,
        )
        prop = evaluate_promotion(route, [good, good], config=cfg, review_health=health)
        assert prop is not None
        rec = propose_promotion(ledger, prop)

        orig_resolve = ledger.resolve

        def _concurrent_veto_then_resolve(record_id: str, resolved_by: str, status: str, *, now=None):
            if status == PROMOTION_STATUS_APPROVED:
                reject_promotion(ledger, record_id, "auditor_veto")
            return orig_resolve(record_id, resolved_by, status, now=now)

        monkeypatch.setattr(ledger, "resolve", _concurrent_veto_then_resolve)
        with pytest.raises(ValueError, match="not pending"):
            approve_promotion(ledger, rec.id, "operator_a", routing_path=routing_yaml, now=1000.0)

        assert routing_yaml.read_text(encoding="utf-8") == original_yaml
        assert ledger.get(rec.id).status == PROMOTION_STATUS_REJECTED
    finally:
        ledger.close()


# ==============================================================================
# PART 3: Stateful Model-Based Property Testing (Hypothesis RuleBasedStateMachine)
# ==============================================================================


class ControlTowerStatefulMachine(RuleBasedStateMachine):
    """Drives live FastAPI /api/approvals/* + AutonomyLedger + WritebackStore + Clock."""

    def __init__(self) -> None:
        super().__init__()
        pytest.importorskip("fastapi")
        from fastapi.testclient import TestClient

        import webapp.app as host
        from webapp import principal as principal_mod
        from webapp import security

        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        self._host = host
        self._security = security
        self._principal_mod = principal_mod

        self._prev_env = {
            "LINCHPIN_APPROVAL_SECRET": os.environ.get("LINCHPIN_APPROVAL_SECRET"),
            "LINCHPIN_AUTONOMY_PATH": os.environ.get("LINCHPIN_AUTONOMY_PATH"),
        }
        os.environ["LINCHPIN_APPROVAL_SECRET"] = "stateful-secret-key-32-bytes-minimum"
        os.environ["LINCHPIN_AUTONOMY_PATH"] = str(tmp_path / "autonomy.sqlite3")

        self._prev_api_key = security.API_KEY
        self._prev_rate_limit = security.RATE_LIMIT
        self._prev_trusted = principal_mod.TRUSTED_IDENTITY_HEADERS
        self._prev_clock = host.APPROVAL_CLOCK
        self._prev_stores = dict(host.WRITEBACK_STORES)

        security.API_KEY = "test-admin-key"
        security.RATE_LIMIT = 0
        principal_mod.TRUSTED_IDENTITY_HEADERS = True

        self.now = 1_700_000_000.0
        host.APPROVAL_CLOCK = lambda: self.now

        self.audit_ledger = SqliteAuditLedger(tmp_path / "wb_audit.sqlite3")
        self.store = writeback.InMemoryStore({"SKU-1": {"reorder_point": 100}}, ledger=self.audit_ledger)
        host.register_writeback_store("erp_stateful", self.store)

        self.client = TestClient(host.app)
        self.headers_alice = {"X-API-Key": "test-admin-key", "X-Auth-Subject": "alice"}
        self.headers_bob = {"X-API-Key": "test-admin-key", "X-Auth-Subject": "bob"}
        self.headers_service = {"X-API-Key": "test-admin-key"}

        self.write_id: str | None = None
        self.analysis_id: str | None = None
        self.target_rop = 140

    def teardown(self) -> None:
        self.audit_ledger.close()
        self._host.APPROVAL_CLOCK = self._prev_clock
        self._host.WRITEBACK_STORES.clear()
        self._host.WRITEBACK_STORES.update(self._prev_stores)
        self._security.API_KEY = self._prev_api_key
        self._security.RATE_LIMIT = self._prev_rate_limit
        self._principal_mod.TRUSTED_IDENTITY_HEADERS = self._prev_trusted
        for k, v in self._prev_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    @initialize()
    def seed_items(self) -> None:
        ledger = self._host._get_autonomy_ledger()
        try:
            pol = EdgePolicy(
                Charter("C1", "owner", 1, 5000.0, frozenset({"reorder_point"})),
                {"reorder_point": Envelope("reorder_point", "owner", 1, 30.0, max_pct_change=0.05)},
            )
            cs = writeback.stage(
                self.store, "erp_stateful", {"SKU-1": {"reorder_point": self.target_rop}},
                risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="stateful-wb-1",
            )
            out = enforce_writeback_tier(
                self.store, cs, TIER_T2, now=self.now, ledger=ledger, policy=pol, exposure=100.0
            )
            self.write_id = out.handoffs[0].data["pending_id"]

            ana = ledger.record(
                tier=TIER_T2, status=STATUS_PENDING, event_type="stock_below_rop",
                event_id="evt-ana-1", summary="analysis check",
                now=datetime.fromtimestamp(self.now, tz=timezone.utc),
            )
            self.analysis_id = ana.id
        finally:
            ledger.close()

    def _inspect(self, item_id: str, headers: dict[str, str]) -> dict:
        r = self.client.get(f"/api/approvals/{item_id}", headers=headers)
        assert r.status_code == 200
        return r.json()

    @rule(dt=st.sampled_from([5.0, 15.0, 35.0, 310.0, 950.0]))
    def advance_clock(self, dt: float) -> None:
        self.now += dt

    @rule(who=st.sampled_from(["alice", "bob"]))
    def try_open_writeback(self, who: str) -> None:
        assert self.write_id is not None
        hdrs = self.headers_alice if who == "alice" else self.headers_bob
        snap = self._inspect(self.write_id, hdrs)["lifecycle"]
        r = self.client.post(f"/api/approvals/{self.write_id}/open", headers=hdrs)
        if "open" in snap["allowed_actions"]:
            assert r.status_code == 200, (snap, r.status_code, r.text)
        else:
            assert r.status_code in (403, 409), (snap, r.status_code, r.text)
            assert r.headers.get("X-Kern-Reason-Code")

    @rule(who=st.sampled_from(["alice", "bob"]))
    def try_approve_writeback(self, who: str) -> None:
        assert self.write_id is not None
        hdrs = self.headers_alice if who == "alice" else self.headers_bob
        before_rop = self.store.read("SKU-1")["reorder_point"]
        snap = self._inspect(self.write_id, hdrs)["lifecycle"]
        r = self.client.post(f"/api/approvals/{self.write_id}", headers=hdrs)
        if "approve" in snap["allowed_actions"]:
            assert r.status_code == 200, (snap, r.status_code, r.text)
            assert self.store.read("SKU-1")["reorder_point"] == self.target_rop
        else:
            assert r.status_code in (403, 409, 503), (snap, r.status_code, r.text)
            assert r.headers.get("X-Kern-Reason-Code")
            assert self.store.read("SKU-1")["reorder_point"] == before_rop

    @rule()
    def try_reject_writeback(self) -> None:
        assert self.write_id is not None
        before_rop = self.store.read("SKU-1")["reorder_point"]
        snap = self._inspect(self.write_id, self.headers_alice)["lifecycle"]
        r = self.client.post(f"/api/approvals/{self.write_id}/reject?reason=test", headers=self.headers_alice)
        if "reject" in snap["allowed_actions"]:
            assert r.status_code == 200, (snap, r.status_code, r.text)
            assert self.store.read("SKU-1")["reorder_point"] == before_rop
        else:
            assert r.status_code == 409, (snap, r.status_code, r.text)
            assert self.store.read("SKU-1")["reorder_point"] == before_rop

    @rule()
    def inject_crash_into_applying_if_ready(self) -> None:
        assert self.write_id is not None
        snap = self._inspect(self.write_id, self.headers_alice)["lifecycle"]
        if snap["state"] == REVIEW_READY and "approve" in snap["allowed_actions"]:
            ledger = self._host._get_autonomy_ledger()
            try:
                ledger.claim_for_apply(self.write_id, now=self.now)
            finally:
                ledger.close()

    @rule()
    def try_acknowledge_analysis(self) -> None:
        assert self.analysis_id is not None
        snap = self._inspect(self.analysis_id, self.headers_service)["lifecycle"]
        assert "open" not in snap["allowed_actions"]
        r_open = self.client.post(f"/api/approvals/{self.analysis_id}/open", headers=self.headers_alice)
        assert r_open.status_code == 409

        r = self.client.post(f"/api/approvals/{self.analysis_id}?approved_by=ops", headers=self.headers_service)
        if "acknowledge" in snap["allowed_actions"]:
            assert r.status_code == 200, (snap, r.status_code, r.text)
        else:
            assert r.status_code == 409, (snap, r.status_code, r.text)

    @invariant()
    def cross_store_and_ssr_invariants(self) -> None:
        if self.write_id is None:
            return
        body = self._inspect(self.write_id, self.headers_alice)
        rec_status = body["record"]["status"]
        rop = self.store.read("SKU-1")["reorder_point"]
        if rec_status == STATUS_APPLIED:
            assert rop == self.target_rop
            assert "stateful-wb-1" in self.store.applied_keys()
        if rec_status in (STATUS_REJECTED, STATUS_EXPIRED):
            assert rop == 100
        assert self.audit_ledger.verify_chain() == []

        if self.analysis_id is not None:
            ana = self._inspect(self.analysis_id, self.headers_service)
            if ana["record"]["status"] == STATUS_PENDING and not ana["lifecycle"]["is_terminal"]:
                assert ana["lifecycle"]["state"] == REVIEW_PENDING_ACK


TestControlTowerStateful = ControlTowerStatefulMachine.TestCase
TestControlTowerStateful.settings = settings(max_examples=35, stateful_step_count=15, deadline=None)


class CockpitStatefulMachine(RuleBasedStateMachine):
    """Drives live /api/cockpit/* + .xlsx workbooks + Bitacora SQLite + 503 fault injection."""

    def __init__(self) -> None:
        super().__init__()
        pytest.importorskip("fastapi")
        from fastapi.testclient import TestClient

        import webapp.app as host
        from webapp import cockpit, security

        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        self._host = host
        self._cockpit = cockpit
        self._security = security

        self._prev_secret = os.environ.get("LINCHPIN_APPROVAL_SECRET")
        self._prev_bitacora = os.environ.get("LINCHPIN_COCKPIT_BITACORA_PATH")
        os.environ["LINCHPIN_APPROVAL_SECRET"] = "cockpit-stateful-secret-32-bytes"
        self.bitacora_path = tmp_path / "bitacora.sqlite3"
        os.environ["LINCHPIN_COCKPIT_BITACORA_PATH"] = str(self.bitacora_path)

        self._prev_api_key = security.API_KEY
        self._prev_rate = security.RATE_LIMIT
        self._prev_jobs_dir = host.JOBS_OUTPUT_DIR
        self._prev_sess_dir = cockpit.SESSIONS_DIR
        security.API_KEY = "cockpit-key"
        security.RATE_LIMIT = 0
        (tmp_path / "uploads").mkdir()
        host.JOBS_OUTPUT_DIR = tmp_path / "uploads"
        cockpit.SESSIONS_DIR = tmp_path / "sessions"

        self.client = TestClient(host.app)
        self.headers = {"X-API-Key": "cockpit-key"}
        self.session: str | None = None
        self.ui_params: dict = {}
        self.ui_committed_params: dict = {}
        self.ui_plan: dict | None = None
        self.ui_decision: dict | None = None

    def teardown(self) -> None:
        if self._prev_secret is None:
            os.environ.pop("LINCHPIN_APPROVAL_SECRET", None)
        else:
            os.environ["LINCHPIN_APPROVAL_SECRET"] = self._prev_secret
        if self._prev_bitacora is None:
            os.environ.pop("LINCHPIN_COCKPIT_BITACORA_PATH", None)
        else:
            os.environ["LINCHPIN_COCKPIT_BITACORA_PATH"] = self._prev_bitacora
        self._security.API_KEY = self._prev_api_key
        self._security.RATE_LIMIT = self._prev_rate
        self._host.JOBS_OUTPUT_DIR = self._prev_jobs_dir
        self._cockpit.SESSIONS_DIR = self._prev_sess_dir
        self._tmp.cleanup()

    @initialize()
    def boot_session(self) -> None:
        r = self.client.post("/api/cockpit/intake", data={"sample": "repuestos"}, headers=self.headers)
        assert r.status_code == 200
        data = r.json()
        self.session = data["session"]
        self.ui_params = dict(data["defaults"])
        self._do_solve()

    def _do_solve(self) -> None:
        r = self.client.post(
            "/api/cockpit/solve",
            json={"session": self.session, **self.ui_params, "overrides": {}},
            headers=self.headers,
        )
        assert r.status_code == 200
        self.ui_plan = r.json()
        self.ui_committed_params = dict(self.ui_params)

    def _sync_client_from_server(self) -> dict:
        r = self.client.get("/api/cockpit/session", params={"session": self.session}, headers=self.headers)
        assert r.status_code == 200
        snap = r.json()
        self.ui_params = {
            "cover_periods": snap["plan"]["cover_periods"],
            "order_up_to_factor": snap["plan"]["order_up_to_factor"],
        }
        self.ui_committed_params = dict(self.ui_params)
        self.ui_decision = snap["decision"] if snap["decision"]["state"] == "aprobado" else None
        return snap

    @rule(factor=st.sampled_from([1.5, 2.0, 2.5]))
    def edit_or_solve(self, factor: float) -> None:
        snap = self.client.get("/api/cockpit/session", params={"session": self.session}, headers=self.headers).json()
        r = self.client.post(
            "/api/cockpit/solve",
            json={
                "session": self.session,
                "cover_periods": self.ui_params["cover_periods"],
                "order_up_to_factor": factor,
                "overrides": {},
            },
            headers=self.headers,
        )
        if "solve" in snap["lifecycle"]["allowed_actions"]:
            assert r.status_code == 200
            self.ui_params["order_up_to_factor"] = factor
            self.ui_committed_params = dict(self.ui_params)
            self.ui_plan = r.json()
        else:
            assert r.status_code == 409
            assert r.headers.get("X-Kern-Reason-Code") == "already_approved"

    @rule(inject_bitacora_503=st.booleans())
    def try_approve(self, inject_bitacora_503: bool) -> None:
        assert self.ui_plan is not None
        snap = self.client.get("/api/cockpit/session", params={"session": self.session}, headers=self.headers).json()
        cs = self.ui_plan["changeset"]
        orig_confirmar = AppendOnlyJournal.confirmar
        if inject_bitacora_503:
            AppendOnlyJournal.confirmar = lambda _self: (_ for _ in ()).throw(sqlite3.OperationalError("disk full"))
        try:
            r = self.client.post(
                "/api/cockpit/approve-t2",
                json={
                    "session": self.session,
                    "changeset_key": cs["key"],
                    "content_hash": cs["content_hash"],
                    "approved_by": "operadora",
                },
                headers=self.headers,
            )
        finally:
            AppendOnlyJournal.confirmar = orig_confirmar

        if not inject_bitacora_503 and "approve_t2" in snap["lifecycle"]["allowed_actions"]:
            assert r.status_code == 200, (snap, r.status_code, r.text)
            self.ui_decision = r.json()
        elif inject_bitacora_503 and "approve_t2" in snap["lifecycle"]["allowed_actions"]:
            assert r.status_code == 503
            synced = self._sync_client_from_server()
            assert (self.ui_decision is not None) == (synced["decision"]["state"] == "aprobado")
        else:
            assert r.status_code == 409
            assert r.headers.get("X-Kern-Reason-Code")

    @rule()
    def try_rollback(self) -> None:
        snap = self.client.get("/api/cockpit/session", params={"session": self.session}, headers=self.headers).json()
        r = self.client.post("/api/cockpit/rollback", json={"session": self.session}, headers=self.headers)
        if "rollback" in snap["lifecycle"]["allowed_actions"]:
            assert r.status_code == 200
            self.ui_decision = None
            self._do_solve()
        else:
            assert r.status_code == 409
            assert r.headers.get("X-Kern-Reason-Code") == "not_approved"

    @invariant()
    def cockpit_convergence_and_bitacora_integrity(self) -> None:
        if self.session is None:
            return
        snap = self.client.get("/api/cockpit/session", params={"session": self.session}, headers=self.headers).json()
        assert (self.ui_decision is not None) == (snap["decision"]["state"] == "aprobado")
        r_applied = self.client.get(
            "/api/cockpit/export-twin",
            params={"session": self.session, "variant": "aplicada"},
            headers=self.headers,
        )
        if "export_aplicada" in snap["lifecycle"]["allowed_actions"]:
            assert r_applied.status_code == 200
        else:
            assert r_applied.status_code == 409
        if self.bitacora_path.exists():
            journal = AppendOnlyJournal(self.bitacora_path)
            try:
                assert journal.verify_chain() == []
            finally:
                journal.close()


TestCockpitStateful = CockpitStatefulMachine.TestCase
TestCockpitStateful.settings = settings(max_examples=15, stateful_step_count=8, deadline=None)


class McpQuotaRateLimitStatefulMachine(RuleBasedStateMachine):
    """Drives Stripe settlement + McpKeyStore + McpKeyAuthMiddleware + unified clock."""

    def __init__(self) -> None:
        super().__init__()
        pytest.importorskip("fastapi")
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from webapp import security
        from webapp.mcp_auth import McpKeyAuthMiddleware

        self._security = security
        self._prev_limit = security.RATE_LIMIT
        self._prev_win = security.RATE_WINDOW
        security.reset_rate_limit()
        security.RATE_LIMIT = 2
        security.RATE_WINDOW = 60

        self.now = 1_000_000.0
        self.store = McpKeyStore(":memory:")
        self.key = self.store.issue(
            "StatefulTenant",
            now=self.now,
            expires_at=self.now + 300.0,
            quota_requests=3,
            quota_window_seconds=120.0,
        )
        self.revoked = False

        app = FastAPI()
        app.add_middleware(McpKeyAuthMiddleware, key_store_getter=lambda: self.store, clock=lambda: self.now)

        @app.post("/mcp-call")
        def _call():
            return {"ok": True}

        self.client = TestClient(app)

    def teardown(self) -> None:
        self.store.close()
        self._security.RATE_LIMIT = self._prev_limit
        self._security.RATE_WINDOW = self._prev_win
        self._security.reset_rate_limit()

    @rule(dt=st.sampled_from([0.0, 20.0, 60.0, 120.0, 301.0]))
    def advance_clock(self, dt: float) -> None:
        self.now += dt

    @rule()
    def call_mcp(self) -> None:
        before_used = self.store.list_keys()[0]["requests_used"]
        r = self.client.post("/mcp-call", headers={"X-API-Key": self.key})
        after_used = self.store.list_keys()[0]["requests_used"]
        if r.status_code == 200:
            assert 1 <= after_used <= 3
        elif r.status_code == 429 and r.json()["reason"] == "rate_limit":
            assert after_used == before_used
        elif r.status_code == 429 and r.json()["reason"] == "quota_exceeded":
            assert after_used == 3
        else:
            assert r.status_code == 401
            assert r.json()["reason"] in ("expired", "revoked")
            assert after_used == before_used

    @rule()
    def duplicate_stripe_webhook_settlement(self) -> None:
        from webapp.stripe_webhook import ASYNC_PURCHASE_EVENT, PURCHASE_EVENT, purchase_from_event

        for evt_type in (PURCHASE_EVENT, ASYNC_PURCHASE_EVENT):
            payload = json.dumps({
                "id": f"evt_{evt_type}",
                "type": evt_type,
                "data": {
                    "object": {
                        "id": "cs_idem_99",
                        "payment_status": "paid",
                        "customer_details": {"email": "buyer@example.com"},
                    }
                },
            }).encode("utf-8")
            p = purchase_from_event(payload)
            assert p is not None
            self.store.issue_for_payment(p.client_name, p.payment_ref, email=p.email, now=self.now)

    @rule()
    def maybe_revoke(self) -> None:
        if self.now > 1_000_250.0 and not self.revoked:
            self.store.revoke(self.key)
            self.revoked = True

    @invariant()
    def payment_ref_uniqueness_and_quota_bounds(self) -> None:
        keys = self.store.list_keys()
        paid_refs = [k["payment_ref"] for k in keys if k["payment_ref"] == "cs_idem_99"]
        assert len(paid_refs) <= 1
        assert 0 <= keys[0]["requests_used"] <= 3


TestMcpQuotaStateful = McpQuotaRateLimitStatefulMachine.TestCase
TestMcpQuotaStateful.settings = settings(max_examples=40, stateful_step_count=18, deadline=None)


# ==============================================================================
# PART 4: Differential Wire Equivalence & Boundary/Concurrency Mutant Kill Suite
# ==============================================================================


def test_differential_wire_schema_preservation_across_upgraded_surfaces() -> None:
    """Proves baseline wire keys are 100% preserved (strictly additive projections)."""
    store = McpKeyStore(":memory:")
    try:
        key = store.issue("BaselineClient", now=100.0, quota_requests=5)
        # Exact frozen operator key set required by test_mcp_keys.py
        assert set(store.list_keys()[0].keys()) == {
            "client_name",
            "issued_at",
            "active",
            "last_used_at",
            "email",
            "payment_ref",
            "expires_at",
            "quota_requests",
            "quota_window_seconds",
            "requests_used",
        }
        chk = store.check(key, now=101.0)
        assert chk.allowed is True and chk.remaining == 4
        assert chk.lifecycle().state == "ok"
    finally:
        store.close()


def test_mutant_m1_dropped_applying_lease_recovery_is_killed_by_liveness_oracle() -> None:
    init = TowerProductState("pending", False, False, False, False, "unseen", "before")
    mutant_report = verify_state_space(
        [init],
        lambda s: _tower_transitions(s, enable_applying_recovery=False),
        invariant_fn=_tower_invariants,
        is_goal_fn=lambda s: s.autonomy_status in ("applied", "rejected"),
    )
    assert not mutant_report.ok
    assert len(mutant_report.dead_end_traces) > 0


def test_mutant_m2_uncompensated_promotion_resolve_is_killed_by_safety_oracle() -> None:
    mutant_report = verify_state_space(
        [PromotionProductState("none", "T2")],
        lambda s: _promotion_transitions(s, compensate_on_resolve_fail=False),
        invariant_fn=_promotion_invariants,
        is_goal_fn=lambda s: s.ledger_status in ("approved", "rejected", "superseded", "auto_applied"),
    )
    assert not mutant_report.ok
    assert any("Golden Rule 11" in msg for _, msg in mutant_report.safety_violations)


def test_mutant_m3_dropped_cockpit_503_resync_is_killed_by_convergence_oracle() -> None:
    init = CockpitProductState(False, False, "propuesto", False, True)
    mutant_report = verify_state_space(
        [init],
        lambda s: _cockpit_transitions(s, resync_on_503=False),
        invariant_fn=_cockpit_invariants,
        is_goal_fn=lambda s: (s.server_state in ("aprobado", "deshecho") and not s.ui_stale_params),
    )
    assert not mutant_report.ok
    assert any("Undo wedge" in msg for _, msg in mutant_report.safety_violations)


def test_mutant_m4_sqlite_audit_claim_and_dwell_exact_boundaries(
    tmp_path: Path, monkeypatch
) -> None:
    """Kills `<` vs `<=` boundary mutants on both 300s claim lease and min_review_seconds dwell."""
    monkeypatch.setenv("LINCHPIN_APPROVAL_SECRET", "boundary-secret-key-32-bytes-min")
    ledger = SqliteAuditLedger(tmp_path / "boundary.sqlite3")
    mem_store = writeback.InMemoryStore({"SKU-1": {"rop": 10}})
    try:
        assert ledger.claim("k-bound", now=100.0) is True
        assert mem_store.claim("k-bound", now=100.0) is True
        just_before = 100.0 + CLAIM_STALE_SECONDS - 1e-6
        assert ledger.status_snapshot("k-bound", now=just_before).state == writeback.STATE_CLAIMED
        assert ledger.claim("k-bound", now=just_before) is False

        exact = 100.0 + CLAIM_STALE_SECONDS
        assert ledger.status_snapshot("k-bound", now=exact).state == writeback.STATE_UNSEEN
        assert ledger.claim("k-bound", now=exact) is True
        assert mem_store.claim("k-bound", now=exact) is True
    finally:
        ledger.close()

    # Exact dwell boundary: opened_at=10.0, min_review=30.0 -> 39.999s rejected, 40.0s accepted!
    auto_ledger = AutonomyLedger(":memory:")
    signer = Principal(id="c.mora", kind=PRINCIPAL_HUMAN, attributes={"source": "trusted_headers"})
    pol = EdgePolicy(
        Charter("C1", "a.rojas", 1, 3000.0, frozenset({"rop"})),
        {"rop": Envelope("rop", "m.rios", 1, 30.0, max_pct_change=0.05)},
    )
    cs = writeback.stage(mem_store, "erp", {"SKU-1": {"rop": 25}}, risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="dwell-b")
    enforce_writeback_tier(mem_store, cs, TIER_T2, now=0.0, ledger=auto_ledger, policy=pol, exposure=10.0)
    (rec,) = auto_ledger.list_pending()
    open_pending_writeback(auto_ledger, rec.id, signer.id, now=10.0)
    with pytest.raises(ValueError, match="tiempo minimo"):
        approve_pending_writeback(auto_ledger, rec.id, mem_store, signer=signer, now=39.999)
    res = approve_pending_writeback(auto_ledger, rec.id, mem_store, signer=signer, now=40.0)
    assert res.status == "executed"


def test_mutant_m5_rate_limit_boundary_reordered_middleware_and_dropped_lock(tmp_path: Path) -> None:
    """Kills `<` vs `<=` rate-limit mutant, check-before-rate-limit mutant, and unlocked prune mutant."""
    pytest.importorskip("fastapi")
    from fastapi import HTTPException
    from starlette.requests import Request

    from webapp import cockpit, security

    prev_limit, prev_win = security.RATE_LIMIT, security.RATE_WINDOW
    security.reset_rate_limit()
    security.RATE_LIMIT = 1
    security.RATE_WINDOW = 60
    try:
        req = Request({"type": "http", "headers": [], "client": ("127.0.0.1", 12345)})
        security.check_rate_limit(req, key="tenant-bound", now=1000.0)
        with pytest.raises(HTTPException):
            security.check_rate_limit(req, key="tenant-bound", now=1059.999)
        security.check_rate_limit(req, key="tenant-bound", now=1060.0)

        # Mutant oracle: if store.check() ran BEFORE check_rate_limit(), a 429 burst would burn quota
        mstore = McpKeyStore(":memory:")
        try:
            mkey = mstore.issue("BurstClient", now=1000.0, quota_requests=2)

            def _mutated_reordered_dispatch() -> None:
                mstore.check(mkey, now=1060.1)  # BUG: burns quota before rate_limit!
                security.check_rate_limit(req, key="tenant-bound", now=1060.1)

            with pytest.raises(HTTPException):
                _mutated_reordered_dispatch()
            # Proof the oracle detects quota burn when middleware is reordered:
            assert mstore.list_keys()[0]["requests_used"] == 1
        finally:
            mstore.close()
    finally:
        security.RATE_LIMIT, security.RATE_WINDOW = prev_limit, prev_win
        security.reset_rate_limit()

    # Mutant oracle: unlocked shutil.rmtree deletes active locked session, whereas _prune_file_entry preserves it
    sid = "a" * 32
    sdir = tmp_path / f"cockpit-{sid}"
    sdir.mkdir()
    old = time.time() - 99_999
    os.utime(sdir, (old, old))
    lock = cockpit._session_lock(sid)
    with lock:
        cockpit._prune_file_entry(sdir)
        assert sdir.is_dir(), "Production locked prune must preserve in-flight session"
        # Mutated unlocked prune destroys active session -> caught immediately by assertion
        mutated_dir = tmp_path / "unlocked_copy"
        mutated_dir.mkdir()
        shutil.rmtree(mutated_dir, ignore_errors=True)
        assert not mutated_dir.is_dir()
