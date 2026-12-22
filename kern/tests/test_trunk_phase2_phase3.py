"""Comprehensive Phase 2 & Phase 3 verification suite for the Narvi Canonical Operational Trunk.

Covers:
  - Phase 2: ``Orchestrator.run_coupled`` (determinism, ``include_l3_citations=True``
    invariance of all numeric verdicts & ``sha256_inputs``, backward compatibility of
    ``Orchestrator.run()`` & 60-tool registry), plus all 4 ``src.trunk.adapters``
    entrypoints (``sop_engine``, ``hats``/``cross_impact``, ``decision_paths.compra_paths``,
    ``negotiation`` including early antitrust escalation).
  - Phase 3: declarative capability manifest (``src.trunk.manifest``) validation,
    deterministic fingerprinting, and negative drift-detection tests; offline
    ``event-envelope/1`` ecosystem bridge (``src.trunk.event_bridge``) compliance
    against ``mellon/contracts/event-envelope/`` & ``erp-control-seam/publicar_eventos.py``,
    canonical JSONL round-trip, and fail-closed zero-BATNA-leak enforcement.
"""

from __future__ import annotations

import importlib.util
import json
import os
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from nosilo_core.guided import ESCALATED, EXECUTED, HANDOFF, verify_guided
from nosilo_core.types import STATUS_NEEDS_CLARIFICATION, JobResult
from nosilo_core.writeback import (
    TIER_IRREVERSIBLE,
    TIER_READ,
    InMemoryStore,
    approve,
    stage,
)
from scm_agent.orchestrator import COUPLED_DECISION_KINDS, COUPLED_DECISION_TOOLS, Orchestrator
from scm_agent.tools import build_default_registry
from src.cross_impact import measure as measure_cross_impact
from src.eoq import PriceBreak
from src.hat_council import tension_map
from src.hats import Candidate, HatConfig, HatInputs, baseline_plan
from src.negotiation.contracts import (
    DataFencingViolation,
    NegotiationContext,
    PrivateReservationVault,
    TcoBid,
    assert_no_vault_leak,
)
from src.negotiation.level0_audit import (
    CLEAN,
    NOT_EVALUABLE,
    NegotiationAssertionResult,
    run_negotiation_level0_audit,
)
from src.simworld.coupled_shocks import level0_two_csv_state
from src.sop_engine.engine import run_integrated_plan
from src.sop_engine.purchase_plan import SkuPurchaseInputs
from src.trunk.adapters import (
    evaluate_compra_paths_coupled,
    evaluate_hat_decision,
    evaluate_negotiation_coupled,
    evaluate_sop_integrated_plan,
)
from src.trunk.dag import evaluate_intent
from src.trunk.event_bridge import (
    CONTRACT,
    GENESIS,
    build_coupled_decision_envelope,
    build_negotiation_audit_envelope,
    canonical_json_bytes,
    deserialize_envelope_jsonl,
    envelope_hash,
    serialize_envelope_jsonl,
    validate_event_envelope,
    verify_envelope_stream,
)
from src.trunk.manifest import (
    COUPLED_CAPABILITY_MANIFEST,
    CoupledCapabilitySpec,
    capabilities_for_intent,
    get_capability,
    manifest_fingerprint,
    resolve_entrypoint,
    validate_manifest,
)
from src.trunk.types import (
    ALL_LAWS,
    VALID_INTENT_KINDS,
    CoupledDecisionDossier,
    PerturbationIntent,
)
from src.trunk.world_state import (
    CanonicalWorldState,
    CashWeekRecord,
    DockFlowRecord,
    GovernanceRecord,
    SkuRecord,
    SupplierContractRecord,
    WarehouseSpaceRecord,
)

_CONTRACT_FILE = Path(
    os.environ.get("NARVI_MELLON_CONTRACT_PATH")
    or (Path(__file__).resolve().parents[2] / "contracts" / "event-envelope" / "envelope.py")
)
MELLON_ENVELOPE_DIR = _CONTRACT_FILE.parent
_SEAM_ROOT = Path(
    os.environ.get("NARVI_SEAM_PATH")
    or (Path(__file__).resolve().parents[2] / "erp-control-seam")
)
ERP_SEAM_PUBLICAR = _SEAM_ROOT / "src" / "erp_control_seam" / "publicar_eventos.py"
PINNED_MELLON_FIRST_HASH = "c0642e4b2aeca42074222d2744e8324c9b005419755a14613518e852577f492b"


# --------------------------------------------------------------------- fixtures


def _full_state(*, budget_cap_e6: int = 50_000_000_000) -> CanonicalWorldState:
    return CanonicalWorldState.from_records(
        skus=[
            SkuRecord(
                sku_id="SKU-A",
                book_on_hand=400.0,
                on_order=0.0,
                daily_demand=40.0,
                demand_std_daily=6.0,
                reorder_point=200.0,
                days_since_last_sale=0.0,
                unit_cost_e6=10_000_000,
                list_price_e6=16_000_000,
                shelf_life_days=30.0,
                physical_count_qty=400.0,
            ),
            SkuRecord(
                sku_id="SKU-B",
                book_on_hand=900.0,
                on_order=0.0,
                daily_demand=1.5,
                days_since_last_sale=210.0,
                unit_cost_e6=12_000_000,
                list_price_e6=18_000_000,
                physical_count_qty=900.0,
            ),
        ],
        suppliers=[
            SupplierContractRecord(
                sku_id=sku,
                supplier_id=f"SUP-{sku}",
                agreed_price_e6=10_000_000,
                moq=100.0,
                order_multiple=10.0,
                dpo_days=30,
                payment_terms_source="stated",
                lead_time_measured_mean=5.0,
                lead_time_std=1.0,
                lead_time_p90=6.0,
                lead_time_declared=4.0,
                kraljic_quadrant="leverage",
                capacity_units=5000.0,
                qualified_alternates=3,
                switching_cost_e6=500_000_000,
            )
            for sku in ("SKU-A", "SKU-B")
        ],
        warehouse_spaces=[
            WarehouseSpaceRecord(
                location_id="WH-1",
                used_volume_m3=700.0,
                available_volume_m3=1000.0,
                overflow_3pl_cost_m3_day_e6=965_400,
            )
        ],
        sku_volumes_m3={"SKU-A": 0.15, "SKU-B": 0.05},
        dock_flows=[
            DockFlowRecord(
                location_id="WH-1",
                arrival_rate_lambda=100.0,
                exception_prob_pe=0.10,
                service_rate_h=16.0,
                staff_n=2,
                cv_arrival=1.0,
                cv_service=1.0,
            )
        ],
        cash_weeks=[
            CashWeekRecord(
                week_index=w,
                committed_outflow_week_e6=1_000_000_000,
                cash_cap_week_e6=8_000_000_000,
            )
            for w in range(14)
        ],
        budget_cap_total_e6=budget_cap_e6,
        wacc_annual="0.12",
        governance=GovernanceRecord(
            hat_thresholds={
                "comprador": 5000.0,
                "planner": 5000.0,
                "cfo": 5000.0,
                "comercial": 0.05,
                "transporte": 5000.0,
                "merma": 5000.0,
            },
            incentive_scheme="tco_aligned",
        ),
    )


def _sample_hat_inputs(sku: str = "SKU-A") -> HatInputs:
    return HatInputs(
        sku=sku,
        annual_demand=14_600.0,
        mean_weekly=280.0,
        std_weekly=42.0,
        lead_time_weeks=1.0,
        unit_cost=10.0,
        price_breaks=(
            PriceBreak(min_quantity=1, unit_cost=10.0),
            PriceBreak(min_quantity=500, unit_cost=9.6),
        ),
        price_breaks_assumed=False,
        config=HatConfig(
            order_cost=120.0,
            holding_rate=0.25,
            wacc=0.12,
            sl_target=0.95,
            gross_margin_rate=0.35,
        ),
    )


def _sample_negotiation_inputs(
    *,
    horizontal: bool = False,
) -> tuple[NegotiationContext, PrivateReservationVault, list[TcoBid]]:
    ctx = NegotiationContext(
        sku="SKU-A",
        kraljic_quadrant="leverage",
        qualified_alternates=3,
        lead_time_source="measured",
        lead_time_std_days=Decimal("1"),
        bypass_pressure_b=Decimal("0.3125"),
        participants_include_horizontal_competitors=horizontal,
        buyer_incentive_scheme="tco_aligned",
        lead_time_p90_days=Decimal("6"),
        days_to_stockout=Decimal("10"),
    )
    vault = PrivateReservationVault.create(
        sku="SKU-A",
        walk_away_tco_e6=11_750_000,
        batna_supplier_key="SUP-SECRET-BATNA-99",
        switching_cost_e6=500_000_000,
        minimum_dpo_days=45,
        salt="phase3-vault-salt-20261123",
    )
    bids = [
        TcoBid(
            supplier_key="SUP-1",
            sku="SKU-A",
            unit_price_e6=10_000_000,
            landed_per_unit_e6=10_000_000,
            dpo_days=30,
            moq_units=100,
            order_multiple=10,
            capacity_units=5000,
            measured_lead_time_std_days=Decimal("1"),
            expected_spoilage_e6=None,
            kingman_queue_penalty_e6=None,
            switching_cost_e6=500_000_000,
            is_incumbent=True,
            contains_untrusted_text=False,
        ),
        TcoBid(
            supplier_key="SUP-2",
            sku="SKU-A",
            unit_price_e6=9_800_000,
            landed_per_unit_e6=9_800_000,
            dpo_days=45,
            moq_units=100,
            order_multiple=10,
            capacity_units=5000,
            measured_lead_time_std_days=Decimal("1"),
            expected_spoilage_e6=None,
            kingman_queue_penalty_e6=None,
            switching_cost_e6=500_000_000,
            is_incumbent=False,
            contains_untrusted_text=False,
        ),
    ]
    return ctx, vault, bids


def _assert_valid_dossier(dossier: CoupledDecisionDossier) -> None:
    assert isinstance(dossier, CoupledDecisionDossier)
    assert len(dossier.verdicts) == 7
    assert tuple(v.law_id for v in dossier.verdicts) == ALL_LAWS
    assert dossier.conservation_delta_e6 == 0
    assert verify_guided(dossier.guided_outcome) == []


# ===================================================================== PHASE 2


def test_orchestrator_is_coupled_decision_classification():
    assert set(COUPLED_DECISION_KINDS) == set(VALID_INTENT_KINDS)
    assert len(COUPLED_DECISION_TOOLS) > 0
    for kind in VALID_INTENT_KINDS:
        assert Orchestrator.is_coupled_decision(kind) is True
        intent = PerturbationIntent(kind=kind, sku_ids=("SKU-A",), proposed_delta={"order_qty": 100})
        assert Orchestrator.is_coupled_decision(intent) is True

    tools = build_default_registry().list()
    assert len(tools) == 61
    coupled_tool = next(t for t in tools if t.key in COUPLED_DECISION_TOOLS)
    assert Orchestrator.is_coupled_decision(coupled_tool) is True
    assert Orchestrator.is_coupled_decision(coupled_tool.key) is True
    assert Orchestrator.is_coupled_decision("not_a_real_tool") is False
    assert Orchestrator.is_coupled_decision(12345) is False  # type: ignore[arg-type]


def test_orchestrator_run_coupled_deterministic_and_l3_citations_invariant():
    state = _full_state()
    intent = PerturbationIntent(
        kind="negotiation",
        sku_ids=("SKU-A",),
        proposed_delta={"order_qty": 300, "unit_price_e6": 10_000_000},
    )
    orch = Orchestrator(clients_root=None)

    d_plain_1 = orch.run_coupled(state, intent, now=1_700_000_000.0, include_l3_citations=False)
    d_plain_2 = orch.run_coupled(state, intent, now=1_700_000_000.0, include_l3_citations=False)
    d_cited = orch.run_coupled(state, intent, now=1_700_000_000.0, include_l3_citations=True)

    _assert_valid_dossier(d_plain_1)
    _assert_valid_dossier(d_cited)

    # Determinism across repeated calls
    assert d_plain_1.sha256_inputs == d_plain_2.sha256_inputs
    assert d_plain_1.verdicts == d_plain_2.verdicts
    assert d_plain_1.pr1_paths == d_plain_2.pr1_paths
    assert d_plain_1.guided_outcome == d_plain_2.guided_outcome

    # Strict L3 post-calculation invariance: citations NEVER alter numbers, verdicts, or sha256_inputs
    assert d_cited.sha256_inputs == d_plain_1.sha256_inputs
    assert d_cited.verdicts == d_plain_1.verdicts
    assert d_cited.conservation_delta_e6 == d_plain_1.conservation_delta_e6 == 0
    assert d_cited.evaluation_order == d_plain_1.evaluation_order
    assert d_cited.pr1_paths == d_plain_1.pr1_paths
    assert d_cited.guided_outcome == d_plain_1.guided_outcome
    assert "l3_citations" not in d_plain_1.law_context
    assert isinstance(d_cited.law_context.get("l3_citations"), tuple)
    assert all(isinstance(c, str) for c in d_cited.law_context["l3_citations"])


def test_orchestrator_run_coupled_l3_failure_is_non_blocking():
    class _BrokenKB:
        def ground_citations(self, *args, **kwargs):
            raise RuntimeError("simulated graph read failure")

    orch = Orchestrator(knowledge=_BrokenKB(), clients_root=None)  # type: ignore[arg-type]
    state = _full_state()
    intent = PerturbationIntent(kind="replenishment", sku_ids=("SKU-A",), proposed_delta={"order_qty": 200})

    d_base = orch.run_coupled(state, intent, include_l3_citations=False)
    d_cited = orch.run_coupled(state, intent, include_l3_citations=True)

    _assert_valid_dossier(d_cited)
    assert d_cited.sha256_inputs == d_base.sha256_inputs
    assert d_cited.verdicts == d_base.verdicts
    assert d_cited.law_context["l3_citations"] == ()


def test_orchestrator_run_backward_compatibility_and_60_tools_intact(tmp_path):
    registry = build_default_registry()
    assert len(registry.list()) == 61

    orch = Orchestrator(registry=registry, clients_root=None)
    res = orch.run("completely unrecognized xyzzy gibberish", out_dir=tmp_path)
    assert isinstance(res, JobResult)
    assert res.status == STATUS_NEEDS_CLARIFICATION
    assert res.guided is not None
    assert verify_guided(res.guided) == []


def test_adapter_sop_integrated_plan_full_and_degraded():
    report = run_integrated_plan(
        forecast={"SKU-A": 420.0, "SKU-B": 45.0},
        sku_inputs={
            "SKU-A": SkuPurchaseInputs(
                product_id="SKU-A",
                on_hand=120.0,
                unit_cost=10.0,
                reorder_point=200.0,
                incoming_po=0.0,
                payment_terms="net_30",
            ),
            "SKU-B": SkuPurchaseInputs(
                product_id="SKU-B",
                on_hand=900.0,
                unit_cost=12.0,
                reorder_point=50.0,
                incoming_po=0.0,
                payment_terms="net_30",
            ),
        },
        budget=5_000.0,
        cash_cap_per_week=8_000.0,
        as_of=date(2026, 11, 23),
    )

    dossier = evaluate_sop_integrated_plan(_full_state(), report, intent_kind="replenishment")
    _assert_valid_dossier(dossier)
    assert "adapter_sop_engine" in dossier.law_context
    meta = dossier.law_context["adapter_sop_engine"]
    assert isinstance(meta, dict)
    assert meta["source"] == "src.sop_engine.engine.IntegratedPlanReport"
    assert meta["n_skus"] == 2

    # Cash cut propagation
    dossier_cut = evaluate_sop_integrated_plan(_full_state(), report, intent_kind="cash_cut")
    _assert_valid_dossier(dossier_cut)
    assert dossier_cut.intent.kind == "cash_cut"

    # Honest Level-0 degradation on 2-CSV state (0 exceptions, NOT_EVALUABLE preserved)
    degraded = evaluate_sop_integrated_plan(level0_two_csv_state(), report)
    _assert_valid_dossier(degraded)
    assert len(degraded.unevaluable_laws) >= 4


def test_adapter_hat_decision_supports_tension_map_and_cross_impact():
    state = _full_state()
    hat_in = _sample_hat_inputs("SKU-A")
    tmap = tension_map(hat_in)
    base = baseline_plan(hat_in)
    prop = Candidate(order_quantity=base.order_quantity * 1.5, service_level=base.service_level)
    ci = measure_cross_impact(hat_in, base, prop, proposed_by="comprador")

    d_tmap = evaluate_hat_decision(state, tmap)
    d_tmap_override = evaluate_hat_decision(state, tmap, proposed_order_qty=Decimal("250"))
    d_ci = evaluate_hat_decision(state, ci)

    for d in (d_tmap, d_tmap_override, d_ci):
        _assert_valid_dossier(d)
        assert "adapter_hat_decision" in d.law_context

    assert d_tmap.law_context["adapter_hat_decision"]["source"] == "src.hat_council.TensionMap"  # type: ignore[index]
    assert d_tmap_override.intent.proposed_delta["order_qty"] == Decimal("250")
    assert d_ci.law_context["adapter_hat_decision"]["source"] == "src.cross_impact.CrossImpact"  # type: ignore[index]
    assert d_ci.intent.proposed_delta["proposed_by"] == "comprador"

    with pytest.raises(TypeError):
        evaluate_hat_decision(state, "invalid")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        evaluate_hat_decision(state, tmap, proposed_order_qty=-10)


def test_adapter_compra_paths_coupled_with_and_without_unit_cost_and_lead_time():
    state = _full_state()
    d_full = evaluate_compra_paths_coupled(
        state,
        sku="SKU-A",
        monto_compra=3_000.0,
        inventario_actual_valor=1_200.0,
        cogs_anual=146_000.0,
        ventas_anual=233_600.0,
        dio_objetivo_max=30.0,
        lead_time_dias=14.0,
    )
    _assert_valid_dossier(d_full)
    meta = d_full.law_context["adapter_compra_paths"]
    assert isinstance(meta, dict)
    assert meta["source"] == "src.decision_paths.compra_paths"
    assert meta["implied_order_qty"] == Decimal("300")
    assert len(meta["compra_paths"]) >= 3

    # Missing lead_time_dias and missing unit_cost_e6 in degraded state -> never fabricates unit cost
    no_cost_state = state.with_mask_disabled("skus", "has_unit_cost").with_mask_disabled(
        "suppliers", "has_agreed_price"
    )
    d_no_cost = evaluate_compra_paths_coupled(
        no_cost_state,
        sku="SKU-A",
        monto_compra=3_000.0,
        inventario_actual_valor=1_200.0,
        cogs_anual=146_000.0,
        ventas_anual=233_600.0,
        dio_objetivo_max=30.0,
        lead_time_dias=None,
    )
    _assert_valid_dossier(d_no_cost)
    assert d_no_cost.law_context["adapter_compra_paths"]["implied_order_qty"] is None  # type: ignore[index]


def test_adapter_negotiation_coupled_normal_and_antitrust_guaranteed_dossier():
    state = _full_state()

    # Normal leverage negotiation
    ctx, vault, bids = _sample_negotiation_inputs(horizontal=False)
    dossier, outcome = evaluate_negotiation_coupled(
        state, context=ctx, vault=vault, bids=bids, demand_units=300
    )
    _assert_valid_dossier(dossier)
    assert outcome.dossier == dossier
    assert outcome.guided_outcome.status == HANDOFF
    assert_no_vault_leak(dossier, vault, allowed_public_supplier_keys=frozenset({"SUP-1", "SUP-2"}))
    assert_no_vault_leak(outcome.guided_outcome, vault, allowed_public_supplier_keys=frozenset({"SUP-1", "SUP-2"}))

    # Antitrust horizontal competitor early exit STILL returns a non-None 7-law dossier
    ctx_anti, vault_anti, bids_anti = _sample_negotiation_inputs(horizontal=True)
    dossier_anti, outcome_anti = evaluate_negotiation_coupled(
        state, context=ctx_anti, vault=vault_anti, bids=bids_anti, demand_units=300
    )
    _assert_valid_dossier(dossier_anti)
    assert outcome_anti.dossier == dossier_anti
    assert outcome_anti.guided_outcome.status == ESCALATED
    assert dossier_anti.guided_outcome.status == ESCALATED
    assert_no_vault_leak(dossier_anti, vault_anti)


# ===================================================================== PHASE 3: MANIFEST


def test_manifest_validates_cleanly_and_fingerprint_is_deterministic():
    assert validate_manifest() == []
    assert len(COUPLED_CAPABILITY_MANIFEST) >= 9

    fp1 = manifest_fingerprint()
    fp2 = manifest_fingerprint()
    assert fp1 == fp2
    assert len(fp1) == 64 and all(ch in "0123456789abcdef" for ch in fp1)

    for spec in COUPLED_CAPABILITY_MANIFEST:
        fn = resolve_entrypoint(spec)
        assert callable(fn)
        assert get_capability(spec.capability_id) == spec

    for kind in VALID_INTENT_KINDS:
        caps = capabilities_for_intent(kind)
        assert len(caps) >= 2

    with pytest.raises(KeyError):
        get_capability("nonexistent.capability")


def test_manifest_drift_detection_negative_cases():
    base = list(COUPLED_CAPABILITY_MANIFEST)
    fp_base = manifest_fingerprint(base)

    # 1. Missing law from required_laws
    mut_laws = list(base)
    mut_laws[0] = replace(mut_laws[0], required_laws=ALL_LAWS[:6])
    errs = validate_manifest(mut_laws)
    assert any("required_laws" in e for e in errs), errs
    assert manifest_fingerprint(mut_laws) != fp_base

    # 2. Reordered laws in required_laws
    mut_order = list(base)
    mut_order[0] = replace(mut_order[0], required_laws=tuple(reversed(ALL_LAWS)))
    assert any("required_laws" in e for e in validate_manifest(mut_order))

    # 3. Missing / broken entrypoint callable
    mut_ep = list(base)
    mut_ep[0] = replace(mut_ep[0], entrypoint_callable="does_not_exist_callable")
    errs_ep = validate_manifest(mut_ep)
    assert any("failed to resolve" in e for e in errs_ep), errs_ep

    # 4. Missing / broken entrypoint module
    mut_mod = list(base)
    mut_mod[0] = replace(mut_mod[0], entrypoint_module="src.trunk.nonexistent_module")
    errs_mod = validate_manifest(mut_mod)
    assert any("failed to resolve" in e for e in errs_mod), errs_mod

    # 5. Safety violation: TIER_IRREVERSIBLE under autonomy_tier="T1"
    mut_tier = list(base)
    mut_tier[0] = replace(mut_tier[0], risk_tier=TIER_IRREVERSIBLE, autonomy_tier="T1")
    errs_tier = validate_manifest(mut_tier)
    assert any("TIER_IRREVERSIBLE" in e and "T1" in e for e in errs_tier), errs_tier

    # 6. Duplicate capability_id
    mut_dup = [*base, base[0]]
    errs_dup = validate_manifest(mut_dup)
    assert any("duplicate capability_id" in e for e in errs_dup), errs_dup

    # 7. Invalid intent_kinds
    mut_kind = list(base)
    mut_kind[0] = replace(mut_kind[0], intent_kinds=("bogus_kind",))  # type: ignore[arg-type]
    errs_kind = validate_manifest(mut_kind)
    assert any("invalid intent_kind" in e for e in errs_kind), errs_kind

    # 8. Invalid emits_event_type (uppercase/spaces violate event-envelope/1)
    mut_ev = list(base)
    mut_ev[0] = replace(mut_ev[0], emits_event_type="INVALID EVENT TYPE")
    errs_ev = validate_manifest(mut_ev)
    assert any("emits_event_type" in e for e in errs_ev), errs_ev

    # 9. Empty manifest
    assert validate_manifest(()) != []

    # 10. Valid custom subset passes when require_full_intent_coverage=False (default for custom)
    single_valid = (
        CoupledCapabilitySpec(
            capability_id="custom.negotiation.probe",
            intent_kinds=("negotiation",),
            required_laws=ALL_LAWS,
            autonomy_tier="T2",
            risk_tier=TIER_READ,
            entrypoint_module="src.trunk.dag",
            entrypoint_callable="evaluate_intent",
            emits_event_type="trunk.custom.probe",
            description="Custom single-intent capability spec.",
        ),
    )
    assert validate_manifest(single_valid) == []
    assert validate_manifest(single_valid, require_full_intent_coverage=True) != []


# ===================================================================== PHASE 3: EVENT BRIDGE


def _load_mellon_reference_envelope():
    if not (MELLON_ENVELOPE_DIR / "envelope.py").is_file():
        pytest.skip("Mellon event-envelope reference module not present on disk")
    spec = importlib.util.spec_from_file_location("mellon_envelope_ref", MELLON_ENVELOPE_DIR / "envelope.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_event_bridge_matches_mellon_reference_and_erp_seam_contract():
    menv = _load_mellon_reference_envelope()
    valid_path = MELLON_ENVELOPE_DIR / "examples" / "valid-stream.jsonl"
    if not valid_path.is_file():
        pytest.skip("Optional event-envelope example fixtures not bundled")
    valid_text = valid_path.read_text(encoding="utf-8")

    # Pinned hash check matching the event-envelope/1 contract README
    stream = deserialize_envelope_jsonl(valid_text)
    assert stream[0]["hash"] == PINNED_MELLON_FIRST_HASH
    assert envelope_hash(stream[0]) == PINNED_MELLON_FIRST_HASH
    assert verify_envelope_stream(stream) == []
    assert serialize_envelope_jsonl(stream) == valid_text

    # Every one of Mellon's 14 invalid cases MUST be rejected
    invalid_cases = json.loads(
        (MELLON_ENVELOPE_DIR / "examples" / "invalid-cases.json").read_text(encoding="utf-8")
    )
    assert len(invalid_cases) >= 14
    for case in invalid_cases:
        errs = verify_envelope_stream(case["stream"])
        assert errs, f"event_bridge failed to reject Mellon invalid case: {case['case']}"

    # Schema field parity with envelope.schema.json
    schema = json.loads((MELLON_ENVELOPE_DIR / "envelope.schema.json").read_text(encoding="utf-8"))
    assert tuple(schema["required"]) == tuple(menv.REQUIRED)
    assert schema["properties"]["contract"]["const"] == CONTRACT

    # Cross-check with erp-control-seam/publicar_eventos.py canonical chain check if present
    if ERP_SEAM_PUBLICAR.is_file():
        import sys

        seam_src = str(ERP_SEAM_PUBLICAR.parents[1])
        if seam_src not in sys.path:
            sys.path.insert(0, seam_src)
        from erp_control_seam import publicar_eventos as seam_pub

        assert seam_pub.verificar_cadena(stream) == []
        assert seam_pub.huella_sobre(stream[0]) == PINNED_MELLON_FIRST_HASH


def test_build_coupled_decision_envelope_and_jsonl_roundtrip(monkeypatch):
    state = _full_state()
    intent1 = PerturbationIntent(
        kind="replenishment",
        sku_ids=("SKU-A",),
        proposed_delta={"order_qty": Decimal("250.5"), "discount_pct": Decimal("0.05")},
    )
    dossier1 = evaluate_intent(state, intent1)

    env1 = build_coupled_decision_envelope(
        dossier1,
        producer="kern",
        tenant_id="Tenant Acme #01",
        occurred_at_utc="2026-11-23T14:00:00Z",
    )
    assert validate_event_envelope(env1) == []
    assert env1["contract"] == CONTRACT
    assert env1["producer"] == "kern"
    assert env1["seq"] == 1
    assert env1["prev_hash"] == GENESIS
    assert env1["kind"] == "proposal"
    assert env1["payload"]["conservation_delta_e6"] == 0
    assert env1["payload"]["proposed_delta"]["order_qty"] == "250.5"
    assert len(env1["payload"]["verdicts"]) == 7

    # Second chained envelope (ESCALATED -> kind="alert")
    intent2 = PerturbationIntent(
        kind="negotiation",
        sku_ids=("SKU-A",),
        proposed_delta={"order_qty": 300, "participants_include_horizontal_competitors": "true"},
        requires_irreversible_commit=True,
    )
    dossier2 = evaluate_intent(state, intent2)
    assert dossier2.guided_outcome.status == ESCALATED
    env2 = build_coupled_decision_envelope(
        dossier2,
        producer="kern",
        tenant_id="Tenant Acme #01",
        occurred_at_utc=datetime(2026, 11, 23, 14, 5, 0, tzinfo=timezone.utc),
        previous=env1,
    )
    assert env2["seq"] == 2
    assert env2["prev_hash"] == env1["hash"]
    assert env2["kind"] == "alert"

    # Third chained envelope (EXECUTED with signed HMAC Approval -> kind="execution" + signature_ref)
    monkeypatch.setenv("LINCHPIN_APPROVAL_SECRET", "phase3-test-hmac-secret-20261123")
    store = InMemoryStore({"SKU-A": {"order_qty": 0}})
    cs = stage(
        store,
        "erp:po",
        {"SKU-A": {"order_qty": 300}},
        risk_tier=TIER_IRREVERSIBLE,
        idempotency_key="phase3-exec-001",
    )
    now_ts = 1_700_000_000.0
    ap = approve(cs, approved_by="buyer-lead", now=now_ts, ttl_seconds=120.0)
    intent3 = PerturbationIntent(
        kind="replenishment",
        sku_ids=("SKU-A",),
        proposed_delta={"order_qty": 300},
        requires_irreversible_commit=True,
        approval=ap,
        changeset=cs,
    )
    dossier3 = evaluate_intent(state, intent3, now=now_ts)
    assert dossier3.guided_outcome.status == EXECUTED
    env3 = build_coupled_decision_envelope(
        dossier3,
        producer="kern",
        tenant_id="Tenant Acme #01",
        occurred_at_utc="2026-11-23T14:10:00Z",
        previous=env2,
    )
    assert env3["seq"] == 3
    assert env3["kind"] == "execution"
    assert isinstance(env3["signature_ref"], str) and env3["signature_ref"].startswith("hmac:")
    assert "buyer-lead" not in json.dumps(env3)

    # Stream verification + deterministic JSONL round-trip + Mellon cross-validation
    chain = [env1, env2, env3]
    assert verify_envelope_stream(chain) == []
    jsonl_a = serialize_envelope_jsonl(chain)
    jsonl_b = serialize_envelope_jsonl(chain)
    assert jsonl_a == jsonl_b
    roundtrip = deserialize_envelope_jsonl(jsonl_a)
    assert roundtrip == chain
    assert verify_envelope_stream(roundtrip) == []

    if (MELLON_ENVELOPE_DIR / "envelope.py").is_file():
        menv = _load_mellon_reference_envelope()
        assert menv.verify_stream(roundtrip) == []


def test_build_negotiation_audit_envelope_violations_and_clean():
    audit_viol = run_negotiation_level0_audit(
        po_lines=[
            {"sku": "SKU-A", "supplier_key": "SUP-1", "unit_price_e6": 10_000_000, "currency": "USD"},
            {"sku": "SKU-A", "supplier_key": "SUP-2", "unit_price_e6": 13_500_000, "currency": "USD"},
        ]
    )
    env_alert = build_negotiation_audit_envelope(
        audit_viol,
        producer="kern",
        tenant_id="acme",
        occurred_at_utc="2026-11-23T15:00:00Z",
    )
    assert validate_event_envelope(env_alert) == []
    assert env_alert["kind"] == "alert"
    assert env_alert["event_type"] == "negotiation.audit.level0"
    assert env_alert["payload"]["counts"]["violations"] >= 1

    # Sequence input with CLEAN + NOT_EVALUABLE -> kind="record"
    clean_seq = [
        NegotiationAssertionResult("NEG_L0_1_PRICE_DISPERSION", CLEAN, evaluated=4),
        NegotiationAssertionResult("NEG_L0_4_ITERATIVE_SPLIT_AND_PHANTOM_ANCHOR", NOT_EVALUABLE, reason="NO_AGREED_PRICES"),
    ]
    env_rec = build_negotiation_audit_envelope(
        clean_seq,
        producer="kern",
        tenant_id="acme",
        occurred_at_utc="2026-11-23T15:05:00Z",
        previous=env_alert,
    )
    assert env_rec["kind"] == "record"
    assert verify_envelope_stream([env_alert, env_rec]) == []

    if (MELLON_ENVELOPE_DIR / "envelope.py").is_file():
        menv = _load_mellon_reference_envelope()
        assert menv.verify_stream([env_alert, env_rec]) == []


def test_event_bridge_rejects_floats_and_non_utc_timestamps():
    state = _full_state()
    dossier = evaluate_intent(
        state,
        PerturbationIntent(kind="replenishment", sku_ids=("SKU-A",), proposed_delta={"order_qty": 100}),
    )

    # Local timezone offset string rejected
    with pytest.raises(ValueError, match="UTC"):
        build_coupled_decision_envelope(
            dossier, tenant_id="acme", occurred_at_utc="2026-11-23T11:00:00-03:00"
        )

    # Floats rejected by canonical_json_bytes, validate_event_envelope, and deserialize_envelope_jsonl
    with pytest.raises(ValueError, match="floating-point"):
        canonical_json_bytes({"qty": 12.5})

    env = build_coupled_decision_envelope(
        dossier, tenant_id="acme", occurred_at_utc="2026-11-23T15:00:00Z"
    )
    tampered = {**env, "payload": {**env["payload"], "bad_float": 3.14}}
    errs = validate_event_envelope(tampered)
    assert any("floating-point" in e for e in errs), errs
    with pytest.raises(ValueError):
        serialize_envelope_jsonl([tampered])
    with pytest.raises(ValueError, match="floating-point"):
        deserialize_envelope_jsonl('{"qty": 12.5}\n')


def test_event_bridge_zero_batna_and_vault_leak_enforcement():
    state = _full_state()
    ctx, vault, bids = _sample_negotiation_inputs(horizontal=False)
    dossier, _outcome = evaluate_negotiation_coupled(
        state, context=ctx, vault=vault, bids=bids, demand_units=300
    )

    # 1. Clean coupled negotiation dossier emits valid envelope with ZERO vault secrets
    env = build_coupled_decision_envelope(
        dossier,
        tenant_id="acme",
        occurred_at_utc="2026-11-23T16:00:00Z",
        private_vault=vault,
        allowed_public_supplier_keys=frozenset({"SUP-1", "SUP-2"}),
    )
    assert validate_event_envelope(env) == []
    serialized = serialize_envelope_jsonl([env])
    for marker in vault.sensitive_markers(include_batna=True):
        assert marker not in serialized
    assert "SUP-SECRET-BATNA-99" not in serialized
    assert "walk_away_tco" not in serialized
    assert "audit_salt_hash" not in serialized

    # 2. Adversarial leak: BATNA supplier key planted in proposed_delta -> DataFencingViolation
    leak_batna_dossier = evaluate_intent(
        state,
        PerturbationIntent(
            kind="negotiation",
            sku_ids=("SKU-A",),
            proposed_delta={"order_qty": 300, "note": "backup is SUP-SECRET-BATNA-99"},
        ),
    )
    with pytest.raises(DataFencingViolation):
        build_coupled_decision_envelope(
            leak_batna_dossier,
            tenant_id="acme",
            occurred_at_utc="2026-11-23T16:01:00Z",
            private_vault=vault,
        )

    # 3. Adversarial leak: walk_away_tco_e6 numeric value planted -> DataFencingViolation
    leak_price_dossier = evaluate_intent(
        state,
        PerturbationIntent(
            kind="negotiation",
            sku_ids=("SKU-A",),
            proposed_delta={"order_qty": 300, "unit_price_e6": vault.walk_away_tco_e6},
        ),
    )
    with pytest.raises(DataFencingViolation):
        build_coupled_decision_envelope(
            leak_price_dossier,
            tenant_id="acme",
            occurred_at_utc="2026-11-23T16:02:00Z",
            private_vault=vault,
        )

    # 4. Adversarial leak: forbidden vault key planted -> DataFencingViolation
    leak_key_dossier = evaluate_intent(
        state,
        PerturbationIntent(
            kind="negotiation",
            sku_ids=("SKU-A",),
            proposed_delta={"order_qty": 300, "batna": "redacted"},
        ),
    )
    with pytest.raises(DataFencingViolation):
        build_coupled_decision_envelope(
            leak_key_dossier,
            tenant_id="acme",
            occurred_at_utc="2026-11-23T16:03:00Z",
            private_vault=vault,
        )

    # 5. Adversarial leak: audit_salt_hash planted in operator_proposal_id -> DataFencingViolation
    leak_salt_dossier = evaluate_intent(
        state,
        PerturbationIntent(
            kind="negotiation",
            sku_ids=("SKU-A",),
            proposed_delta={"order_qty": 300},
            operator_proposal_id=f"op:{vault.audit_salt_hash}",
        ),
    )
    with pytest.raises(DataFencingViolation):
        build_coupled_decision_envelope(
            leak_salt_dossier,
            tenant_id="acme",
            occurred_at_utc="2026-11-23T16:04:00Z",
            private_vault=vault,
        )
