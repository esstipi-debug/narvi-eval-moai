"""Unit and falsification tests for minimal Narvi Taller core."""

from __future__ import annotations

import os
import re
import zipfile
from decimal import Decimal
from pathlib import Path

import pytest

from erp_control_seam.adapters.level0.p2p_assertions import CLEAN, NOT_EVALUABLE, VIOLATIONS
from erp_control_seam.adapters.level0.parsing import MAX_COLUMNS
from erp_control_seam.adapters.money import MoneyError
from erp_control_seam.crypto import KeyPair
from erp_control_seam.wire import RiskTier, Taint
from narvi_taller import (
    FOURTU_14_HEADER,
    MRO_13_HEADER,
    REQUIRED_PHASE0_TABLES,
    KillCriteriaInput,
    LedgerEntry,
    Level0InspectionError,
    PeriodFlows,
    Phase0Snapshot,
    QueueClass,
    ReleaseGateOrder,
    calibrate_control_gate,
    check_origin_and_license,
    classify_archetype,
    classify_release_gate,
    evaluate_kill_criteria,
    evaluate_mro_contention,
    inspect_level0_csv,
    reconcile_tier1_mece,
    screen_phase0,
    to_exact_decimal,
)
from stack import make_charter

REPO_ROOT = Path(__file__).resolve().parents[1]
REAL_4TU_ZIP = Path(os.environ.get("NARVI_4TU_ZIP") or str(REPO_ROOT / ".missing_optional_4tu_levy.zip"))
REAL_MRO_CSV = Path(os.environ.get("NARVI_MRO_CSV") or str(REPO_ROOT / ".missing_optional_mro.csv"))


def _base_order(**overrides: object) -> ReleaseGateOrder:
    defaults: dict[str, object] = {
        "codp_class": "A",
        "whole_order_gating": False,
        "whole_order_atp_ok": True,
        "asap_without_op_id": False,
        "first_op_shortage": False,
        "has_atp_snapshot_at_release": True,
        "backflush_zero_issue": False,
        "has_unexploded_phantom": False,
        "has_time_tie_or_midnight_ambiguity": False,
        "ahmadi_completeness": Decimal("0.96"),
        "backfill_share": Decimal("0.02"),
        "op_material_bound": True,
        "active_slice_atp_ok": True,
        "ec_frozen": True,
        "van_ooijen_conservation_ok": True,
        "unfreezed_concurrent_eco": False,
    }
    defaults.update(overrides)
    return ReleaseGateOrder(**defaults)  # type: ignore[arg-type]


def _make_detached_charter() -> tuple[object, object]:
    cfo = KeyPair.generate("other-cfo")
    buyer = KeyPair.generate("other-buyer")
    ch = make_charter(cfo, buyer)
    return ch, ch.envelopes[0]


def _write_csv(path: Path, header: tuple[str, ...] | list[str], rows: list[list[str]]) -> Path:
    lines = [",".join(header), *(",".join(row) for row in rows)]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def test_to_exact_decimal_refuses_float_bool_and_nan() -> None:
    assert to_exact_decimal("1,250.50") == Decimal("1250.50")
    assert to_exact_decimal(42) == Decimal("42")
    for bad in (1.5, True, False):
        with pytest.raises(MoneyError) as exc:
            to_exact_decimal(bad)
        assert exc.value.code == "FLOAT_REFUSED"
    with pytest.raises(MoneyError) as nan_exc:
        to_exact_decimal(Decimal("NaN"))
    assert nan_exc.value.code == "NUMBER_NOT_FINITE"
    with pytest.raises(MoneyError) as bad_txt:
        to_exact_decimal("abc")
    assert bad_txt.value.code == "NUMBER_UNREADABLE"


def test_classify_archetype_partitions_pure_mro_vs_mixed_and_rejects_bad_inputs() -> None:
    pure = classify_archetype(["MRO_BAYS", "MTS_PANOL"])
    assert (pure.status, pure.archetype) == (CLEAN, "PURE_MRO_MAESTRANZA")

    mixed = classify_archetype(["ETO", "ATO", "MTS_PANOL", "MRO_BAYS"], ["C", "A", "B"])
    assert (mixed.status, mixed.archetype) == (CLEAN, "MIXED_ETO_ATO_MTS_MRO")
    assert (mixed.eto_codp_grade, mixed.ato_mapping_grade) == ("D", "I")

    ato_only = classify_archetype(["ATO", "MTS_PANOL"], ["A", "B"])
    assert (ato_only.status, ato_only.archetype, ato_only.ato_mapping_grade) == (CLEAN, "MIXED_ATO_MTS_MRO", "I")

    assert classify_archetype("ETO").reason == "UNKNOWN_OR_EMPTY_CODP_STREAMS"
    assert classify_archetype([]).reason == "UNKNOWN_OR_EMPTY_CODP_STREAMS"
    assert classify_archetype(["MRO_BAYS"], ["A"]).reason == "INCONSISTENT_PURE_MRO_CODP"
    assert classify_archetype(["ATO"], ["C"]).reason == "INCONSISTENT_ATO_CODP"


def test_check_origin_and_license_enforces_territory_and_exact_vmno() -> None:
    cl_ok = check_origin_and_license(
        territory=" cl ", allowed_territories=["CL"], non_origin_value="400", fob_value="1000"
    )
    assert (cl_ok.status, cl_ok.reason, cl_ok.vmno_ratio) == (CLEAN, "ORIGIN_AND_LICENSE_OK", Decimal("0.4"))

    bad_terr = check_origin_and_license(
        territory="AR", allowed_territories=["CL"], non_origin_value=None, fob_value=None
    )
    assert (bad_terr.status, bad_terr.reason) == (VIOLATIONS, "TERRITORY_LICENSE_VIOLATION")

    bad_vmno = check_origin_and_license(
        territory="CL", allowed_territories=["CL"], non_origin_value="401", fob_value="1000"
    )
    assert (bad_vmno.status, bad_vmno.reason) == (VIOLATIONS, "VMNO_ORIGIN_EXCEEDED")

    assert check_origin_and_license(
        territory="", allowed_territories=["CL"], non_origin_value="1", fob_value="10"
    ).reason == "TERRITORY_MISSING"
    assert check_origin_and_license(
        territory="CL", allowed_territories="CL", non_origin_value="1", fob_value="10"
    ).reason == "TERRITORY_MISSING"
    assert check_origin_and_license(
        territory="CL", allowed_territories=["CL"], non_origin_value=None, fob_value="10"
    ).reason == "ORIGIN_VALUE_MISSING"
    assert check_origin_and_license(
        territory="CL", allowed_territories=["CL"], non_origin_value="11", fob_value="10"
    ).reason == "ORIGIN_VALUE_INVALID"
    with pytest.raises(Level0InspectionError) as tol_exc:
        inspect_level0_csv(Path("."), tolerance_units=Decimal("-1"))
    assert tol_exc.value.code == "INVALID_TOLERANCE"
    with pytest.raises(ValueError, match="OUT_OF_RANGE_MAX_VMNO"):
        check_origin_and_license(
            territory="CL", allowed_territories=["CL"], non_origin_value="1", fob_value="10", max_vmno="40"
        )


def test_evaluate_mro_contention_kleinrock_breakdown_and_p7_guards() -> None:
    c1 = QueueClass("MRO_EMERG", priority=1, arrival_rate=0.10, service_rate=0.50, cv_arrival=1.0, cv_service=1.0)
    c2 = QueueClass("ETO_FAB", priority=2, arrival_rate=0.20, service_rate=0.50, cv_arrival=1.0, cv_service=1.0)

    res = evaluate_mro_contention(
        [c2, c1],
        preemption_mtbf=18.0,
        preemption_mttr=2.0,
        base_t0=2.0,
        preemption_rate=0.05,
        setup_per_preemption=1.0,
    )
    assert res.status == "F4_IDENTIFIABLE_REGIME"
    assert res.reason == "LTS_SENSITIVITY_WINDOW"
    assert res.rho_effective is not None and 0.50 <= res.rho_effective < 0.90
    assert res.wq_np is not None and res.w_pr is not None
    assert res.w_pr["ETO_FAB"] > res.w_pr["MRO_EMERG"]

    low = evaluate_mro_contention([QueueClass("LOW", 1, 0.1, 1.0, 1.0, 1.0)])
    assert (low.status, low.reason) == ("LOW_LOAD_STABLE", "SUB_LTS_STABLE")

    p7_par = evaluate_mro_contention([c1], worker_util=0.939, machine_util=0.849)
    assert (p7_par.status, p7_par.reason) == (NOT_EVALUABLE, "BACKFILLED_OR_AGGREGATED_CAPACITY")
    p7_adj = evaluate_mro_contention([c1], worker_util=0.943, machine_util=0.898)
    assert (p7_adj.status, p7_adj.reason) == (NOT_EVALUABLE, "BACKFILLED_OR_AGGREGATED_CAPACITY")
    p7_ot = evaluate_mro_contention([c1], worker_util=0.936, machine_util=0.936)
    assert (p7_ot.status, p7_ot.reason) == (NOT_EVALUABLE, "CONGESTION_PRICE_OR_ECO")
    assert evaluate_mro_contention([c1], aggregated_only=True).reason == "BACKFILLED_OR_AGGREGATED_CAPACITY"
    assert evaluate_mro_contention([c1], duration_expected_share=0.06).reason == "BACKFILLED_OR_AGGREGATED_CAPACITY"

    assert evaluate_mro_contention([QueueClass("SAT", 1, 0.92, 1.0, 1.0, 1.0)]).reason == "CONGESTION_PRICE_OR_ECO"
    over = evaluate_mro_contention([QueueClass("OV", 1, 1.1, 1.0, 1.0, 1.0)])
    assert (over.status, over.reason, over.wq_np) == ("OVERLOADED_UNSTABLE", "QUEUE_UNSTABLE_OVERLOAD", None)

    assert evaluate_mro_contention([c1], preemption_mtbf=0.0, preemption_mttr=1.0, base_t0=1.0).reason == (
        "INVALID_PREEMPTION_PARAMS"
    )
    assert evaluate_mro_contention([c1, QueueClass("MRO_EMERG", 2, 0.1, 1.0, 1.0, 1.0)]).reason == (
        "DUPLICATE_CLASS_NAME"
    )
    assert evaluate_mro_contention([c1, QueueClass("OTHER", 1, 0.1, 1.0, 1.0, 1.0)]).reason == (
        "DUPLICATE_PRIORITY_CLASS"
    )
    assert evaluate_mro_contention([]).reason == "INVALID_QUEUE_PARAMS"


def test_evaluate_mro_contention_extreme_floats_and_no_nan() -> None:
    c1 = QueueClass("MRO", 1, 0.1, 0.5, 1.0, 1.0)
    underflow = evaluate_mro_contention([c1], preemption_mtbf=1e-200, preemption_mttr=1e200, base_t0=1.0)
    assert (underflow.status, underflow.reason) == (NOT_EVALUABLE, "INVALID_PREEMPTION_PARAMS")
    huge = evaluate_mro_contention([c1], preemption_mtbf=1e308, preemption_mttr=1e200, base_t0=1e-200)
    assert huge.status == "LOW_LOAD_STABLE"
    assert huge.w_pr is not None and huge.w_pr["MRO"] >= 0.0


def test_calibrate_control_gate_sod_ttl_120s_law5_and_bypass_breaker() -> None:
    cfo = KeyPair.generate("cfo-1")
    buyer = KeyPair.generate("buyer-1")
    charter = make_charter(cfo, buyer)
    envelope = charter.envelopes[0]

    worker_block = calibrate_control_gate(
        control_type="FLOOR_WORKFLOW_PROMPT", metric_scope="worker", bypass_b=0.2
    )
    assert (worker_block.action, worker_block.reason) == ("BLOCK", "WORKER_SCORING_FORBIDDEN")

    nan_block = calibrate_control_gate(
        control_type="FLOOR_WORKFLOW_PROMPT", metric_scope="shift", bypass_b=float("nan")
    )
    assert (nan_block.action, nan_block.reason, nan_block.t1_paused, nan_block.llm_disabled) == (
        "BLOCK", "INVALID_BYPASS_PRESSURE", True, True
    )
    assert calibrate_control_gate(
        control_type="UNKNOWN_X", metric_scope="shift", bypass_b=0.1
    ).reason == "UNKNOWN_CONTROL_TYPE"
    assert calibrate_control_gate(
        control_type="FLOOR_WORKFLOW_PROMPT", metric_scope="shift", bypass_b=0.1, risk_tier="bad"  # type: ignore[arg-type]
    ).reason == "INVALID_RISK_OR_TAINT"

    assert calibrate_control_gate(
        control_type="UNTRUSTED_AI_WRITEBACK", metric_scope="order", bypass_b=0.2,
        source_taint=Taint.TRUSTED_CORE, ttl_seconds=60.0, approver_id="buyer-1"
    ).reason == "UNTRUSTED_AI_TAINT_MISMATCH"
    assert calibrate_control_gate(
        control_type="TIER_IRREVERSIBLE", metric_scope="order", bypass_b=0.2,
        ttl_seconds=120.0, approver_id="operator"
    ).reason == "RESERVED_SIGNER_FORBIDDEN"
    assert calibrate_control_gate(
        control_type="TIER_IRREVERSIBLE", metric_scope="order", bypass_b=0.2,
        risk_tier=RiskTier.IRREVERSIBLE, ttl_seconds=900.0, approver_id="cfo-1"
    ).reason == "TTL_EXCEEDS_120S"
    assert calibrate_control_gate(
        control_type="UNTRUSTED_AI_WRITEBACK", metric_scope="order", bypass_b=0.2,
        source_taint=Taint.UNTRUSTED_AI, ttl_seconds=60.0, approver_id="buyer-1"
    ).reason == "SOD_CHARTER_REQUIRED"
    assert calibrate_control_gate(
        control_type="UNTRUSTED_AI_WRITEBACK", metric_scope="order", bypass_b=0.2,
        source_taint=Taint.UNTRUSTED_AI, ttl_seconds=60.0, charter=charter, envelope=envelope,
        initiator_id="buyer-1", approver_id="buyer-1"
    ).reason == "SOD_SELF_APPROVAL_FORBIDDEN"

    for hard_name in (
        "TIER_IRREVERSIBLE",
        "GL_CONSERVATION",
        "LICENSE_BOUNDARY",
        "ORIGIN_VMNO",
        "NON_NEGATIVE_DOMAIN_FIELD",
    ):
        dec = calibrate_control_gate(
            control_type=hard_name, metric_scope="order", bypass_b=1.1, ttl_seconds=90.0, approver_id="cfo-1"
        )
        assert (dec.action, dec.reason, dec.regime, dec.t1_paused) == (
            "HARD_STOP", "HARD_STOP_REQUIRED", "SUPERCRITICAL_BYPASS", True
        )

    for flow_name in ("FLOOR_WORKFLOW_PROMPT", "REVERSIBLE_IN_BAND_REVIEW", "COMPLETE_KIT_ADVISORY"):
        sub = calibrate_control_gate(control_type=flow_name, metric_scope="shift", bypass_b=0.50)
        brk = calibrate_control_gate(control_type=flow_name, metric_scope="shift", bypass_b=0.85)
        sup = calibrate_control_gate(control_type=flow_name, metric_scope="shift", bypass_b=1.20)
        assert (sub.action, sub.reason, sub.t1_paused) == ("HARD_STOP", "SUBCRITICAL_ENFORCED", False)
        assert (brk.action, brk.reason, brk.regime, brk.t1_paused) == (
            "SOFT_WARNING", "CIRCUIT_BREAKER_SOFTENED", "CIRCUIT_BREAKER", True
        )
        assert (sup.action, sup.reason, sup.regime, sup.llm_disabled) == (
            "SOFT_WARNING", "BYPASS_SUPERCRITICAL_CAPACITY_REQUIRED", "SUPERCRITICAL_BYPASS", True
        )


def test_calibrate_control_gate_sod_happy_paths_whitespace_and_irreversible_floor() -> None:
    cfo = KeyPair.generate("cfo-1")
    buyer = KeyPair.generate("buyer-1")
    charter = make_charter(cfo, buyer)
    envelope = charter.envelopes[0]
    _, other_env = _make_detached_charter()

    # Happy paths: distinct approver & owner override
    ok_diff = calibrate_control_gate(
        control_type="UNTRUSTED_AI_WRITEBACK", metric_scope="order", bypass_b=0.2,
        source_taint=Taint.UNTRUSTED_AI, ttl_seconds=60.0, charter=charter, envelope=envelope,
        initiator_id="cfo-1", approver_id="buyer-1",
    )
    assert (ok_diff.action, ok_diff.reason) == ("HARD_STOP", "HARD_STOP_REQUIRED")
    ok_owner = calibrate_control_gate(
        control_type="UNTRUSTED_AI_WRITEBACK", metric_scope="order", bypass_b=0.2,
        source_taint=Taint.UNTRUSTED_AI, ttl_seconds=60.0, charter=charter, envelope=envelope,
        initiator_id="buyer-1", approver_id="buyer-1", sod_override_reason="emergency-maintenance",
    )
    assert (ok_owner.action, ok_owner.reason) == ("HARD_STOP", "HARD_STOP_REQUIRED")

    # Whitespace SoD bypass attempt, missing initiator, non-owner override, detached charter/envelope
    assert calibrate_control_gate(
        control_type="UNTRUSTED_AI_WRITEBACK", metric_scope="order", bypass_b=0.2,
        source_taint=Taint.UNTRUSTED_AI, ttl_seconds=60.0, charter=charter, envelope=envelope,
        initiator_id="buyer-1", approver_id=" buyer-1 ",
    ).reason == "SOD_SELF_APPROVAL_FORBIDDEN"
    assert calibrate_control_gate(
        control_type="UNTRUSTED_AI_WRITEBACK", metric_scope="order", bypass_b=0.2,
        source_taint=Taint.UNTRUSTED_AI, ttl_seconds=60.0, charter=charter, envelope=envelope,
        initiator_id=None, approver_id="buyer-1",
    ).reason == "SOD_INITIATOR_REQUIRED"
    assert calibrate_control_gate(
        control_type="UNTRUSTED_AI_WRITEBACK", metric_scope="order", bypass_b=0.2,
        source_taint=Taint.UNTRUSTED_AI, ttl_seconds=60.0, charter=charter, envelope=envelope,
        initiator_id="buyer-1", approver_id="cfo-1", sod_override_reason="not-owner",
    ).reason == "SOD_OVERRIDE_OWNER_ONLY"
    assert calibrate_control_gate(
        control_type="UNTRUSTED_AI_WRITEBACK", metric_scope="order", bypass_b=0.2,
        source_taint=Taint.UNTRUSTED_AI, ttl_seconds=60.0, charter=charter, envelope=other_env,
        initiator_id="cfo-1", approver_id="buyer-1",
    ).reason == "SOD_CHARTER_REQUIRED"
    assert calibrate_control_gate(
        control_type="UNTRUSTED_AI_WRITEBACK", metric_scope="order", bypass_b=0.2,
        source_taint=Taint.UNTRUSTED_AI, ttl_seconds=60.0, charter=charter, envelope=envelope,
        initiator_id=123, approver_id="buyer-1",  # type: ignore[arg-type]
    ).reason == "SOD_INITIATOR_REQUIRED"

    # TTL invalid edges under IRREVERSIBLE
    for bad_ttl in (None, 0.0, -1.0, float("nan"), True):
        assert calibrate_control_gate(
            control_type="TIER_IRREVERSIBLE", metric_scope="order", bypass_b=0.2,
            risk_tier=RiskTier.IRREVERSIBLE, ttl_seconds=bad_ttl, approver_id="cfo-1",  # type: ignore[arg-type]
        ).reason == "TTL_EXCEEDS_120S"

    # Degradable control paired with IRREVERSIBLE or UNTRUSTED_AI NEVER degrades to SOFT_WARNING
    no_soft = calibrate_control_gate(
        control_type="FLOOR_WORKFLOW_PROMPT", metric_scope="order", bypass_b=0.85,
        risk_tier=RiskTier.IRREVERSIBLE, source_taint=Taint.UNTRUSTED_AI, ttl_seconds=60.0,
        charter=charter, envelope=envelope, initiator_id="cfo-1", approver_id="buyer-1",
    )
    assert (no_soft.action, no_soft.reason) == ("HARD_STOP", "HARD_STOP_REQUIRED")

    # Unhashable control_type
    assert calibrate_control_gate(
        control_type=["FLOOR_WORKFLOW_PROMPT"], metric_scope="shift", bypass_b=0.1  # type: ignore[arg-type]
    ).reason == "UNKNOWN_CONTROL_TYPE"


def test_screen_phase0_confounders_kc3_and_tax_p5_vs_p8() -> None:
    clean = screen_phase0(Phase0Snapshot(REQUIRED_PHASE0_TABLES, True, reval_or_cutoff_without_move=True))
    assert (clean.status, clean.guards, clean.f5_reval_screening_flagged) == (CLEAN, (), True)

    p5 = screen_phase0(Phase0Snapshot(REQUIRED_PHASE0_TABLES, True, midnight_valid_closes=4))
    assert (p5.status, p5.guards) == (CLEAN, ())

    p8_tie = screen_phase0(
        Phase0Snapshot(REQUIRED_PHASE0_TABLES, True, same_timestamp_ties=2, circular_checks_5_passed=True)
    )
    assert (p8_tie.status, p8_tie.guards) == (NOT_EVALUABLE, ("TIME_TIE_NOT_EVALUABLE",))

    p8_mid = screen_phase0(
        Phase0Snapshot(REQUIRED_PHASE0_TABLES, True, midnight_starts=10, window_truncated=True)
    )
    assert p8_mid.guards == ("TIME_TIE_NOT_EVALUABLE", "INTENT_NOT_EVALUABLE", "TRUNCATED_WINDOW_BOUNDARY")

    bad_inp = screen_phase0(Phase0Snapshot(REQUIRED_PHASE0_TABLES, True, not_evaluable_wip_share=Decimal("1.2")))
    assert bad_inp.guards == ("INVALID_PHASE0_INPUT",)

    confounders = screen_phase0(
        Phase0Snapshot(
            frozenset({"gl"}),
            False,
            backflush_zero_issue=True,
            ml_closing_incomplete=True,
            periodic_valuation_unlinked=True,
            subcontract_maquila_active=True,
            phantom_unexploded=True,
            eco_unversioned=True,
            auto_counter_unreliable=True,
            batch_id_absent=True,
            not_evaluable_wip_share=Decimal("0.45"),
        )
    )
    assert set(confounders.guards) == {
        "AUDIT_TRAIL_NOT_EVALUABLE",
        "MISSING_BOM_AND_GL_TABLES",
        "KC3_BLOCK_N2",
        "INSUFFICIENT_BACKFLUSH_ZERO",
        "PHANTOM_STRUCTURE_NOT_EVALUABLE",
        "SUBCONTRACT_MAQUILA_NOT_EVALUABLE",
        "BOM_ECO_UNVERSIONED_NOT_EVALUABLE",
        "ML_CLOSING_INCOMPLETE",
        "PERIODIC_VALUATION_UNLINKED",
        "UNRELIABLE_COUNT_INSTRUMENT",
        "BATCH_ID_ABSENT",
    }


def test_reconcile_tier1_mece_m1_to_m5_p1_to_p8_and_table_4_2() -> None:
    # M1-M5 mutants + Table 4.2 $1,000,000 balance ($0.00-net F5/F1/F3, F2=+18k, F4=+8k, clean=+974k)
    flows = PeriodFlows(
        purchases=Decimal("600000"),
        labor=Decimal("200000"),
        oh=Decimal("150000"),
        maquila=Decimal("50000"),
        d_b1=Decimal("10000"),
        d_b2=Decimal("83000"),
        d_b3=Decimal("20000"),
        d_b4=Decimal("0"),
        r1=Decimal("912000"),
        r2=Decimal("-25000"),
        wacc_mem=Decimal("999999"),
    )
    entries = [
        LedgerEntry("DOC-F5", "F5", Decimal("25000"), Decimal("25000"), Decimal("-25000")),
        LedgerEntry("DOC-F1", "F1", Decimal("40000"), Decimal("40000"), Decimal("-40000")),
        LedgerEntry("DOC-F1", "F3", Decimal("40000"), Decimal("40000"), Decimal("-40000")),  # dedup F1 > F3
        LedgerEntry("DOC-F2", "F2", Decimal("18000"), Decimal("18000"), Decimal("0")),
        LedgerEntry("DOC-F3", "F3", Decimal("12000"), Decimal("-12000"), Decimal("24000")),
        LedgerEntry("DOC-F4", "F4", Decimal("8000"), Decimal("0"), Decimal("8000")),
    ]
    res = reconcile_tier1_mece(flows, entries, Decimal("962000"))
    assert res.status == VIOLATIONS
    assert res.reason == "TIER1_DISTORTIONS_FOUND"
    assert res.gl_delta == Decimal("0")
    assert res.bucket_totals == {
        "F5": Decimal("25000"),
        "F1": Decimal("40000"),
        "F2": Decimal("18000"),
        "F3": Decimal("12000"),
        "F4": Decimal("8000"),
    }
    assert set(res.alerts) == {
        "F5_CONFIRMED_VARIANCE_DISTORTION",
        "F1_CONFIRMED_ZOMBIE",
        "F2_INCOMPLETE_KIT",
        "F3_CONFIRMED_BOM_DRIFT",
        "F4_CONFIRMED_LTS_NERVOUSNESS",
    }
    assert res.intent_status == "INTENT_NOT_EVALUABLE"
    assert res.ledger_digest is not None

    # P1-P8 masked placebos -> 0% FPR (CLEAN)
    p_flows = PeriodFlows(
        Decimal("100"), Decimal("0"), Decimal("0"), Decimal("0"),
        Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"), Decimal("100"), Decimal("0"),
    )
    placebos = [
        LedgerEntry(f"P{idx}", "F5" if idx == 5 else "F2", Decimal("10"), Decimal("0"), Decimal("0"), f"P{idx}")
        for idx in range(1, 9)
    ]
    p_res = reconcile_tier1_mece(p_flows, placebos, Decimal("100"))
    assert (p_res.status, p_res.reason, p_res.alerts) == (CLEAN, "TIER1_CLEAN", ())

    # Fail-closed errors: KC2 abort, mismatch, conflicts, missing, bad entry/placebo/eps
    bad_gl = PeriodFlows(
        Decimal("100"), Decimal("0"), Decimal("0"), Decimal("0"),
        Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"), Decimal("99"), Decimal("0"),
    )
    assert reconcile_tier1_mece(bad_gl, [], Decimal("99")).status == "ABORT_KC2"
    assert reconcile_tier1_mece(bad_gl, [], Decimal("99")).reason == "GL_CONSERVATION_ABORT"
    assert reconcile_tier1_mece(p_flows, [], Decimal("50")).status == "TIER1_ATTRIBUTION_MISMATCH"
    assert reconcile_tier1_mece(
        PeriodFlows(None, Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"),
                    Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0")), [], Decimal("0")
    ).reason == "MISSING_PERIOD_FLOWS"
    assert reconcile_tier1_mece(
        p_flows,
        [
            LedgerEntry("D1", "F1", Decimal("5"), Decimal("0"), Decimal("0")),
            LedgerEntry(" D1 ", "F1", Decimal("6"), Decimal("0"), Decimal("0")),
        ],
        Decimal("100"),
    ).reason == "DUPLICATE_DOC_AMOUNT_CONFLICT"
    assert reconcile_tier1_mece(
        p_flows, [LedgerEntry("", "F1", Decimal("1"), Decimal("0"), Decimal("0"))], Decimal("100")
    ).reason == "INVALID_LEDGER_ENTRY"
    assert reconcile_tier1_mece(
        p_flows, [LedgerEntry("D1", "F1", Decimal("1"), Decimal("0"), Decimal("0"), "P9")], Decimal("100")
    ).reason == "INVALID_PLACEBO_CODE"
    with pytest.raises(ValueError, match="INVALID_EPS"):
        reconcile_tier1_mece(p_flows, [], Decimal("100"), eps=Decimal("-0.01"))


def test_classify_release_gate_all_states_and_p4_monolithic_clean() -> None:
    assert classify_release_gate(_base_order()).status == "LEGITIMATE_ETO_PHASED_RELEASE"
    assert classify_release_gate(_base_order()).reason == "ETO_PHASED_RELEASE_OK"
    assert classify_release_gate(_base_order(active_slice_atp_ok=False)).status == "PHASED_OPERATION_KIT_VIOLATION"
    assert classify_release_gate(_base_order(active_slice_atp_ok=False)).reason == "F2_INCOMPLETE_OP_SLICE"

    mono_clean = classify_release_gate(_base_order(codp_class="C", whole_order_gating=True, op_material_bound=False))
    assert (mono_clean.status, mono_clean.reason) == (CLEAN, "WHOLE_ORDER_FULL_KIT_CLEAN")

    full_viol = classify_release_gate(_base_order(whole_order_gating=True, whole_order_atp_ok=False))
    assert (full_viol.status, full_viol.reason) == ("FULL_KIT_VIOLATION", "F2_INCOMPLETE_FULL_KIT")

    assert classify_release_gate(_base_order(codp_class="C", ec_frozen=False)).reason == (
        "BOM_ECO_UNVERSIONED_NOT_EVALUABLE"
    )
    assert classify_release_gate(_base_order(has_atp_snapshot_at_release=False)).reason == "MISSING_ATP_SNAPSHOT"
    assert classify_release_gate(_base_order(backflush_zero_issue=True)).reason == "INSUFFICIENT_BACKFLUSH_ZERO"
    assert classify_release_gate(_base_order(has_unexploded_phantom=True)).reason == "PHANTOM_STRUCTURE_NOT_EVALUABLE"
    assert classify_release_gate(_base_order(has_time_tie_or_midnight_ambiguity=True)).reason == (
        "TIME_TIE_NOT_EVALUABLE"
    )
    assert classify_release_gate(_base_order(ahmadi_completeness=Decimal("0.59"))).reason == "INSUFFICIENT_PLAN_HISTORY"
    assert classify_release_gate(_base_order(codp_class="ZZ")).reason == "INVALID_RELEASE_METRICS"
    assert classify_release_gate(_base_order(codp_class="ATO", op_material_bound=True)).reason == (
        "RELEASE_PRECONDITIONS_INCOMPLETE"
    )


def test_evaluate_kill_criteria_kc1_to_kc5_and_hostile_blind_audit() -> None:
    ok = evaluate_kill_criteria(
        KillCriteriaInput(
            placebo_fpr=Decimal("0"),
            hostile_blind_false_alarms=0,
            gl_delta=Decimal("-0.01"),
            not_evaluable_wip_share=Decimal("0.40"),
            not_evaluable_order_share=Decimal("0.50"),
            completeness_share=Decimal("0.60"),
            hours_saved=Decimal("2.5"),
            claims_f1_f5_on_4tu=False,
            verbal_outside_erp_share=Decimal("0.50"),
        )
    )
    assert (ok.passed, ok.triggered) == (True, ())

    all_kc = evaluate_kill_criteria(
        KillCriteriaInput(
            placebo_fpr=Decimal("0.01"),
            hostile_blind_false_alarms=1,
            gl_delta=Decimal("-0.02"),
            not_evaluable_wip_share=Decimal("0.41"),
            not_evaluable_order_share=Decimal("0.51"),
            completeness_share=Decimal("0.59"),
            hours_saved=Decimal("0"),
            claims_f1_f5_on_4tu=True,
            verbal_outside_erp_share=Decimal("0.51"),
        )
    )
    assert not all_kc.passed
    assert all_kc.triggered == ("KILL_KC1", "KILL_KC2", "KILL_KC3_NO_N2", "KILL_KC4", "KILL_KC5_VETO_INTENT")

    bad_kc = evaluate_kill_criteria(
        KillCriteriaInput(
            Decimal("0"), 0, 1.5, Decimal("0"), Decimal("0"), Decimal("1"), Decimal("1"), False, Decimal("0")  # type: ignore[arg-type]
        )
    )
    assert bad_kc.triggered == ("KILL_INVALID_METRICS",)


def test_inspect_level0_csv_synthetic_mro_4tu_and_security_guards(tmp_path: Path) -> None:
    mro_csv = _write_csv(
        tmp_path / "mro.csv",
        MRO_13_HEADER,
        [
            ["2025-07-04", "OT-1", "SKU-1", "4", "5", "1", "10", "22", "19", "1", "100", "5", "PANOL-A"],
            ["2025-07-08", "OT-2", "SKU-2", "6", "5", "1", "15", "14", "14", "1", "50", "5", "PANOL-B"],
        ],
    )
    mro_res = inspect_level0_csv(mro_csv)
    assert (mro_res.schema_kind, mro_res.ira, mro_res.book_bias_pct) == (
        "MRO_13", Decimal("0.5"), Decimal("-0.08333333333333333333333333333333333333333333333333333333333333333333333333333333333333333333333333333")
    )
    assert all(v == NOT_EVALUABLE for v in mro_res.f1_f5_status.values())

    fourtu_zip = tmp_path / "levy.zip"
    hdr_4tu = [*FOURTU_14_HEADER[:6], "Work Order  Qty", *FOURTU_14_HEADER[7:]]
    csv_body = "\n".join([
        ",".join(hdr_4tu),
        "C1,Turning,M1,2012/01/02 00:00:00.000,2012/01/02 01:00:00.000,000:00,10,P,W1,D,10,0,0,",
        "C1,Final Inspection Q.C.,M2,2012/01/02 02:00:00.000,2012/01/02 03:00:00.000,001:00,10,P,W1,D,8,1,0,",
    ])
    with zipfile.ZipFile(fourtu_zip, "w") as zf:
        zf.writestr("Production_Data.csv", csv_body)
    four_res = inspect_level0_csv(fourtu_zip)
    assert (four_res.schema_kind, four_res.midnight_starts, four_res.fi_shortfall_cases) == ("4TU_LEVY", 1, 1)
    assert four_res.f1_f5_reasons["F1"] == "MISSING_BOM_AND_GL_TABLES"
    assert four_res.f1_f5_reasons["F4"] == "INSUFFICIENT_PLAN_HISTORY"

    unk = inspect_level0_csv(_write_csv(tmp_path / "unk.csv", ["col_a", "col_b"], [["1", "2"]]))
    assert (unk.status, unk.schema_kind, unk.reason) == (NOT_EVALUABLE, "UNKNOWN", "UNKNOWN_LEVEL0_SCHEMA")


def test_inspect_level0_csv_error_paths(tmp_path: Path) -> None:
    d_dir = tmp_path / "dir.csv"
    d_dir.mkdir()
    xlsx = tmp_path / "book.xlsx"
    xlsx.write_bytes(b"pk")
    bad_ext = tmp_path / "doc.pdf"
    bad_ext.write_bytes(b"%PDF")
    bad_zip = tmp_path / "bad.zip"
    bad_zip.write_bytes(b"not-a-zip")
    ambig_zip = tmp_path / "ambig.zip"
    with zipfile.ZipFile(ambig_zip, "w") as zf:
        zf.writestr("a.csv", "x\n1")
        zf.writestr("b.csv", "x\n1")
    trav_zip = tmp_path / "trav.zip"
    with zipfile.ZipFile(trav_zip, "w") as zf:
        zf.writestr("../evil.csv", "x\n1")
    non_utf8 = tmp_path / "latin.csv"
    non_utf8.write_bytes(b"\xff\xfe\x00")
    empty_hdr_only = tmp_path / "hdr.csv"
    empty_hdr_only.write_text("a,b\n", encoding="utf-8")
    semi = tmp_path / "semi.csv"
    semi.write_text("a;b\n1;2", encoding="utf-8")
    wide = tmp_path / "wide.csv"
    wide.write_text(",".join(f"c{i}" for i in range(MAX_COLUMNS + 1)) + "\n" + ",".join(["1"] * (MAX_COLUMNS + 1)))
    dup_h = tmp_path / "duph.csv"
    dup_h.write_text("a,a\n1,2", encoding="utf-8")
    bad_shape = tmp_path / "shape.csv"
    bad_shape.write_text("a,b\n1", encoding="utf-8")
    bad_quote = tmp_path / "quote.csv"
    bad_quote.write_text('a,b\n"unclosed,2', encoding="utf-8")
    bad_cell = _write_csv(tmp_path / "cell.csv", MRO_13_HEADER, [["2025-01-01", "J", "S", "1", "1", "1", "1", "x", "1", "1", "1", "1", "B"]])
    dup_row = _write_csv(
        tmp_path / "dupr.csv",
        MRO_13_HEADER,
        [
            ["2025-01-01", "J", "S", "1", "1", "1", "1", "10", "10", "1", "1", "1", "B"],
            ["2025-01-01", "J", "S", "1", "1", "1", "1", "10", "10", "1", "1", "1", "B"],
        ],
    )

    cases: list[tuple[Path, str | None, str]] = [
        (tmp_path / "missing.csv", None, "SOURCE_NOT_FOUND"),
        (d_dir, None, "SOURCE_IS_DIRECTORY"),
        (xlsx, None, "EXCEL_NOT_READ"),
        (bad_ext, None, "SOURCE_FORMAT_UNKNOWN"),
        (bad_zip, None, "ZIP_CORRUPT"),
        (ambig_zip, None, "ZIP_AMBIGUOUS_MEMBERS"),
        (ambig_zip, "missing.csv", "ZIP_MEMBER_NOT_FOUND"),
        (trav_zip, None, "ZIP_PATH_TRAVERSAL"),
        (non_utf8, None, "SOURCE_NOT_UTF8"),
        (empty_hdr_only, None, "SOURCE_EMPTY"),
        (semi, None, "FOREIGN_SEPARATOR"),
        (wide, None, "SOURCE_TOO_WIDE"),
        (dup_h, None, "DUPLICATE_HEADER"),
        (bad_shape, None, "ROW_SHAPE_INVALID"),
        (bad_quote, None, "SOURCE_UNREADABLE"),
        (bad_cell, None, "MALFORMED_CELL"),
        (dup_row, None, "DUPLICATE_ROW_CONFLICT"),
    ]
    for p, member, code in cases:
        with pytest.raises(Level0InspectionError) as exc:
            inspect_level0_csv(p, member)
        assert exc.value.code == code


def test_inspect_level0_csv_large_file_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import narvi_taller.identifiability as ident_mod

    monkeypatch.setattr(ident_mod, "MAX_SOURCE_BYTES", 8)
    big = tmp_path / "big.csv"
    big.write_text("123456789", encoding="utf-8")
    with pytest.raises(Level0InspectionError) as exc:
        inspect_level0_csv(big)
    assert exc.value.code == "SOURCE_TOO_LARGE"


def test_inspect_level0_zip_traversal_windows_encrypted_bomb_and_unhashable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import narvi_taller.identifiability as ident_mod

    win_trav = tmp_path / "win_trav.zip"
    with zipfile.ZipFile(win_trav, "w") as zf:
        zf.writestr("C:evil.csv", "x\n1")
    with pytest.raises(Level0InspectionError) as wt_exc:
        inspect_level0_csv(win_trav)
    assert wt_exc.value.code == "ZIP_PATH_TRAVERSAL"

    win_dotdot = tmp_path / "win_dotdot.zip"
    with zipfile.ZipFile(win_dotdot, "w") as zf:
        zf.writestr(r"a\..\b.csv", "x\n1")
    with pytest.raises(Level0InspectionError) as wd_exc:
        inspect_level0_csv(win_dotdot)
    assert wd_exc.value.code == "ZIP_PATH_TRAVERSAL"

    # Deflated zip bomb: header file_size > MAX_SOURCE_BYTES -> SOURCE_TOO_LARGE; spoofed smaller size -> ZIP_CORRUPT
    bomb_zip = tmp_path / "bomb.zip"
    with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("data.csv", "a,b\n" + "1,2\n" * 20)
    monkeypatch.setattr(ident_mod, "MAX_SOURCE_BYTES", 16)
    with pytest.raises(Level0InspectionError) as b_exc:
        inspect_level0_csv(bomb_zip)
    assert b_exc.value.code == "SOURCE_TOO_LARGE"

    orig_infolist = zipfile.ZipFile.infolist

    def _spoofed_infolist(self: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
        items = orig_infolist(self)
        for item in items:
            item.file_size = 1
        return items

    monkeypatch.setattr(zipfile.ZipFile, "infolist", _spoofed_infolist)
    with pytest.raises(Level0InspectionError) as spoof_exc:
        inspect_level0_csv(bomb_zip)
    assert spoof_exc.value.code == "ZIP_CORRUPT"
    monkeypatch.undo()

    # Simulated encrypted zip RuntimeError -> ZIP_UNSUPPORTED
    def _raise_enc(*_a: object, **_kw: object) -> object:
        raise RuntimeError("File is encrypted")

    monkeypatch.setattr(zipfile.ZipFile, "open", _raise_enc)
    with pytest.raises(Level0InspectionError) as enc_exc:
        inspect_level0_csv(bomb_zip)
    assert enc_exc.value.code == "ZIP_UNSUPPORTED"
    monkeypatch.undo()

    # 4TU empty Case ID / inconsistent Work Order Qty -> MALFORMED_CELL
    hdr_4tu = [*FOURTU_14_HEADER[:6], "Work Order  Qty", *FOURTU_14_HEADER[7:]]
    bad_4tu = _write_csv(
        tmp_path / "bad_4tu.csv",
        hdr_4tu,
        [
            ["C1", "Op1", "M1", "2012/01/02 01:00:00.000", "2012/01/02 02:00:00.000", "001:00", "10", "P", "W", "D", "5", "0", "0", ""],
            ["C1", "Final Inspection Q.C.", "M1", "2012/01/02 03:00:00.000", "2012/01/02 04:00:00.000", "001:00", "12", "P", "W", "D", "5", "0", "0", ""],
        ],
    )
    with pytest.raises(Level0InspectionError) as f4_exc:
        inspect_level0_csv(bad_4tu)
    assert f4_exc.value.code == "MALFORMED_CELL"

    # Unhashable/wrong types in identifiability -> fail-closed
    assert classify_release_gate(_base_order(codp_class=["A"])).reason == "INVALID_RELEASE_METRICS"  # type: ignore[arg-type]
    assert reconcile_tier1_mece(None, [], Decimal("0")).reason == "MISSING_PERIOD_FLOWS"  # type: ignore[arg-type]
    p_flows = PeriodFlows(
        Decimal("10"), Decimal("0"), Decimal("0"), Decimal("0"),
        Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"), Decimal("10"), Decimal("0"),
    )
    assert reconcile_tier1_mece(
        p_flows, [LedgerEntry("D1", "F1", 1.5, Decimal("0"), Decimal("0"))], Decimal("10")  # type: ignore[arg-type]
    ).reason == "INVALID_LEDGER_ENTRY"


@pytest.mark.skipif(not REAL_4TU_ZIP.exists(), reason="4TU Levy data.zip not present on host")
def test_real_4tu_levy_is_100_percent_not_evaluable() -> None:
    res = inspect_level0_csv(REAL_4TU_ZIP, zip_member="Production_Data.csv")
    assert res.schema_kind == "4TU_LEVY"
    assert res.total_rows == 4543
    assert res.distinct_cases == 225
    assert res.midnight_starts == 467
    assert res.missing_final_inspection == 48
    assert res.fi_shortfall_cases == 106
    assert res.case_wide_shortfall_cases == 51
    assert all(val == NOT_EVALUABLE for val in res.f1_f5_status.values())


@pytest.mark.skipif(not REAL_MRO_CSV.exists(), reason="Real MRO CSV worktree fixture not present on host")
def test_real_mro_13_col_csv_reconciliation_and_abstention() -> None:
    res = inspect_level0_csv(REAL_MRO_CSV)
    assert res.schema_kind == "MRO_13"
    assert res.total_rows == 4
    assert res.ira == Decimal("0.5")
    assert res.book_bias_pct == Decimal("-0.0625")
    assert all(val == NOT_EVALUABLE for val in res.f1_f5_status.values())


def test_every_narvi_taller_code_is_asserted() -> None:
    pattern = re.compile(r'"([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)"')
    pkg_dir = REPO_ROOT / "src" / "narvi_taller"
    test_source = Path(__file__).read_text(encoding="utf-8")
    body_before_allowlist = test_source.split("non_error_literals", maxsplit=1)[0]
    non_error_literals = {"MRO_BAYS", "MTS_PANOL"}
    src_codes = {
        match.group(1)
        for py_file in (pkg_dir / "physics.py", pkg_dir / "identifiability.py")
        for match in pattern.finditer(py_file.read_text(encoding="utf-8"))
    }
    target_codes = sorted(src_codes - non_error_literals)
    assert target_codes
    unasserted = [code for code in target_codes if f'"{code}"' not in body_before_allowlist]
    assert unasserted == [], f"Unasserted Narvi Taller codes: {unasserted}"
