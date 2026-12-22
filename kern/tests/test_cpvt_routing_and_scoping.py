"""Frozen 3-stratum benchmark and contract tests for CPVT routing & tool pre-scoping."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace

from nosilo_core import llm
from nosilo_core.access import Capability
from nosilo_core.tool_gate import ExecutionContext, GateVerdict, PreToolGate, ToolPrecondition, replan_step
from scm_agent import intent, tools
from scm_agent.modes import INVENTORY, SCM, build_registry

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "intent_routing_benchmark_v1.json"


def _load_benchmark() -> tuple[dict, str]:
    raw = FIXTURE_PATH.read_bytes()
    return json.loads(raw.decode("utf-8")), hashlib.sha256(raw).hexdigest()


def _oracle_provider_for(expected_tool: str):
    """Candidate-constrained oracle: returns expected_tool iff present in prompt's Capabilities list."""

    class _OracleProvider:
        def __init__(self) -> None:
            self.last_prompt = ""

        def available(self) -> bool:
            return True

        def complete(self, prompt: str) -> str:
            return ""

        def extract(self, prompt: str, schema: dict) -> dict:
            self.last_prompt = prompt
            listed = set(re.findall(r"^- ([a-z0-9_]+):", prompt, flags=re.MULTILINE))
            if expected_tool in listed:
                return {"job_type": expected_tool}
            return {"job_type": ""}

    return _OracleProvider()


def test_frozen_benchmark_integrity_and_three_strata():
    data, sha = _load_benchmark()
    briefs = data["briefs"]
    assert len(sha) == 64
    assert len(briefs) == 54

    counts = {"unambiguous": 0, "regime_a_tie": 0, "regime_b_zero_hit": 0}
    reg = tools.build_default_registry()
    for row in briefs:
        stratum = row["stratum"]
        counts[stratum] += 1
        ranked = reg.match(row["brief"])
        top_t, top_s = ranked[0]
        _, sec_s = ranked[1]
        scores = {t.key: s for t, s in ranked}
        if stratum == "unambiguous":
            assert top_s >= 1 and top_s > sec_s and top_t.key == row["expected_tool"]
        elif stratum == "regime_a_tie":
            assert top_s >= 1 and top_s == sec_s and scores[row["expected_tool"]] > 0
        else:
            assert top_s == 0.0

    assert counts == {"unambiguous": 18, "regime_a_tie": 18, "regime_b_zero_hit": 18}


def test_two_regime_prescoping_defeats_naive_slice_and_meets_ab_gates():
    data, _ = _load_benchmark()
    briefs = data["briefs"]
    reg = build_registry(SCM, tools.build_default_registry())

    full_catalog_chars = len("\n".join(f"- {t.key}: {t.description}" for t in reg.list()))
    assert full_catalog_chars == 15325

    naive_regime_b_hits = 0
    cand_regime_b_hits = 0
    cand_regime_a_hits = 0
    baseline_correct = 0
    candidate_correct = 0
    regime_a_chars: list[int] = []
    fallback_chars: list[int] = []

    for row in briefs:
        ranked = reg.match(row["brief"])
        exp = row["expected_tool"]

        # Baseline: unmodified full catalog when rules do not unambiguously decide
        top_t, top_s = ranked[0]
        _, sec_s = ranked[1]
        if top_s >= 1 and top_s > sec_s:
            if top_t.key == exp:
                baseline_correct += 1
        else:
            # Unmodified _llm_classify had all 61 tools
            baseline_correct += 1

        # Candidate: deterministic two-regime scoping + oracle constrained to scoped prompt
        sel = intent.select_candidates(row["brief"], reg, ranked)
        sys_p, usr_p = intent.build_classify_prompt(row["brief"], sel)
        prompt_chars = len(sys_p) + len(usr_p)
        cand_keys = {t.key for t in sel.tools}

        if row["stratum"] == "regime_a_tie":
            assert sel.regime == intent.REGIME_A_TIE
            assert len(sel.tools) <= intent.DEFAULT_MAX_CANDIDATES
            regime_a_chars.append(prompt_chars)
            fallback_chars.append(prompt_chars)
            if exp in cand_keys:
                cand_regime_a_hits += 1

        if row["stratum"] == "regime_b_zero_hit":
            if exp in {t.key for t, _ in ranked[:12]}:
                naive_regime_b_hits += 1
            if exp in cand_keys:
                cand_regime_b_hits += 1
            fallback_chars.append(prompt_chars)

        oracle = _oracle_provider_for(exp)
        res = intent.classify(row["brief"], reg, oracle)
        if res.job_type == exp:
            candidate_correct += 1

    # 1. Prove naive ranked[:12] collapses on Regime B (<50% recall), while candidate achieves >=98%
    assert naive_regime_b_hits / 18 < 0.50
    assert cand_regime_b_hits / 18 >= 0.98
    assert cand_regime_a_hits == 18

    # 2. Overall Top-1 accuracy >= baseline
    assert candidate_correct >= baseline_correct

    # 3. Regime A fallback input size reduction >= 70% vs 15,325-char baseline
    avg_regime_a_chars = sum(regime_a_chars) / len(regime_a_chars)
    token_drop_ratio = 1.0 - (avg_regime_a_chars / full_catalog_chars)
    assert token_drop_ratio >= 0.70

    # 4. Effective net CPVT reduction >= 60% across all 36 fallback calls (including cache write overhead)
    baseline_usd_1k = 1000 * llm.estimate_call_cost_usd(
        llm.DEFAULT_MODEL,
        input_tokens=round((full_catalog_chars + 160) / 4),
        output_tokens=20,
    )
    avg_fallback_in_tok = round((sum(fallback_chars) / len(fallback_chars)) / 4)
    # Conservative: even if EVERY fallback incurs 1.25x cold cache write on system catalog
    candidate_cold_usd_1k = 1000 * llm.estimate_call_cost_usd(
        llm.FAST_MODEL,
        input_tokens=30,
        cache_creation_tokens=avg_fallback_in_tok,
        output_tokens=20,
    )
    cpvt_drop_ratio = 1.0 - (candidate_cold_usd_1k / baseline_usd_1k)
    assert cpvt_drop_ratio >= 0.60


def test_generic_supply_chain_brief_fails_open_to_compact_catalog():
    reg = build_registry(SCM, tools.build_default_registry())
    sel = intent.select_candidates("help me with my supply chain", reg, reg.match("help me with my supply chain"))
    assert sel.regime == intent.REGIME_B_COMPACT_FALLBACK
    assert sel.compact_mode is True
    assert len(sel.tools) == len(reg.list())
    sys_p, usr_p = intent.build_classify_prompt("help me with my supply chain", sel)
    assert len(sys_p) + len(usr_p) < 4000


def test_inventory_mode_small_registry_preserves_all_eight_tools():
    inv_reg = build_registry(INVENTORY, tools.build_default_registry())
    sel = intent.select_candidates("some ambiguous request", inv_reg, inv_reg.match("some ambiguous request"))
    assert len(sel.tools) == 8
    assert sel.compact_mode is False


def test_claude_provider_cpvt_routing_cache_and_explicit_override():
    captured_calls: list[dict] = []

    class _FakeMessages:
        def create(self, **kwargs):
            captured_calls.append(kwargs)
            return SimpleNamespace(content=[SimpleNamespace(type="text", text='{"job_type": "pricing"}')])

    class _FakeClient:
        def __init__(self) -> None:
            self.messages = _FakeMessages()

    routed = llm.ClaudeProvider(api_key="sk-test")
    routed._client = _FakeClient()

    out = routed.extract_for_task(
        "Request:\nmargin",
        {"type": "object"},
        task=llm.TASK_CLASSIFY,
        system="Capabilities:\n- pricing: margin",
    )
    assert out == {"job_type": "pricing"}
    c_call = captured_calls[-1]
    assert c_call["model"] == llm.FAST_MODEL
    assert c_call["output_config"] == {"effort": "low"}
    assert c_call["system"][0]["cache_control"] == {"type": "ephemeral"}

    rewritten = llm.narrative_rewrite(routed, "CHAIN 2.0/4", "Leadership")
    assert rewritten
    r_call = captured_calls[-1]
    assert r_call["model"] == llm.FAST_MODEL
    assert r_call["output_config"] == {"effort": "low"}
    assert r_call["system"][0]["cache_control"] == {"type": "ephemeral"}

    deep_target = routed.route_for_task(llm.TASK_DEEP)
    assert deep_target.model == llm.DEFAULT_MODEL
    assert deep_target.effort == "high"

    # Explicit model pin preserves model override across tasks
    pinned = llm.ClaudeProvider(api_key="sk-test", model="claude-custom-pin")
    assert pinned.route_for_task(llm.TASK_CLASSIFY).model == "claude-custom-pin"

    # Unconfigured env still returns RulesFallback
    assert isinstance(llm.get_provider(api_key=""), llm.RulesFallback)


def test_pretool_gate_monotonicity_unchanged_after_routing_and_scoping():
    gate = PreToolGate(
        [ToolPrecondition(tool_key="pricing", required_actions=frozenset({"read"}))],
        closed_world=True,
    )
    cap = Capability(tenant="acme", actions=frozenset({"read"}))
    ctx = ExecutionContext(tenant="acme", capability=cap)
    ctx_after = replan_step("pricing", ctx)
    assert ctx_after.capability == ctx.capability

    assert gate.evaluate("unknown_tool", ctx_after).verdict == GateVerdict.FORBIDDEN
    assert gate.evaluate("pricing", ctx_after, has_untrusted_ai_taint=True).verdict == GateVerdict.FORBIDDEN
    assert gate.evaluate("pricing", ctx_after).verdict == GateVerdict.READY
