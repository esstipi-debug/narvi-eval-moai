"""TDD tests for Slice 1: Shared Autonomy T1-T3, Agent Fleet Telemetry & PreToolGate Canary Fence."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

from nosilo_core import autonomy as core_autonomy
from nosilo_core import writeback
from nosilo_core.access import Capability
from nosilo_core.tool_gate import ExecutionContext, GateVerdict, PreToolGate, ToolPrecondition


def _load_mellon_envelope_validator():
    """Load public MIT event-envelope/1 reference verifier directly (no private cross-import)."""
    ref = Path(
        os.environ.get("NARVI_MELLON_CONTRACT_PATH")
        or (Path(__file__).resolve().parents[2] / "contracts" / "event-envelope" / "envelope.py")
    )
    if not ref.is_file():
        pytest.skip("Reference envelope.py not found on disk")
    spec = importlib.util.spec_from_file_location("mellon_envelope_ref", ref)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. PreToolGate fail-closed canary=True write-block
# ---------------------------------------------------------------------------


def _erp_write_gate() -> tuple[PreToolGate, Capability]:
    gate = PreToolGate(
        [
            ToolPrecondition(
                tool_key="odoo_create_po",
                required_inputs=frozenset({"sku", "qty"}),
                required_actions=frozenset({"write"}),
            ),
            ToolPrecondition(
                tool_key="sting_canary_sandbox",
                required_inputs=frozenset({"sku"}),
                required_actions=frozenset({"simulate"}),
                allows_canary=True,
            ),
        ]
    )
    cap = Capability(tenant="t1", actions=frozenset({"write", "simulate"}))
    return gate, cap


def test_pretool_gate_blocks_canary_context_on_write_tool() -> None:
    gate, cap = _erp_write_gate()
    ctx = ExecutionContext(
        tenant="t1",
        capability=cap,
        available_inputs={"sku": "SKU-1", "qty": 100},
        is_canary=True,
    )
    decision = gate.evaluate("odoo_create_po", ctx)
    assert decision.verdict is GateVerdict.FORBIDDEN
    assert decision.reason_code == "canary_write_blocked"


def test_pretool_gate_blocks_canary_kwarg_and_args_and_state() -> None:
    gate, cap = _erp_write_gate()
    base_ctx = ExecutionContext(
        tenant="t1",
        capability=cap,
        available_inputs={"sku": "SKU-1", "qty": 100},
    )

    d_kwarg = gate.evaluate("odoo_create_po", base_ctx, canary=True)
    assert d_kwarg.verdict is GateVerdict.FORBIDDEN
    assert d_kwarg.reason_code == "canary_write_blocked"

    d_args = gate.evaluate("odoo_create_po", base_ctx, args={"canary": True})
    assert d_args.verdict is GateVerdict.FORBIDDEN
    assert d_args.reason_code == "canary_write_blocked"

    state_ctx = ExecutionContext(
        tenant="t1",
        capability=cap,
        available_inputs={"sku": "SKU-1", "qty": 100},
        states=frozenset({"canary"}),
    )
    d_state = gate.evaluate("odoo_create_po", state_ctx)
    assert d_state.verdict is GateVerdict.FORBIDDEN
    assert d_state.reason_code == "canary_write_blocked"


def test_pretool_gate_allows_canary_only_on_explicit_sandbox_tool() -> None:
    gate, cap = _erp_write_gate()
    ctx = ExecutionContext(
        tenant="t1",
        capability=cap,
        available_inputs={"sku": "SKU-1"},
        is_canary=True,
    )
    decision = gate.evaluate("sting_canary_sandbox", ctx)
    assert decision.verdict is GateVerdict.READY


# ---------------------------------------------------------------------------
# 2. Shared Autonomy T1-T3 enforcement & 120s irreversible TTL parity
# ---------------------------------------------------------------------------


def test_shared_autonomy_ttl_parity_120s_irreversible() -> None:
    assert core_autonomy.resolve_risk_tier_ttl(writeback.TIER_IRREVERSIBLE) == 120.0
    assert core_autonomy.resolve_risk_tier_ttl(writeback.TIER_REVERSIBLE) == 900.0
    with pytest.raises(writeback.WritebackRefused):
        core_autonomy.resolve_risk_tier_ttl(writeback.TIER_IRREVERSIBLE, ttl_seconds=121.0)


def test_shared_autonomy_t1_downgrades_irreversible_to_pending_120s() -> None:
    dec = core_autonomy.enforce_tier_policy(
        core_autonomy.TIER_T1,
        risk_tier=writeback.TIER_IRREVERSIBLE,
        summary="Release PO-900 to vendor",
        action_label="approve_po",
        target="odoo:po",
        record_id="rec-1",
    )
    assert dec.status == core_autonomy.STATUS_PENDING
    assert dec.requires_human_signature is True
    assert dec.ttl_seconds == 120.0
    assert dec.reason_code == "t1_irreversible_downgraded_to_t2"


def test_shared_autonomy_t1_allows_reversible_t2_stages_t3_escalates() -> None:
    d1 = core_autonomy.enforce_tier_policy(
        core_autonomy.TIER_T1,
        risk_tier=writeback.TIER_REVERSIBLE,
        summary="Update safety stock draft",
        action_label="apply_draft",
        target="excel:plan",
    )
    assert d1.status == core_autonomy.STATUS_AUTO_EXECUTED
    assert d1.requires_human_signature is False

    d2 = core_autonomy.enforce_tier_policy(
        core_autonomy.TIER_T2,
        risk_tier=writeback.TIER_IRREVERSIBLE,
        summary="Confirm vendor PO",
        action_label="approve_po",
        target="odoo:po",
        record_id="rec-2",
    )
    assert d2.status == core_autonomy.STATUS_PENDING
    assert d2.requires_human_signature is True
    assert d2.ttl_seconds == 120.0

    d3 = core_autonomy.enforce_tier_policy(
        core_autonomy.TIER_T3,
        risk_tier=writeback.TIER_IRREVERSIBLE,
        summary="Override chartered spend cap",
        action_label="escalate_cfo",
        target="odoo:po",
    )
    assert d3.status == core_autonomy.STATUS_ESCALATED
    assert d3.escalated is True
    assert d3.requires_human_signature is True


def test_shared_autonomy_blocks_canary_external_write_even_at_t1() -> None:
    dec = core_autonomy.enforce_tier_policy(
        core_autonomy.TIER_T1,
        risk_tier=writeback.TIER_REVERSIBLE,
        summary="Canary PO draft",
        action_label="apply_draft",
        target="odoo:po",
        canary=True,
    )
    assert dec.status == core_autonomy.STATUS_REJECTED
    assert dec.reason_code == "canary_write_blocked"
    assert dec.requires_human_signature is True


def test_shared_autonomy_rejects_unknown_tier_fail_closed() -> None:
    with pytest.raises(ValueError, match="tier"):
        core_autonomy.enforce_tier_policy(
            "T99",
            risk_tier="analysis",
            summary="bad tier",
            action_label="noop",
            target="none",
        )


# ---------------------------------------------------------------------------
# 3. Uniform Per-Agent Fleet Telemetry (integer/bps-only + event-envelope/1)
# ---------------------------------------------------------------------------


def test_agent_fleet_telemetry_integer_bps_and_mellon_envelope_validation(tmp_path: Path) -> None:
    ledger = core_autonomy.AgentTelemetryLedger(
        token_budgets={"scm-agent": 5000, "mcp-external": 2000}
    )
    ledger.record(
        agent_id="scm-agent",
        producer="kern",
        tier="T2",
        outcome="accepted",
        prompt_tokens=1000,
        completion_tokens=400,
        cost_micro_usd=12500,
        latency_ms=420,
        unwind_cost_minor=0,
    )
    ledger.record(
        agent_id="scm-agent",
        producer="kern",
        tier="T2",
        outcome="overridden",
        prompt_tokens=1200,
        completion_tokens=300,
        cost_micro_usd=14000,
        latency_ms=580,
        unwind_cost_minor=0,
    )
    ledger.record(
        agent_id="mcp-external",
        producer="kern",
        tier="T2",
        outcome="unwound",
        prompt_tokens=1800,
        completion_tokens=600,
        cost_micro_usd=28000,
        latency_ms=910,
        unwind_cost_minor=45000,
    )

    summaries = {s.agent_id: s for s in ledger.summarize_fleet()}
    scm = summaries["scm-agent"]
    assert scm.total_proposals == 2
    assert scm.accept_rate_bps == 5000
    assert scm.override_rate_bps == 5000
    assert scm.unwind_rate_bps == 0
    assert scm.total_tokens == 2900
    assert scm.avg_latency_ms == 500
    assert scm.budget_exceeded is False

    ext = summaries["mcp-external"]
    assert ext.total_proposals == 1
    assert ext.unwind_rate_bps == 10000
    assert ext.total_unwind_cost_minor == 45000
    assert ext.budget_exceeded is True  # 2400 > 2000

    # Emit event-envelope/1 stream and verify fail-closed with Mellon's reference validator!
    envelopes = ledger.to_event_envelopes(
        producer="kern",
        stream="agent-fleet",
        occurred_at="2026-12-08T10:00:00Z",
    )
    assert len(envelopes) == 2
    kinds_by_agent = {e["payload"]["agent_id"]: e["kind"] for e in envelopes}
    assert kinds_by_agent["scm-agent"] == "record"
    assert kinds_by_agent["mcp-external"] == "alert"

    out_file = tmp_path / "agent_fleet.jsonl"
    from nosilo_core.sobre import escribir_jsonl

    escribir_jsonl(out_file, envelopes)

    mellon_env = _load_mellon_envelope_validator()
    loaded = mellon_env.read_jsonl(out_file)
    stream_errors = mellon_env.verify_stream(loaded)
    assert stream_errors == [], f"Mellon envelope verifier rejected stream: {stream_errors}"


def test_agent_fleet_telemetry_rejects_floats() -> None:
    ledger = core_autonomy.AgentTelemetryLedger()
    with pytest.raises(TypeError):
        ledger.record(
            agent_id="scm-agent",
            producer="kern",
            tier="T1",
            outcome="accepted",
            prompt_tokens=100.5,  # type: ignore[arg-type]
            completion_tokens=50,
            cost_micro_usd=1000,
            latency_ms=100,
        )
