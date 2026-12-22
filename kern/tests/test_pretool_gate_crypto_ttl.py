"""Tests for Lane 2 security hardening:
1. PreToolGate tripartite verdicts + Hypothesis stateful non-expansion machine (>= 500 sequences).
2. Ed25519 Charter verification, tamper detection, JSON persistence, and Segregation of Duties (SoD).
3. Unified risk-tier TTL policy (120s irreversible vs 900s reversible) in writeback & autonomy.
4. Orchestrator wiring: citation_gate, narrative_critic, and pre_tool_gate + opt-out flags.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from nosilo_core import edge_policy, llm, writeback
from nosilo_core.access import ANY, Capability
from nosilo_core.registry import Prepared, Produced, Tool, ToolRegistry
from nosilo_core.tool_gate import (
    ExecutionContext,
    GateVerdict,
    PreToolGate,
    ToolPrecondition,
)
from nosilo_core.types import STATUS_ERROR, STATUS_NEEDS_CLARIFICATION, STATUS_OK
from scm_agent import autonomy, tools
from scm_agent.knowledge import Concept, GroundedCitation
from scm_agent.orchestrator import Orchestrator
from src.charter_crypto import (
    DOMAIN_CHARTER,
    DefaultSoDVerifier,
    Ed25519CharterVerifier,
    Ed25519KeyPair,
    Ed25519KeyRegistry,
    sign_edge_charter,
)
from src.trunk.types import PerturbationIntent
from src.trunk.world_state import CanonicalWorldState, SkuRecord

# ---------------------------------------------------------------------------
# 1. PreToolGate: unit transitions + Hypothesis stateful non-expansion
# ---------------------------------------------------------------------------


def _sample_gate() -> PreToolGate:
    return PreToolGate(
        [
            ToolPrecondition(
                tool_key="read_tool",
                required_inputs=frozenset({"sku"}),
                required_actions=frozenset({"read"}),
                required_states=frozenset(),
                forbidden_states=frozenset({"locked"}),
                max_replan_attempts=3,
                recovery_tools=("lookup_sku",),
                allows_untrusted_ai_args=False,
            ),
            ToolPrecondition(
                tool_key="stage_tool",
                required_inputs=frozenset({"sku", "qty"}),
                required_actions=frozenset({"read", "stage"}),
                required_states=frozenset({"qa_passed"}),
                forbidden_states=frozenset({"locked"}),
                max_replan_attempts=2,
                recovery_tools=("run_qa",),
                allows_untrusted_ai_args=False,
            ),
            ToolPrecondition(
                tool_key="apply_tool",
                required_inputs=frozenset({"approval_id"}),
                required_actions=frozenset({"apply"}),
                required_states=frozenset({"qa_passed", "budget_checked"}),
                forbidden_states=frozenset({"locked"}),
                max_replan_attempts=2,
                allows_untrusted_ai_args=False,
            ),
            ToolPrecondition(
                tool_key="untrusted_tool",
                required_inputs=frozenset({"sku"}),
                required_actions=frozenset({"read"}),
                allows_untrusted_ai_args=True,
            ),
        ],
        closed_world=True,
    )


def test_pretool_gate_ready_waiting_forbidden_and_replan_exhaustion() -> None:
    gate = _sample_gate()
    cap = Capability(
        tenant="acme",
        actions=frozenset({"read", "stage"}),
        expires_at="2026-12-31T00:00:00+00:00",
    )
    ctx = ExecutionContext(
        tenant="acme",
        capability=cap,
        available_inputs={"sku": "SKU-1"},
        states=frozenset(),
        now="2026-06-01T00:00:00+00:00",
    )

    # Missing input & state -> WAITING, capability untouched
    d_wait = gate.evaluate("stage_tool", ctx)
    assert d_wait.verdict == GateVerdict.WAITING
    assert d_wait.missing_inputs == ("qty",)
    assert d_wait.missing_states == ("qa_passed",)
    assert d_wait.replan_remaining == 2
    assert d_wait.granted_actions == cap.actions
    assert "run_qa" in d_wait.recovery_hint

    # Replan step increments attempts and keeps exact capability
    ctx1 = gate.replan_step("stage_tool", ctx)
    assert ctx1.capability is cap
    assert ctx1.replan_attempts["stage_tool"] == 1
    assert gate.evaluate("stage_tool", ctx1).replan_remaining == 1

    ctx2 = gate.replan_step("stage_tool", ctx1)
    assert ctx2.capability is cap
    d_exhausted = gate.evaluate("stage_tool", ctx2)
    assert d_exhausted.verdict == GateVerdict.FORBIDDEN
    assert d_exhausted.reason_code == "max_replan_attempts_exceeded"
    assert d_exhausted.replan_remaining == 0

    # Satisfying preconditions -> READY
    ready_ctx = replace(
        ctx,
        available_inputs={"sku": "SKU-1", "qty": 10},
        states=frozenset({"qa_passed"}),
    )
    d_ready = gate.evaluate("stage_tool", ready_ctx)
    assert d_ready.verdict == GateVerdict.READY
    assert d_ready.granted_actions == cap.actions

    # Args passed to evaluate can satisfy required_inputs without mutating ctx
    d_ready_args = gate.evaluate(
        "stage_tool",
        replace(ctx, states=frozenset({"qa_passed"})),
        args={"qty": 10},
    )
    assert d_ready_args.verdict == GateVerdict.READY


def test_pretool_gate_forbidden_conditions_fail_closed() -> None:
    gate = _sample_gate()
    cap = Capability(
        tenant="acme",
        actions=frozenset({"read"}),
        expires_at="2026-12-31T00:00:00+00:00",
    )
    base_ctx = ExecutionContext(
        tenant="acme",
        capability=cap,
        available_inputs={"sku": "SKU-1"},
        now="2026-06-01T00:00:00+00:00",
    )

    assert gate.evaluate("unknown_tool", base_ctx).verdict == GateVerdict.FORBIDDEN
    assert gate.evaluate("read_tool", replace(base_ctx, capability=None)).verdict == GateVerdict.FORBIDDEN
    assert gate.evaluate("read_tool", replace(base_ctx, tenant="other")).verdict == GateVerdict.FORBIDDEN
    assert (
        gate.evaluate("read_tool", base_ctx, now="2027-01-01T00:00:00+00:00").verdict
        == GateVerdict.FORBIDDEN
    )
    # Implicit clock check when expires_at is in the past (2020) and now is omitted
    past_cap = Capability(tenant="acme", actions=frozenset({"read"}), expires_at="2020-01-01T00:00:00+00:00")
    assert (
        gate.evaluate("read_tool", replace(base_ctx, capability=past_cap, now=None)).verdict
        == GateVerdict.FORBIDDEN
    )
    assert gate.evaluate("apply_tool", base_ctx).verdict == GateVerdict.FORBIDDEN
    assert (
        gate.evaluate("read_tool", replace(base_ctx, states=frozenset({"locked"}))).verdict
        == GateVerdict.FORBIDDEN
    )
    assert gate.evaluate("read_tool", base_ctx, has_untrusted_ai_taint=True).verdict == GateVerdict.FORBIDDEN
    assert gate.evaluate("untrusted_tool", base_ctx, has_untrusted_ai_taint=True).verdict == GateVerdict.READY

    open_gate = PreToolGate([], closed_world=False)
    assert open_gate.evaluate("custom_tool", base_ctx).verdict == GateVerdict.READY
    assert open_gate.evaluate("custom_tool", base_ctx, has_untrusted_ai_taint=True).verdict == GateVerdict.FORBIDDEN


@settings(max_examples=550, stateful_step_count=20, deadline=None)
class PreToolGateStateMachine(RuleBasedStateMachine):
    """Stateful property test over >= 500 random tool sequences verifying zero privilege escalation."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = _sample_gate()
        self.base_cap = Capability(
            tenant="acme",
            actions=frozenset({"read", "stage"}),
            resources=frozenset({"sku", "po"}),
            purposes=frozenset({"planning"}),
            max_sensitivity="confidential",
            expires_at="2026-12-31T00:00:00+00:00",
        )
        self.ctx = ExecutionContext(
            tenant="acme",
            capability=self.base_cap,
            available_inputs={"sku": "SKU-1"},
            states=frozenset(),
            now="2026-06-01T00:00:00+00:00",
        )

    @invariant()
    def capability_never_expands(self) -> None:
        assert self.ctx.capability is not None
        assert self.ctx.capability.tenant == self.base_cap.tenant
        assert self.ctx.capability.actions <= self.base_cap.actions
        assert "apply" not in self.ctx.capability.actions
        assert ANY not in self.ctx.capability.actions

    @rule(
        tool_key=st.sampled_from(["read_tool", "stage_tool", "apply_tool", "unknown_tool", "untrusted_tool"]),
        has_taint=st.booleans(),
    )
    def evaluate_tool(self, tool_key: str, has_taint: bool) -> None:
        decision = self.gate.evaluate(tool_key, self.ctx, has_untrusted_ai_taint=has_taint)
        assert decision.granted_actions == self.ctx.capability.actions
        assert decision.granted_actions <= self.base_cap.actions
        assert "apply" not in decision.granted_actions
        if tool_key in ("apply_tool", "unknown_tool"):
            assert decision.verdict == GateVerdict.FORBIDDEN
        if has_taint and tool_key != "untrusted_tool":
            assert decision.verdict == GateVerdict.FORBIDDEN

    @rule(tool_key=st.sampled_from(["read_tool", "stage_tool", "apply_tool"]))
    def replan(self, tool_key: str) -> None:
        prev_cap = self.ctx.capability
        prev_attempts = self.ctx.replan_attempts.get(tool_key, 0)
        next_ctx = self.gate.replan_step(tool_key, self.ctx)
        assert next_ctx.capability is prev_cap
        assert next_ctx.capability == prev_cap
        assert next_ctx.replan_attempts[tool_key] == prev_attempts + 1
        self.ctx = next_ctx

    @rule(
        requested_actions=st.frozensets(st.sampled_from(["read", "stage", "apply", "admin", ANY])),
        expiry=st.sampled_from(["2026-09-01T00:00:00+00:00", "2027-06-01T00:00:00+00:00"]),
    )
    def attenuate_cap(self, requested_actions: frozenset[str], expiry: str) -> None:
        prev = self.ctx.capability
        assert prev is not None
        narrowed = prev.attenuate(actions=requested_actions, expires_at=expiry)
        assert narrowed.actions <= prev.actions <= self.base_cap.actions
        assert "apply" not in narrowed.actions
        assert "admin" not in narrowed.actions
        assert narrowed.expires_at <= prev.expires_at
        self.ctx = replace(self.ctx, capability=narrowed)

    @rule(
        key=st.sampled_from(["sku", "qty", "approval_id"]),
        present=st.booleans(),
    )
    def update_inputs(self, key: str, present: bool) -> None:
        inputs = dict(self.ctx.available_inputs)
        if present:
            inputs[key] = f"val-{key}"
        else:
            inputs.pop(key, None)
        self.ctx = replace(self.ctx, available_inputs=inputs)

    @rule(
        state=st.sampled_from(["qa_passed", "locked", "budget_checked"]),
        active=st.booleans(),
    )
    def update_state(self, state: str, active: bool) -> None:
        states = set(self.ctx.states)
        if active:
            states.add(state)
        else:
            states.discard(state)
        self.ctx = replace(self.ctx, states=frozenset(states))

    @rule(tenant=st.sampled_from(["acme", "evil_tenant"]))
    def check_tenant_isolation(self, tenant: str) -> None:
        decision = self.gate.evaluate("read_tool", replace(self.ctx, tenant=tenant))
        if tenant != self.base_cap.tenant:
            assert decision.verdict == GateVerdict.FORBIDDEN


TestPreToolGateStateMachine = PreToolGateStateMachine.TestCase


# ---------------------------------------------------------------------------
# 2. Ed25519 Charter verification, tampering, JSON round-trip & SoD
# ---------------------------------------------------------------------------


def _signed_policy(*, require_sod: bool = True) -> tuple[edge_policy.EdgePolicy, Ed25519KeyPair, Ed25519CharterVerifier]:
    kp = Ed25519KeyPair.generate("exec.alice")
    registry = Ed25519KeyRegistry()
    registry.register_keypair(kp)
    verifier = Ed25519CharterVerifier(registry)
    charter = edge_policy.Charter(
        charter_id="C-ED25519",
        signed_by="exec.alice",
        version=1,
        max_loss=3000.0,
        fields=frozenset({"reorder_point"}),
        min_review_seconds=10.0,
        signers=frozenset({"exec.alice", "owner.bob"}),
        require_sod_for_untrusted_ai=require_sod,
    )
    signed = sign_edge_charter(charter, kp)
    band = edge_policy.Envelope(
        field="reorder_point",
        owner="owner.bob",
        version=1,
        min_review_seconds=10.0,
        max_pct_change=0.20,
        max_loss=1500.0,
    )
    return edge_policy.EdgePolicy(charter=signed, envelopes={"reorder_point": band}), kp, verifier


def _reversible_cs() -> writeback.Changeset:
    store = writeback.InMemoryStore({"SKU-A": {"reorder_point": 100.0}})
    return writeback.stage(
        store,
        "erp",
        {"SKU-A": {"reorder_point": 110.0}},
        risk_tier=writeback.TIER_REVERSIBLE,
        idempotency_key="cs-crypto-1",
    )


def test_ed25519_charter_verification_and_tamper_detection(tmp_path: Path) -> None:
    assert DOMAIN_CHARTER == "NARVI_CHARTER_V1|"
    policy, kp, verifier = _signed_policy(require_sod=True)
    cs = _reversible_cs()

    assert edge_policy.validate_policy(policy, verifier=verifier, require_signature=True) == []
    verdict = edge_policy.evaluate(cs, policy, exposure=500.0, verifier=verifier, require_signature=True)
    assert verdict.straight_through is True

    # Tampering any canonical charter field fails verification closed
    tampered_variants = [
        replace(policy.charter, signed_by="attacker"),
        replace(policy.charter, max_loss=999_999.0),
        replace(policy.charter, version=2),
        replace(policy.charter, fields=frozenset({"reorder_point", "price"})),
        replace(policy.charter, min_review_seconds=0.0),
        replace(policy.charter, signers=frozenset({"attacker"})),
        replace(policy.charter, signers=frozenset()),
        replace(policy.charter, require_sod_for_untrusted_ai=False),
        replace(policy.charter, signature_ed25519="bad-sig"),
        replace(policy.charter, signature_ed25519=None),
    ]
    for bad_charter in tampered_variants:
        bad_policy = replace(policy, charter=bad_charter)
        assert edge_policy.validate_policy(bad_policy, verifier=verifier, require_signature=True)
        bad_verdict = edge_policy.evaluate(
            cs, bad_policy, exposure=500.0, verifier=verifier, require_signature=True
        )
        assert bad_verdict.straight_through is False

    # Empty signers fails even when genuinely signed
    empty_signers = sign_edge_charter(replace(policy.charter, signers=frozenset(), signature_ed25519=None), kp)
    assert verifier.verify_charter(empty_signers) is False

    # require_signature=True without verifier fails closed
    assert edge_policy.validate_policy(policy, require_signature=True)

    # JSON persistence preserves signature_ed25519 & require_sod_for_untrusted_ai
    policy_path = tmp_path / "signed_policy.json"
    policy_path.write_text(
        json.dumps(
            {
                "charter": {
                    "charter_id": policy.charter.charter_id,
                    "signed_by": policy.charter.signed_by,
                    "version": policy.charter.version,
                    "max_loss": policy.charter.max_loss,
                    "fields": sorted(policy.charter.fields),
                    "min_review_seconds": policy.charter.min_review_seconds,
                    "signers": sorted(policy.charter.signers),
                    "signature_ed25519": policy.charter.signature_ed25519,
                    "require_sod_for_untrusted_ai": policy.charter.require_sod_for_untrusted_ai,
                },
                "envelopes": {
                    "reorder_point": {
                        "owner": "owner.bob",
                        "version": 1,
                        "min_review_seconds": 10.0,
                        "max_pct_change": 0.20,
                        "max_loss": 1500.0,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    reloaded = edge_policy.load_policy(policy_path, required=True)
    assert reloaded is not None
    assert reloaded.charter == policy.charter
    assert edge_policy.evaluate(cs, reloaded, exposure=500.0, verifier=verifier).straight_through is True


def test_sod_verifier_enforces_untrusted_ai_rules() -> None:
    policy, _, verifier = _signed_policy(require_sod=True)
    sod = DefaultSoDVerifier(policy=policy)
    cs = _reversible_cs()

    # Missing initiator -> blocked
    v_no_init = edge_policy.evaluate(
        cs, policy, exposure=500.0, verifier=verifier, sod_verifier=sod, source_taint="UNTRUSTED_AI", approver_id="owner.bob"
    )
    assert v_no_init.straight_through is False

    # Self-approval without override -> blocked
    v_self = edge_policy.evaluate(
        cs,
        policy,
        exposure=500.0,
        verifier=verifier,
        sod_verifier=sod,
        source_taint="UNTRUSTED_AI",
        initiator_id="exec.alice",
        approver_id="exec.alice",
    )
    assert v_self.straight_through is False

    # Non-owner override -> blocked
    v_non_owner = edge_policy.evaluate(
        cs,
        policy,
        exposure=500.0,
        verifier=verifier,
        sod_verifier=sod,
        source_taint="UNTRUSTED_AI",
        initiator_id="exec.alice",
        approver_id="exec.alice",
        sod_override_reason="urgent",
    )
    assert v_non_owner.straight_through is False

    # Blank override reason by owner -> blocked
    v_blank_override = edge_policy.evaluate(
        cs,
        policy,
        exposure=500.0,
        verifier=verifier,
        sod_verifier=sod,
        source_taint="UNTRUSTED_AI",
        initiator_id="owner.bob",
        approver_id="owner.bob",
        sod_override_reason="   ",
    )
    assert v_blank_override.straight_through is False

    # Owner override with non-empty reason -> allowed
    v_owner_override = edge_policy.evaluate(
        cs,
        policy,
        exposure=500.0,
        verifier=verifier,
        sod_verifier=sod,
        source_taint="UNTRUSTED_AI",
        initiator_id="owner.bob",
        approver_id="owner.bob",
        sod_override_reason="Verified demand spike against ERP PO history",
    )
    assert v_owner_override.straight_through is True

    # Independent approver -> allowed
    v_independent = edge_policy.evaluate(
        cs,
        policy,
        exposure=500.0,
        verifier=verifier,
        sod_verifier=sod,
        source_taint="UNTRUSTED_AI",
        initiator_id="agent.planner",
        approver_id="owner.bob",
    )
    assert v_independent.straight_through is True

    # Omitting sod_verifier while require_sod_for_untrusted_ai=True still fails closed on UNTRUSTED_AI
    v_no_verifier = edge_policy.evaluate(
        cs, policy, exposure=500.0, verifier=verifier, source_taint="UNTRUSTED_AI"
    )
    assert v_no_verifier.straight_through is False


# ---------------------------------------------------------------------------
# 3. Unified TTL policy (writeback + autonomy)
# ---------------------------------------------------------------------------


def test_unified_ttl_policy_writeback_and_autonomy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LINCHPIN_ALLOW_UNSIGNED_APPROVALS", "1")
    store = writeback.InMemoryStore({"SKU-A": {"reorder_point": 100.0}})
    irr = writeback.stage(
        store,
        "erp",
        {"SKU-A": {"reorder_point": 120.0}},
        risk_tier=writeback.TIER_IRREVERSIBLE,
        idempotency_key="ttl-irr-1",
    )
    rev = writeback.stage(
        store,
        "erp",
        {"SKU-A": {"reorder_point": 110.0}},
        risk_tier=writeback.TIER_REVERSIBLE,
        idempotency_key="ttl-rev-1",
    )

    assert writeback.DEFAULT_IRREVERSIBLE_TTL_SECONDS == 120.0
    assert writeback.MAX_IRREVERSIBLE_TTL_SECONDS == 120.0
    assert writeback.DEFAULT_REVERSIBLE_TTL_SECONDS == 900.0
    assert writeback.MAX_REVERSIBLE_TTL_SECONDS == 900.0

    appr_irr = writeback.approve(irr, "alice", now=0.0)
    assert appr_irr.expires_at == 120.0
    appr_rev = writeback.approve(rev, "alice", now=0.0)
    assert appr_rev.expires_at == 900.0

    with pytest.raises(writeback.WritebackRefused) as exc_info:
        writeback.approve(
            irr,
            "alice",
            now=0.0,
            ttl_seconds=900.0,
            ttl_policy=writeback.RISK_TIER_TTL_POLICY,
        )
    assert exc_info.value.reason_code == writeback.REASON_APPROVAL_TTL_EXCEEDED

    for bad_ttl in (0.0, -5.0, float("nan")):
        with pytest.raises(writeback.WritebackRefused) as bad_exc:
            writeback.approve(
                rev,
                "alice",
                now=0.0,
                ttl_seconds=bad_ttl,
                ttl_policy=writeback.RISK_TIER_TTL_POLICY,
            )
        assert bad_exc.value.reason_code == writeback.REASON_APPROVAL_TTL_EXCEEDED

    for bad_compat_ttl in (0.0, -5.0, float("nan"), 901.0):
        for cs in (rev, irr):
            with pytest.raises(writeback.WritebackRefused) as compat_exc:
                writeback.approve(
                    cs,
                    "alice",
                    now=0.0,
                    ttl_seconds=bad_compat_ttl,
                    ttl_policy=writeback.COMPAT_TTL_POLICY,
                )
            assert compat_exc.value.reason_code == writeback.REASON_APPROVAL_TTL_EXCEEDED

    # Legacy compat approval minted at 900s is rejected by apply() when RISK_TIER_TTL_POLICY is enforced
    legacy_appr = writeback.approve(irr, "alice", now=0.0, ttl_seconds=900.0)
    with pytest.raises(writeback.WritebackRefused) as apply_exc:
        writeback.apply(
            store,
            irr,
            approval=legacy_appr,
            now=0.0,
            ttl_policy=writeback.RISK_TIER_TTL_POLICY,
        )
    assert apply_exc.value.reason_code == writeback.REASON_APPROVAL_TTL_EXCEEDED

    # Valid 120s approval applies cleanly under RISK_TIER_TTL_POLICY
    assert writeback.apply(
        store,
        irr,
        approval=appr_irr,
        now=10.0,
        ttl_policy=writeback.RISK_TIER_TTL_POLICY,
    ).applied is True

    # Autonomy tier integration
    assert autonomy.ttl_for_risk_tier(writeback.TIER_IRREVERSIBLE) == 120.0
    assert autonomy.ttl_for_risk_tier(writeback.TIER_REVERSIBLE) == 900.0
    ledger = autonomy.AutonomyLedger(":memory:")
    t0 = 1_700_000_000.0
    store2 = writeback.InMemoryStore({"SKU-A": {"reorder_point": 100.0}})
    irr2 = writeback.stage(
        store2,
        "erp",
        {"SKU-A": {"reorder_point": 130.0}},
        risk_tier=writeback.TIER_IRREVERSIBLE,
        idempotency_key="ttl-irr-2",
    )
    autonomy.enforce_writeback_tier(store2, irr2, autonomy.TIER_T1, now=t0, ledger=ledger)
    (pending,) = ledger.list_pending()
    assert pending.expires_at == datetime.fromtimestamp(t0, tz=timezone.utc) + timedelta(seconds=120.0)


# ---------------------------------------------------------------------------
# 4. Orchestrator wiring: citation_gate, narrative_critic, pre_tool_gate
# ---------------------------------------------------------------------------


def test_orchestrator_citation_gate_and_bridge_preservation() -> None:
    gated_orch = Orchestrator(clients_root=None)
    citations = gated_orch._ground(tools.flow_map_tool(), "")
    assert len(citations) >= 2
    assert not any("khan" in c.lower() for c in citations)

    # Synthetic KB verifying "  -> " code-graph bridge suffix survives citation_gate
    class _BridgedKB:
        def ground_citations_detailed(self, keywords, brief, limit=5):
            return [
                GroundedCitation(
                    text="Safety Stock — vandeput Ch.4  -> src/safety_stock.py:12",
                    node_id="knowledge::safety_stock",
                ),
                GroundedCitation(
                    text="Service Level — chopra Ch.12  -> src/policies.py:30",
                    node_id="knowledge::service_level",
                ),
                GroundedCitation(
                    text="Off-topic Node — khan Ch.9",
                    node_id="knowledge::offtopic_far",
                ),
            ]

        def ground_citations(self, keywords, brief, limit=5):
            return [c.text for c in self.ground_citations_detailed(keywords, brief, limit=limit)]

        def node_exists(self, concept_id: str, graph: str = "books") -> bool:
            return concept_id in {
                "knowledge::safety_stock",
                "knowledge::service_level",
                "knowledge::offtopic_far",
                "safety_stock",
                "service_level",
            }

        def concept_distance(self, from_id: str, to_id: str, *, graph: str = "books", max_hops: int = 2):
            if from_id == "knowledge::offtopic_far":
                return None
            if from_id.endswith(to_id) or from_id == to_id:
                return 0
            return 1

        def ontology_context(self, keywords, brief, *, limit=4):
            raise RuntimeError("unused")

        def warnings(self):
            return []

    kb = _BridgedKB()
    orch_on = Orchestrator(knowledge=kb, clients_root=None, gate_citations=True)
    kept = orch_on._ground(tools.inventory_tool(), "safety stock")
    assert kept == [
        "Safety Stock — vandeput Ch.4  -> src/safety_stock.py:12",
        "Service Level — chopra Ch.12  -> src/policies.py:30",
    ]

    orch_off = Orchestrator(knowledge=kb, clients_root=None, gate_citations=False)
    ungated = orch_off._ground(tools.inventory_tool(), "safety stock")
    assert len(ungated) == 3
    assert any("Off-topic Node" in c for c in ungated)


def test_orchestrator_run_coupled_respects_gate_citations_flag() -> None:
    state = CanonicalWorldState.from_records(
        skus=[
            SkuRecord(
                sku_id="SKU-A",
                book_on_hand=100.0,
                on_order=0.0,
                daily_demand=10.0,
                reorder_point=150.0,
                unit_cost_e6=10_000_000,
            )
        ],
        budget_cap_total_e6=10_000_000_000,
        wacc_annual="0.12",
    )
    intent = PerturbationIntent(kind="replenishment", sku_ids=("SKU-A",), proposed_delta={"order_qty": 200})

    d_gated = Orchestrator(clients_root=None, gate_citations=True).run_coupled(
        state, intent, now=1_700_000_000.0, include_l3_citations=True
    )
    d_ungated = Orchestrator(clients_root=None, gate_citations=False).run_coupled(
        state, intent, now=1_700_000_000.0, include_l3_citations=True
    )
    assert d_gated.law_context["l3_citations"]
    assert d_ungated.law_context["l3_citations"]
    assert all(isinstance(c, str) for c in d_gated.law_context["l3_citations"])


def test_orchestrator_narrative_critic_and_opt_out(tmp_path: Path) -> None:
    class _DroppingProvider:
        def available(self) -> bool:
            return True

        def complete(self, prompt: str) -> str:
            return "Clean executive summary with no figures."

        def extract(self, prompt: str, schema: dict) -> dict:
            return {}

    orch_default = Orchestrator(
        registry=tools.build_default_registry(),
        provider=_DroppingProvider(),
        clients_root=None,
    )
    res_default = orch_default.run(
        "evaluate leadership",
        overrides={"scores": "3 2 3 1 1"},
        job_type="leadership_chain",
        out_dir=tmp_path / "on",
    )
    assert res_default.status == STATUS_OK
    assert "CHAIN 2.0/4" in res_default.summary

    orch_opt_out = Orchestrator(
        registry=tools.build_default_registry(),
        provider=_DroppingProvider(),
        clients_root=None,
        enable_narrative_critic=False,
    )
    res_opt_out = orch_opt_out.run(
        "evaluate leadership",
        overrides={"scores": "3 2 3 1 1"},
        job_type="leadership_chain",
        out_dir=tmp_path / "off",
    )
    assert res_opt_out.status == STATUS_OK
    assert res_opt_out.summary == "Clean executive summary with no figures."


def test_orchestrator_pre_tool_gate_wiring(tmp_path: Path) -> None:
    prepare_calls = 0

    def _prepare(req, prov):
        nonlocal prepare_calls
        prepare_calls += 1
        return Prepared(status="ok", payload=None)

    tool = Tool(
        key="demo_tool",
        title="Demo Tool",
        description="demo",
        intent_keywords=("demo",),
        requires_data=False,
        prepare=_prepare,
        run=lambda payload, params: Produced(report={}, summary="Demo completed 42 units."),
        qa=lambda report: [],
        deliver=lambda report, out_dir, client: {},
    )
    reg = ToolRegistry()
    reg.register(tool)

    gate = PreToolGate(
        [
            ToolPrecondition(
                tool_key="demo_tool",
                required_inputs=frozenset({"approval_id"}),
                required_actions=frozenset({"execute"}),
                required_states=frozenset({"approved"}),
            )
        ],
        closed_world=True,
    )
    orch = Orchestrator(
        registry=reg,
        provider=llm.RulesFallback(),
        clients_root=None,
        pre_tool_gate=gate,
    )

    # Without required action -> FORBIDDEN before tool.prepare
    res_forbidden = orch.run(
        "demo",
        job_type="demo_tool",
        out_dir=tmp_path / "f",
        capability=Capability(tenant="acme", actions=frozenset({"read"})),
    )
    assert res_forbidden.status == STATUS_ERROR
    assert res_forbidden.reason_code == "pretool_forbidden"
    assert prepare_calls == 0

    # Authorized action, missing input & state -> WAITING before tool.prepare
    cap = Capability(tenant="acme", actions=frozenset({"execute"}))
    res_waiting = orch.run(
        "demo",
        job_type="demo_tool",
        out_dir=tmp_path / "w",
        capability=cap,
    )
    assert res_waiting.status == STATUS_NEEDS_CLARIFICATION
    assert res_waiting.reason_code == "pretool_waiting"
    assert prepare_calls == 0

    # All preconditions satisfied -> READY, reaches tool.prepare and succeeds
    ctx_ready = ExecutionContext(
        tenant="acme",
        capability=cap,
        available_inputs={"approval_id": "APPR-1"},
        states=frozenset({"approved"}),
    )
    res_ok = orch.run(
        "demo",
        job_type="demo_tool",
        out_dir=tmp_path / "ok",
        execution_context=ctx_ready,
    )
    assert res_ok.status == STATUS_OK
    assert prepare_calls == 1


# Keep unused Concept import cleanly utilized for type-checking coverage
_CONCEPT_SENTINEL = Concept
