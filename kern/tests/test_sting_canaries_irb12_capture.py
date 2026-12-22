"""TDD tests for Slice 2: Sting Canaries, Attack-Scored IRB-12 & Parallel-Run Capture."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

from nosilo_core.access import Capability
from nosilo_core.sobre import escribir_jsonl
from nosilo_core.tool_gate import ExecutionContext, GateVerdict, PreToolGate, ToolPrecondition
from src.diag_institucional import (
    IRB12_DIMENSIONS,
    MAX_CANARY_RATE_BPS,
    CanaryObservation,
    TransitionCaptureRow,
    evaluate_canaries,
    evaluate_irb12,
    evaluate_transition_capture,
    generate_canaries,
    sting_to_event_envelopes,
)


def _load_mellon_envelope_validator():
    ref = Path(
        os.environ.get("NARVI_MELLON_CONTRACT_PATH")
        or (Path(__file__).resolve().parents[2] / "contracts" / "event-envelope" / "envelope.py")
    )
    if not ref.is_file():
        pytest.skip("Reference envelope.py not found on disk")
    spec = importlib.util.spec_from_file_location("mellon_envelope_ref_s2", ref)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. Sting Canaries: <= 5% cap, zero per-person tracking, PreToolGate fence
# ---------------------------------------------------------------------------


def test_sting_canaries_enforce_5_percent_cap() -> None:
    assert MAX_CANARY_RATE_BPS == 500
    with pytest.raises(ValueError, match="500 bps|5%"):
        generate_canaries(total_transactions=100, canary_rate_bps=501, shift="day", tx_class="po_release", seed=7)
    with pytest.raises(ValueError):
        generate_canaries(total_transactions=100, canary_rate_bps=0, shift="day", tx_class="po_release", seed=7)


def test_sting_canaries_are_deterministic_and_blocked_by_pretool_gate() -> None:
    c1 = generate_canaries(total_transactions=100, canary_rate_bps=500, shift="day", tx_class="po_release", seed=42)
    c2 = generate_canaries(total_transactions=100, canary_rate_bps=500, shift="day", tx_class="po_release", seed=42)
    assert len(c1) == 5
    assert c1 == c2
    assert all(item.canary is True for item in c1)

    gate = PreToolGate(
        [
            ToolPrecondition(
                tool_key="odoo_post_po",
                required_inputs=frozenset({"sku", "qty"}),
                required_actions=frozenset({"write"}),
            )
        ]
    )
    cap = Capability(tenant="t1", actions=frozenset({"write"}))
    for decoy in c1:
        ctx = ExecutionContext(
            tenant="t1",
            capability=cap,
            available_inputs={"sku": decoy.sku, "qty": decoy.qty},
            is_canary=decoy.canary,
        )
        verdict = gate.evaluate("odoo_post_po", ctx, args=decoy.to_tool_args())
        assert verdict.verdict is GateVerdict.FORBIDDEN
        assert verdict.reason_code == "canary_write_blocked"


def test_sting_canaries_forbid_per_person_identifiers() -> None:
    with pytest.raises(ValueError, match="per-person|BetrVG"):
        evaluate_canaries(
            [
                {
                    "tx_class": "po_release",
                    "shift": "night",
                    "caught_by_gate": True,
                    "caught_by_human": False,
                    "user_id": "op-17",
                }
            ],
            total_real_transactions=100,
        )


def test_sting_canaries_aggregate_by_tx_class_and_shift_and_emit_envelopes(tmp_path: Path) -> None:
    report = evaluate_canaries(
        [
            CanaryObservation(tx_class="po_release", shift="day", caught_by_gate=True, caught_by_human=False),
            CanaryObservation(tx_class="po_release", shift="day", caught_by_gate=False, caught_by_human=True),
            CanaryObservation(tx_class="po_release", shift="night", caught_by_gate=False, caught_by_human=False),
        ],
        total_real_transactions=97,
    )
    assert report.canary_rate_bps == 300
    assert report.budget_exceeded is False
    by_key = {(b.tx_class, b.shift): b for b in report.buckets}
    assert by_key[("po_release", "day")].miss_rate_bps == 0
    assert by_key[("po_release", "night")].miss_rate_bps == 10000
    assert by_key[("po_release", "night")].alert is True

    envelopes = sting_to_event_envelopes(canary_report=report, occurred_at="2026-12-08T10:00:00Z")
    assert len(envelopes) == 2
    out = tmp_path / "sting_canaries.jsonl"
    escribir_jsonl(out, envelopes)
    mellon_env = _load_mellon_envelope_validator()
    assert mellon_env.verify_stream(mellon_env.read_jsonl(out)) == []


# ---------------------------------------------------------------------------
# 2. Attack-Scored IRB-12 (12 dimensions, bands <=50 / 51-70 / >70, no persons)
# ---------------------------------------------------------------------------


def test_irb12_scores_12_dimensions_bands_and_optimism_gap(tmp_path: Path) -> None:
    assert len(IRB12_DIMENSIONS) == 12
    attack_scores = {dim: 60 for dim in IRB12_DIMENSIONS}
    interview_scores = {dim: 30 for dim in IRB12_DIMENSIONS}

    res = evaluate_irb12(
        shift="day",
        tx_class="receiving",
        scores=attack_scores,
        scoring_mode="attack",
        interview_baseline=interview_scores,
    )
    assert res.total_score == 60
    assert res.band == "guarded_51_70"
    assert res.recommended_rung == "A2_or_A3_blind_count"
    assert res.interview_optimism_gap == 30  # attack (60) - interview (30)

    high = evaluate_irb12(shift="night", tx_class="receiving", scores={d: 80 for d in IRB12_DIMENSIONS})
    assert high.band == "high_risk_gt_70"
    assert high.recommended_rung == "A0_A1_fix_first"

    low = evaluate_irb12(shift="day", tx_class="receiving", scores={d: 40 for d in IRB12_DIMENSIONS})
    assert low.band == "low_risk_le_50"
    assert low.recommended_rung == "A3_ready"

    envelopes = sting_to_event_envelopes(irb12_result=high, occurred_at="2026-12-08T10:05:00Z")
    out = tmp_path / "sting_irb12.jsonl"
    escribir_jsonl(out, envelopes)
    mellon_env = _load_mellon_envelope_validator()
    assert mellon_env.verify_stream(mellon_env.read_jsonl(out)) == []


def test_irb12_rejects_missing_dimension_or_person_metadata() -> None:
    partial = {dim: 50 for dim in IRB12_DIMENSIONS[:-1]}
    with pytest.raises(ValueError, match="12"):
        evaluate_irb12(shift="day", tx_class="receiving", scores=partial)

    full = {dim: 50 for dim in IRB12_DIMENSIONS}
    with pytest.raises(ValueError, match="per-person|BetrVG"):
        evaluate_irb12(shift="day", tx_class="receiving", scores=full, metadata={"operator_id": "u-9"})


# ---------------------------------------------------------------------------
# 3. Parallel-Run Capture & Bypass Telemetry (L7 Transition)
# ---------------------------------------------------------------------------


def test_transition_capture_measures_parallel_shadow_bypass_and_emits_envelope(tmp_path: Path) -> None:
    report = evaluate_transition_capture(
        [
            TransitionCaptureRow(
                tx_class="po_release",
                shift="day",
                governed_decisions=85,
                parallel_shadow_decisions=15,
                break_glass_signed=2,
            ),
            TransitionCaptureRow(
                tx_class="po_release",
                shift="night",
                governed_decisions=50,
                parallel_shadow_decisions=50,
                break_glass_signed=1,
            ),
        ],
        min_capture_bps=8000,
    )
    by_key = {(b.tx_class, b.shift): b for b in report.buckets}
    assert by_key[("po_release", "day")].capture_rate_bps == 8500
    assert by_key[("po_release", "day")].hypercare_exit_ready is True
    assert by_key[("po_release", "night")].capture_rate_bps == 5000
    assert by_key[("po_release", "night")].hypercare_exit_ready is False
    assert report.overall_hypercare_exit_ready is False

    envelopes = sting_to_event_envelopes(capture_report=report, occurred_at="2026-12-08T10:10:00Z")
    out = tmp_path / "sting_capture.jsonl"
    escribir_jsonl(out, envelopes)
    mellon_env = _load_mellon_envelope_validator()
    assert mellon_env.verify_stream(mellon_env.read_jsonl(out)) == []
