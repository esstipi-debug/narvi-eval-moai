"""Suite unitaria y propiedades Hypothesis (P-TRUNK-1..6) del Tronco Operativo Canónico.

Verifica los contratos tipados (`types.py`), las 5 vistas SoA con máscaras `has_*`
(`world_state.py`), las 7 Leyes de Conservación (`laws.py`) y la propagación
topológica del `OperationalConstraintDAG` (`dag.py`), con perfil determinista `kern`,
`max_examples=200`, aritmética en enteros/centavos (`*_e6`) y `Decimal(prec=100)`.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from nosilo_core.guided import ESCALATED, EXECUTED, HANDOFF, OPTIONS, as_executed, verify_guided
from nosilo_core.writeback import (
    TIER_IRREVERSIBLE,
    Approval,
    InMemoryStore,
    approve,
    stage,
)
from src.sop_engine.cash_plan import TERMS_ASSUMED, TERMS_STATED, payment_week
from src.trunk import (
    ALL_LAWS,
    TOPOLOGICAL_ORDERS,
    CanonicalWorldState,
    CashWeekRecord,
    CoupledDecisionDossier,
    DockFlowRecord,
    GovernanceRecord,
    LawGateProtocol,
    LawVerdict,
    OperationalConstraintDAG,
    PerturbationIntent,
    SkuRecord,
    SupplierContractRecord,
    WarehouseSpaceRecord,
    build_default_law_gates,
    evaluate_intent,
    load_level0_from_csvs,
    load_level0_from_rows,
)

WT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DEMAND_CSV = WT_ROOT / "data" / "sample_demand.csv"
SAMPLE_STOCK_CSV = WT_ROOT / "data" / "sample_stock_snapshot.csv"
SAMPLE_RECEIPTS_CSV = WT_ROOT / "data" / "sample_receipts_portfolio.csv"


# ── Helpers de escenarios canónicos limpios ──────────────────────────────────


def _healthy_world_state(
    *,
    book_on_hand: float = 500.0,
    physical_count_qty: float = 500.0,
    on_order: float = 100.0,
    daily_demand: float = 10.0,
    unit_cost_e6: int = 10_000_000,
    list_price_e6: int = 20_000_000,
    shelf_life_days: float = 120.0,
    is_perishable: bool = True,
    lead_time_mean: float = 14.0,
    lead_time_std: float = 2.0,
    lead_time_p90: float = 18.0,
    dpo_days: int = 30,
    payment_terms_source: str = TERMS_STATED,
    moq: float = 50.0,
    unit_volume_m3: float = 0.05,
    used_volume_m3: float = 100.0,
    available_volume_m3: float = 200.0,
    overflow_3pl_cost_m3_day_e6: int = 500_000,
    arrival_rate_lambda: float = 20.0,
    exception_prob_pe: float = 0.10,
    service_rate_h: float = 2.0,
    staff_n: int = 3,
    committed_outflow_e6: int = 500_000_000,
    cash_cap_e6: int = 5_000_000_000,
    incentive_scheme: str = "tco_aligned",
    kraljic_quadrant: str = "leverage",
    qualified_alternates: int = 3,
    switching_cost_e6: int = 250_000_000,
    participants_include_horizontal_competitors: bool = False,
) -> CanonicalWorldState:
    due_w = payment_week(max(0, dpo_days))
    weeks = [
        CashWeekRecord(
            week_index=w,
            committed_outflow_week_e6=committed_outflow_e6,
            cash_cap_week_e6=cash_cap_e6,
        )
        for w in range(0, max(12, due_w + 8))
    ]
    return CanonicalWorldState.from_records(
        skus=[
            SkuRecord(
                sku_id="SKU-1",
                book_on_hand=book_on_hand,
                on_order=on_order,
                daily_demand=daily_demand,
                demand_std_daily=2.0,
                reorder_point=120.0,
                days_since_last_sale=2.0,
                unit_cost_e6=unit_cost_e6,
                list_price_e6=list_price_e6,
                shelf_life_days=shelf_life_days,
                is_perishable=is_perishable,
                physical_count_qty=physical_count_qty,
            )
        ],
        suppliers=[
            SupplierContractRecord(
                sku_id="SKU-1",
                supplier_id="SUP-A",
                agreed_price_e6=unit_cost_e6,
                moq=moq,
                order_multiple=10.0,
                dpo_days=dpo_days,
                payment_terms_source=payment_terms_source,
                lead_time_measured_mean=lead_time_mean,
                lead_time_std=lead_time_std,
                lead_time_p90=lead_time_p90,
                lead_time_declared=lead_time_mean,
                kraljic_quadrant=kraljic_quadrant,
                capacity_units=5000.0,
                qualified_alternates=qualified_alternates,
                switching_cost_e6=switching_cost_e6,
            )
        ],
        warehouse_spaces=[
            WarehouseSpaceRecord(
                location_id="WH-1",
                used_volume_m3=used_volume_m3,
                available_volume_m3=available_volume_m3,
                overflow_3pl_cost_m3_day_e6=overflow_3pl_cost_m3_day_e6,
            )
        ],
        sku_volumes_m3={"SKU-1": unit_volume_m3},
        dock_flows=[
            DockFlowRecord(
                location_id="WH-1",
                arrival_rate_lambda=arrival_rate_lambda,
                exception_prob_pe=exception_prob_pe,
                service_rate_h=service_rate_h,
                staff_n=staff_n,
                max_wait_limit_hours=4.0,
                demurrage_cost_per_hour_e6=85_000_000,
            )
        ],
        cash_weeks=weeks,
        budget_cap_total_e6=20_000_000_000,
        wacc_annual=Decimal("0.12"),
        governance=GovernanceRecord(
            hat_thresholds={
                "comprador": 5000.0,
                "planner": 5000.0,
                "cfo": 5000.0,
                "comercial": 0.05,
                "transporte": 5000.0,
                "merma": 5000.0,
            },
            incentive_scheme=incentive_scheme,  # type: ignore[arg-type]
            participants_include_horizontal_competitors=participants_include_horizontal_competitors,
        ),
        as_of_date=date(2026, 11, 23),
    )


# ── 1. Pruebas unitarias de contratos (`types.py`) ───────────────────────────


def test_law_verdict_strict_invariants():
    # NOT_EVALUABLE rechaza metric_value != None, missing_columns vacio o risk vacio
    with pytest.raises(ValueError, match="metric_value is None"):
        LawVerdict(
            law_id="L1_MASA_FISICA",
            status="NOT_EVALUABLE",
            evidence_chip="no_medido",
            metric_value=Decimal("0"),
            limit_value=None,
            missing_columns=("cycle_counts",),
            risk_if_skipped="riesgo",
        )
    with pytest.raises(ValueError, match="missing_columns"):
        LawVerdict(
            law_id="L1_MASA_FISICA",
            status="NOT_EVALUABLE",
            evidence_chip="no_medido",
            metric_value=None,
            limit_value=None,
            missing_columns=(),
            risk_if_skipped="riesgo",
        )
    with pytest.raises(ValueError, match="risk_if_skipped"):
        LawVerdict(
            law_id="L1_MASA_FISICA",
            status="NOT_EVALUABLE",
            evidence_chip="no_medido",
            metric_value=None,
            limit_value=None,
            missing_columns=("cycle_counts",),
            risk_if_skipped="",
        )
    with pytest.raises(ValueError, match="evidence_chip"):
        LawVerdict(
            law_id="L1_MASA_FISICA",
            status="NOT_EVALUABLE",
            evidence_chip="medido",
            metric_value=None,
            limit_value=None,
            missing_columns=("cycle_counts",),
            risk_if_skipped="riesgo",
        )
    # PASSED / VIOLATIONS rechazan metric_value is None
    with pytest.raises(ValueError, match="Decimal finito"):
        LawVerdict(
            law_id="L3_ESPACIO_M3",
            status="PASSED",
            evidence_chip="medido",
            metric_value=None,
            limit_value=Decimal("100"),
        )
    with pytest.raises(ValueError, match="risk_if_skipped"):
        LawVerdict(
            law_id="L3_ESPACIO_M3",
            status="VIOLATIONS",
            evidence_chip="medido",
            metric_value=Decimal("120"),
            limit_value=Decimal("100"),
            risk_if_skipped="",
        )


def test_coupled_dossier_strict_invariants():
    intent = PerturbationIntent(kind="replenishment", sku_ids=("SKU-1",), proposed_delta={"order_qty": 100})
    good_verdicts = tuple(
        LawVerdict(
            law_id=lid,
            status="PASSED",
            evidence_chip="medido",
            metric_value=Decimal("0"),
            limit_value=Decimal("1"),
        )
        for lid in ALL_LAWS
    )
    ok_outcome = as_executed("ok")
    sha = "a" * 64

    # Menos de 7 leyes -> falla
    with pytest.raises(ValueError, match="exactamente 7"):
        CoupledDecisionDossier(
            intent=intent,
            verdicts=good_verdicts[:6],
            conservation_delta_e6=0,
            pr1_paths=(),
            guided_outcome=ok_outcome,
            sha256_inputs=sha,
        )
    # Orden alterado -> falla
    swapped = (good_verdicts[1], good_verdicts[0]) + good_verdicts[2:]
    with pytest.raises(ValueError, match="orden canónico"):
        CoupledDecisionDossier(
            intent=intent,
            verdicts=swapped,
            conservation_delta_e6=0,
            pr1_paths=(),
            guided_outcome=ok_outcome,
            sha256_inputs=sha,
        )
    # conservation_delta_e6 != 0 -> falla
    with pytest.raises(ValueError, match="conservación exacta"):
        CoupledDecisionDossier(
            intent=intent,
            verdicts=good_verdicts,
            conservation_delta_e6=1,
            pr1_paths=(),
            guided_outcome=ok_outcome,
            sha256_inputs=sha,
        )


def test_all_gates_conform_to_protocol():
    gates = build_default_law_gates()
    assert tuple(gates.keys()) == ALL_LAWS
    for lid, gate in gates.items():
        assert isinstance(gate, LawGateProtocol)
        assert gate.law_id == lid


# ── 2. Pruebas de Estado Canónico (`world_state.py`) y Nivel 0 ───────────────


def test_aos_soa_roundtrip_and_absent_never_collapses():
    state = CanonicalWorldState.from_records(
        skus=[
            SkuRecord(sku_id="A", book_on_hand=100.0, daily_demand=5.0),
            SkuRecord(sku_id="B", book_on_hand=0.0, daily_demand=0.0, unit_cost_e6=12_500_000),
        ]
    )
    assert bool(state.skus.has_unit_cost[0]) is False
    assert state.skus.unit_cost_e6[0] is None
    assert bool(state.skus.has_unit_cost[1]) is True
    assert state.skus.unit_cost_e6[1] == 12_500_000
    assert bool(state.skus.has_on_order[0]) is False
    assert np.isnan(state.skus.on_order[0])

    recs = state.skus.to_records()
    assert recs[0].unit_cost_e6 is None
    assert recs[0].on_order is None
    assert recs[1].book_on_hand == Decimal("0")
    assert recs[1].unit_cost_e6 == 12_500_000


def test_level0_two_csvs_honest_degradation():
    state = load_level0_from_csvs(SAMPLE_DEMAND_CSV, SAMPLE_STOCK_CSV)
    intent = PerturbationIntent(
        kind="replenishment",
        sku_ids=("SKU-001",),
        proposed_delta={"order_qty": 50},
    )
    dossier = evaluate_intent(state, intent)
    assert len(dossier.verdicts) == 7
    assert tuple(v.law_id for v in dossier.verdicts) == ALL_LAWS
    assert dossier.conservation_delta_e6 == 0
    assert verify_guided(dossier.guided_outcome) == []

    # Con solo 2 CSVs (ventas + stock): L1, L2, L3, L5, L6, L7 deben salir NOT_EVALUABLE (nunca PASSED)
    for lid in (
        "L1_MASA_FISICA",
        "L2_TIEMPO_COBERTURA",
        "L3_ESPACIO_M3",
        "L5_COLAS_BYPASS",
        "L6_CAJA_SEMANAL",
        "L7_INCENTIVOS_AUTORIDAD",
    ):
        v = dossier.verdict_for(lid)
        assert v.status == "NOT_EVALUABLE", f"{lid} no puede aprobar sin insumos"
        assert v.metric_value is None
        assert v.evidence_chip == "no_medido"
        assert len(v.missing_columns) > 0
        assert v.risk_if_skipped.strip() != ""

    # L4 evalua E&O honestamente con on_hand + daily_demand (SKU-001 tiene 320 / 6 = 53.3d -> HEALTHY)
    v4 = dossier.verdict_for("L4_ABSORCION_ENTROPIA")
    assert v4.status == "PASSED"


def test_level0_with_sample_receipts_measures_real_lead_time():
    state = load_level0_from_csvs(
        SAMPLE_DEMAND_CSV,
        SAMPLE_STOCK_CSV,
        receipts_csv=SAMPLE_RECEIPTS_CSV,
    )
    # Hidraulica Austral declara 75d y entrega ~30d; Rodamientos Andes declara 21d y entrega >21d
    idx_h = [i for i, s in enumerate(state.suppliers.supplier_ids) if s == "Hidraulica Austral"]
    idx_r = [i for i, s in enumerate(state.suppliers.supplier_ids) if s == "Rodamientos Andes"]
    assert idx_h and idx_r
    assert bool(state.suppliers.has_lead_time_measured[idx_h[0]]) is True
    assert state.suppliers.lead_time_measured_mean[idx_h[0]] < 45.0
    assert state.suppliers.lead_time_declared[idx_h[0]] == 75.0
    assert bool(state.suppliers.has_lead_time_measured[idx_r[0]]) is True
    assert state.suppliers.lead_time_p90[idx_r[0]] > 21.0


# ── 3. Pruebas de las 7 Leyes y Propagación DAG ──────────────────────────────


def test_clean_state_passes_all_7_laws_and_topological_orders():
    state = _healthy_world_state()
    intent = PerturbationIntent(
        kind="replenishment",
        sku_ids=("SKU-1",),
        proposed_delta={"order_qty": 100},
    )
    dossier = evaluate_intent(state, intent)
    assert dossier.all_passed
    assert dossier.evaluation_order == TOPOLOGICAL_ORDERS["replenishment"]
    assert dossier.conservation_delta_e6 == 0
    assert verify_guided(dossier.guided_outcome) == []
    assert dossier.guided_outcome.status == OPTIONS

    # Verificar ordenes topologicos especificos por kind
    dag = OperationalConstraintDAG()
    assert dag.order_for("cash_cut")[0] == "L6_CAJA_SEMANAL"
    assert dag.order_for("freight_consolidation")[0] == "L5_COLAS_BYPASS"
    assert dag.order_for("negotiation")[:4] == (
        "L1_MASA_FISICA",
        "L2_TIEMPO_COBERTURA",
        "L4_ABSORCION_ENTROPIA",
        "L3_ESPACIO_M3",
    )


def test_l1_phantom_stock_degrades_l2_chip_and_reduces_effective_runway():
    # Libro dice 400 (runway libro 40d > lt 18d), pero fisico real es 100 (runway real 10d + 0 < 18d!)
    state = _healthy_world_state(
        book_on_hand=400.0,
        physical_count_qty=100.0,
        on_order=0.0,
        daily_demand=10.0,
        lead_time_p90=18.0,
    )
    intent = PerturbationIntent(kind="replenishment", sku_ids=("SKU-1",), proposed_delta={"order_qty": 50})
    dossier = evaluate_intent(state, intent)
    v1 = dossier.verdict_for("L1_MASA_FISICA")
    v2 = dossier.verdict_for("L2_TIEMPO_COBERTURA")
    assert v1.status == "VIOLATIONS"
    assert v2.status == "VIOLATIONS"
    # Regla dura P-NEG-8 / §3.2b: bajo S4 abierto, runway JAMAS puede reportar chip "medido"
    assert v2.evidence_chip == "declarado"
    assert v2.limit_value == Decimal("10")


def test_l2_promo_coverage_and_declared_lt_never_passes():
    # SHOCK-2 estilo: promo +40%, runway = 15d vs lead_time_p90 = 38d
    state = _healthy_world_state(
        book_on_hand=210.0,
        physical_count_qty=210.0,
        on_order=0.0,
        daily_demand=10.0,  # con +40% -> 14/d => runway = 210 / 14 = 15d
        lead_time_mean=30.0,
        lead_time_std=5.0,
        lead_time_p90=38.0,
    )
    intent = PerturbationIntent(
        kind="promo_markdown",
        sku_ids=("SKU-1",),
        proposed_delta={"promo_lift_pct": Decimal("0.40")},
    )
    dossier = evaluate_intent(state, intent)
    v2 = dossier.verdict_for("L2_TIEMPO_COBERTURA")
    assert v2.status == "VIOLATIONS"
    assert v2.metric_value == Decimal("38")
    assert v2.limit_value == Decimal("15")
    assert dossier.law_context["L2_TIEMPO_COBERTURA"]["min_viable_delay_days"] == Decimal("23")

    # Si se apaga lead_time_measured (quedando solo lead_time_declared), L2 debe ser NOT_EVALUABLE
    degraded = state.with_mask_disabled("suppliers", "has_lead_time_measured")
    d2 = evaluate_intent(degraded, intent)
    assert d2.verdict_for("L2_TIEMPO_COBERTURA").status == "NOT_EVALUABLE"


def test_l3_l4_l6_moq_3x_trap_vetoed_and_staggered_fixes():
    # SHOCK-1 estilo: MOQ 3x en perecible con bodega al 88% y tope de caja semanal
    state = _healthy_world_state(
        book_on_hand=150.0,
        physical_count_qty=150.0,
        daily_demand=10.0,
        shelf_life_days=45.0,       # absorcion max = 450 - 120 = 330 u
        unit_volume_m3=0.10,
        used_volume_m3=176.0,       # 88% de 200 m3 -> solo 24 m3 libres (240 u max)
        available_volume_m3=200.0,
        moq=600.0,                  # MOQ 3x excede m3 (60 m3) y vida util (600 > 330)
        unit_cost_e6=10_000_000,
        committed_outflow_e6=4_500_000_000,
        cash_cap_e6=5_000_000_000,  # solo $500 headroom semanal; 600 * $9 = $5,400 rompe L6
        incentive_scheme="ppv_only",
    )
    intent_single = PerturbationIntent(
        kind="negotiation",
        sku_ids=("SKU-1",),
        proposed_delta={
            "order_qty": 600,
            "moq_qty": 600,
            "unit_price_discount_pct": Decimal("0.10"),
        },
    )
    dossier = evaluate_intent(state, intent_single)
    assert dossier.verdict_for("L3_ESPACIO_M3").status == "VIOLATIONS"
    assert dossier.verdict_for("L4_ABSORCION_ENTROPIA").status == "VIOLATIONS"
    assert dossier.verdict_for("L6_CAJA_SEMANAL").status == "VIOLATIONS"
    assert dossier.verdict_for("L7_INCENTIVOS_AUTORIDAD").status == "VIOLATIONS"
    assert dossier.guided_outcome.status == HANDOFF  # negotiation es irreversible sin HMAC
    assert verify_guided(dossier.guided_outcome) == []

    # Entrega escalonada en 4 olas de 150 u (15 m3 <= 24 m3, 150 <= 330 u)
    intent_staggered = PerturbationIntent(
        kind="replenishment",
        sku_ids=("SKU-1",),
        proposed_delta={
            "order_qty": 600,
            "delivery_splits": 4,
            "unit_price_discount_pct": Decimal("0.10"),
        },
    )
    d_stag = evaluate_intent(state, intent_staggered)
    assert d_stag.verdict_for("L3_ESPACIO_M3").status == "PASSED"
    assert d_stag.verdict_for("L4_ABSORCION_ENTROPIA").status == "PASSED"
    assert d_stag.conservation_delta_e6 == 0


def test_l4_excess_and_dead_block_volume_purchase():
    state = _healthy_world_state(
        book_on_hand=2000.0,
        physical_count_qty=2000.0,
        daily_demand=5.0,  # 400 dias de cobertura -> EXCESS (> 90d)
        is_perishable=False,
    )
    state_np = CanonicalWorldState.from_records(
        skus=[
            SkuRecord(
                sku_id="SKU-DEAD",
                book_on_hand=500.0,
                physical_count_qty=500.0,
                on_order=0.0,
                daily_demand=0.0,
                days_since_last_sale=240.0,
                unit_cost_e6=10_000_000,
                is_perishable=False,
            )
        ]
    )
    intent_ex = PerturbationIntent(kind="replenishment", sku_ids=("SKU-1",), proposed_delta={"order_qty": 200})
    assert evaluate_intent(state, intent_ex).verdict_for("L4_ABSORCION_ENTROPIA").status == "VIOLATIONS"

    intent_dead = PerturbationIntent(kind="negotiation", sku_ids=("SKU-DEAD",), proposed_delta={"order_qty": 100})
    assert evaluate_intent(state_np, intent_dead).verdict_for("L4_ABSORCION_ENTROPIA").status == "VIOLATIONS"


def test_l5_dock_congestion_and_bypass_pressure():
    # Base: lambda=15, pe=0.15, h=2.0, n=3 -> B = 2.25 / 6 = 0.375 (subcritico)
    # 4 camiones consolidados -> lambda_eff = 60 -> B = 9 / 6 = 1.50 (supercritico >= 0.80)
    state = _healthy_world_state(arrival_rate_lambda=15.0, exception_prob_pe=0.15, service_rate_h=2.0, staff_n=3)
    intent = PerturbationIntent(
        kind="freight_consolidation",
        sku_ids=("SKU-1",),
        proposed_delta={"trucks_consolidated": 4, "order_qty": 100},
    )
    dossier = evaluate_intent(state, intent)
    v5 = dossier.verdict_for("L5_COLAS_BYPASS")
    assert v5.status == "VIOLATIONS"
    assert v5.metric_value >= Decimal("0.80")
    assert dossier.evaluation_order[0] == "L5_COLAS_BYPASS"


def test_l6_terms_assumed_emits_not_evaluable():
    state = _healthy_world_state(payment_terms_source=TERMS_ASSUMED)
    intent = PerturbationIntent(kind="replenishment", sku_ids=("SKU-1",), proposed_delta={"order_qty": 100})
    dossier = evaluate_intent(state, intent)
    v6 = dossier.verdict_for("L6_CAJA_SEMANAL")
    assert v6.status == "NOT_EVALUABLE"
    assert v6.metric_value is None
    assert "payment_terms_stated" in v6.missing_columns


def test_l7_antitrust_kraljic_veto_and_hmac_authority(monkeypatch):
    # 1. Competidores horizontales -> ESCALATED LEGAL
    state_at = _healthy_world_state(participants_include_horizontal_competitors=True)
    intent = PerturbationIntent(kind="negotiation", sku_ids=("SKU-1",), proposed_delta={"order_qty": 50})
    d_at = evaluate_intent(state_at, intent)
    assert d_at.guided_outcome.status == ESCALATED
    assert d_at.verdict_for("L7_INCENTIVOS_AUTORIDAD").status == "VIOLATIONS"

    # 2. Kraljic bottleneck + reverse_auction -> VETO
    state_bn = _healthy_world_state(kraljic_quadrant="bottleneck", qualified_alternates=1)
    intent_auc = PerturbationIntent(
        kind="negotiation",
        sku_ids=("SKU-1",),
        proposed_delta={"order_qty": 50, "negotiation_mode": "reverse_auction"},
    )
    d_bn = evaluate_intent(state_bn, intent_auc)
    assert d_bn.verdict_for("L7_INCENTIVOS_AUTORIDAD").status == "VIOLATIONS"
    assert "VETO_AUCTION_ON_SPECIFIC_ASSETS" in d_bn.verdict_for("L7_INCENTIVOS_AUTORIDAD").detail

    # 3. Pre-mesa limpia (sin commit irreversible): L7 PASSED pero guided_outcome NUNCA es EXECUTED (T15 -> HANDOFF)
    state_ok = _healthy_world_state()
    intent_prep = PerturbationIntent(
        kind="negotiation",
        sku_ids=("SKU-1",),
        proposed_delta={"order_qty": 100},
    )
    d_prep = evaluate_intent(state_ok, intent_prep)
    assert d_prep.all_passed
    assert d_prep.guided_outcome.status == HANDOFF
    assert d_prep.guided_outcome.status != EXECUTED

    # 4. TIER_IRREVERSIBLE con Approval HMAC valido <= 120s -> EXECUTED; vencido / alterado -> HANDOFF
    monkeypatch.setenv("LINCHPIN_APPROVAL_SECRET", "test-secret-trunk-2026")
    store = InMemoryStore({"SKU-1": {"order_qty": 0}})
    cs = stage(store, "erp_po", {"SKU-1": {"order_qty": 100}}, risk_tier=TIER_IRREVERSIBLE, idempotency_key="po-1")
    valid_app = approve(cs, approved_by="marcos", now=1000.0, ttl_seconds=120.0)

    intent_ok = PerturbationIntent(
        kind="negotiation",
        sku_ids=("SKU-1",),
        proposed_delta={"order_qty": 100},
        requires_irreversible_commit=True,
        approval=valid_app,
        changeset=cs,
    )
    d_ok = evaluate_intent(state_ok, intent_ok, now=1050.0)
    assert d_ok.all_passed
    assert d_ok.guided_outcome.status == EXECUTED

    # Expirado (> 120s) -> bloqueado (HANDOFF)
    d_exp = evaluate_intent(state_ok, intent_ok, now=1121.0)
    assert d_exp.verdict_for("L7_INCENTIVOS_AUTORIDAD").status == "VIOLATIONS"
    assert d_exp.guided_outcome.status != EXECUTED

    # Firma forjada -> bloqueado (HANDOFF)
    forged = Approval(cs.idempotency_key, cs.content_hash, "attacker", 1100.0, "0" * 64)
    intent_forged = replace(intent_ok, approval=forged)
    d_forged = evaluate_intent(state_ok, intent_forged, now=1050.0)
    assert d_forged.verdict_for("L7_INCENTIVOS_AUTORIDAD").status == "VIOLATIONS"
    assert d_forged.guided_outcome.status != EXECUTED


def test_verifier_defects_regression_suite(monkeypatch):
    """Regresión explícita sobre los 6 defectos adversariales detectados por @verifier (#7)."""
    monkeypatch.setenv("LINCHPIN_APPROVAL_SECRET", "verifier-secret-2026")
    state_ok = _healthy_world_state()

    # Defecto 1a: aprobar changeset con risk_tier="read" NO puede autorizar TIER_IRREVERSIBLE
    store = InMemoryStore({"SKU-1": {"order_qty": 0}})
    cs_read = stage(store, "erp_po", {"SKU-1": {"order_qty": 100}}, risk_tier="read", idempotency_key="po-read")
    app_read = approve(cs_read, approved_by="marcos", now=1000.0, ttl_seconds=120.0)
    d_read = evaluate_intent(
        state_ok,
        PerturbationIntent(
            kind="negotiation",
            sku_ids=("SKU-1",),
            proposed_delta={"order_qty": 100},
            requires_irreversible_commit=True,
            approval=app_read,
            changeset=cs_read,
        ),
        now=1050.0,
    )
    assert d_read.verdict_for("L7_INCENTIVOS_AUTORIDAD").status == "VIOLATIONS"
    assert d_read.guided_outcome.status != EXECUTED

    # Defecto 1b: aprobar qty=1 y ejecutar qty=100 -> RECHAZADO
    cs_qty1 = stage(store, "erp_po", {"SKU-1": {"order_qty": 1}}, risk_tier=TIER_IRREVERSIBLE, idempotency_key="po-1u")
    app_qty1 = approve(cs_qty1, approved_by="marcos", now=1000.0, ttl_seconds=120.0)
    d_mismatch = evaluate_intent(
        state_ok,
        PerturbationIntent(
            kind="negotiation",
            sku_ids=("SKU-1",),
            proposed_delta={"order_qty": 100},
            requires_irreversible_commit=True,
            approval=app_qty1,
            changeset=cs_qty1,
        ),
        now=1050.0,
    )
    assert d_mismatch.verdict_for("L7_INCENTIVOS_AUTORIDAD").status == "VIOLATIONS"
    assert d_mismatch.guided_outcome.status != EXECUTED

    # Defecto 1c (#11): aprobar solo order_qty=100 NO puede autorizar unit_price_e6=40M (global o por SKU)
    cs_qty_only = stage(store, "erp_po", {"SKU-1": {"order_qty": 100}}, risk_tier=TIER_IRREVERSIBLE, idempotency_key="po-qty-only")
    app_qty_only = approve(cs_qty_only, approved_by="marcos", now=1000.0, ttl_seconds=120.0)
    for price_key in ("unit_price_e6", "unit_price_e6:SKU-1"):
        d_unapproved_price = evaluate_intent(
            state_ok,
            PerturbationIntent(
                kind="negotiation",
                sku_ids=("SKU-1",),
                proposed_delta={"order_qty": 100, price_key: 40_000_000},
                requires_irreversible_commit=True,
                approval=app_qty_only,
                changeset=cs_qty_only,
            ),
            now=1050.0,
        )
        assert d_unapproved_price.verdict_for("L7_INCENTIVOS_AUTORIDAD").status == "VIOLATIONS"
        assert d_unapproved_price.guided_outcome.status != EXECUTED

    # Aprobando explícitamente order_qty + unit_price_e6 -> sí autoriza
    cs_qty_price = stage(
        store,
        "erp_po",
        {"SKU-1": {"order_qty": 100, "unit_price_e6": 10_000_000}},
        risk_tier=TIER_IRREVERSIBLE,
        idempotency_key="po-qty-price",
    )
    app_qty_price = approve(cs_qty_price, approved_by="marcos", now=1000.0, ttl_seconds=120.0)
    d_bound_price = evaluate_intent(
        state_ok,
        PerturbationIntent(
            kind="negotiation",
            sku_ids=("SKU-1",),
            proposed_delta={"order_qty": 100, "unit_price_e6": 10_000_000},
            requires_irreversible_commit=True,
            approval=app_qty_price,
            changeset=cs_qty_price,
        ),
        now=1050.0,
    )
    assert d_bound_price.all_passed
    assert d_bound_price.guided_outcome.status == EXECUTED

    # Defecto 2: Kraljic veto fail-closed cuando falta cuadrante, alternos o proveedor;
    # y jamás queda oculto tras NOT_EVALUABLE si faltan hat_thresholds.
    state_no_kraljic = state_ok.with_mask_disabled("suppliers", "has_kraljic").with_mask_disabled(
        "suppliers", "has_qualified_alternates"
    ).with_mask_disabled("governance", "has_hat_thresholds")
    d_veto = evaluate_intent(
        state_no_kraljic,
        PerturbationIntent(
            kind="negotiation",
            sku_ids=("SKU-1",),
            proposed_delta={"order_qty": 50, "negotiation_mode": "reverse_auction"},
        ),
        now=1100.0,
    )
    assert d_veto.verdict_for("L7_INCENTIVOS_AUTORIDAD").status == "VIOLATIONS"
    assert "VETO_AUCTION_ON_SPECIFIC_ASSETS" in d_veto.verdict_for("L7_INCENTIVOS_AUTORIDAD").detail

    # Defecto 4: caminos PR-1 del motor se re-evalúan realmente (no ceros fabricados)
    state_tight = _healthy_world_state(
        used_volume_m3=190.0,
        available_volume_m3=200.0,
        unit_volume_m3=0.5,
        committed_outflow_e6=4_900_000_000,
        cash_cap_e6=5_000_000_000,
        moq=600.0,
        shelf_life_days=30.0,
    )
    d_pr1 = evaluate_intent(
        state_tight,
        PerturbationIntent(kind="replenishment", sku_ids=("SKU-1",), proposed_delta={"order_qty": 600}),
    )
    stagger_opts = [o for o in d_pr1.pr1_paths if o.action == "trunk:staggered_blanket_po"]
    assert stagger_opts
    # Aun con 8 olas de 75u (37.5 m3 > 10 m3 libres) sigue violando L3/L6: no puede reportar 0 violaciones!
    assert not stagger_opts[0].tradeoffs.startswith("0 ley(es) violada(s)")

    # Defecto 5: sin valores fabricados en list_price, unit_cost, demurrage, L7 std/LT, ventas sin fecha ni po_price
    state_no_price = _healthy_world_state(
        book_on_hand=50.0, physical_count_qty=50.0, on_order=0.0, daily_demand=10.0, lead_time_p90=30.0
    ).with_mask_disabled("skus", "has_list_price")
    d_np = evaluate_intent(
        state_no_price,
        PerturbationIntent(kind="replenishment", sku_ids=("SKU-1",), proposed_delta={"order_qty": 50}),
    )
    assert d_np.law_context["L2_TIEMPO_COBERTURA"]["margin_at_risk_e6"] is None
    assert d_np.guided_outcome.status == HANDOFF  # no auto-recomienda score=0.0

    state_no_std = state_ok.with_mask_disabled("skus", "has_demand_std_daily")
    d_nstd = evaluate_intent(
        state_no_std,
        PerturbationIntent(kind="replenishment", sku_ids=("SKU-1",), proposed_delta={"order_qty": 50}),
    )
    assert d_nstd.verdict_for("L7_INCENTIVOS_AUTORIDAD").status == "NOT_EVALUABLE"

    # Cola divergente B >= 1 -> demurrage_cost_e6 debe ser None (jamás 8h fabricadas)
    state_div = _healthy_world_state(arrival_rate_lambda=80.0, exception_prob_pe=0.20, service_rate_h=2.0, staff_n=3)
    d_div = evaluate_intent(
        state_div,
        PerturbationIntent(kind="freight_consolidation", sku_ids=("SKU-1",), proposed_delta={"order_qty": 10}),
    )
    assert d_div.law_context["L5_COLAS_BYPASS"]["demurrage_cost_e6"] is None

    # Ventas sin fecha no se convierten en demanda diaria; po_price no se convierte en agreed_price
    l0 = load_level0_from_rows(
        sales_rows=[{"product_id": "X", "quantity": 3000}],
        stock_rows=[{"product_id": "X", "on_hand": 100}],
        receipts_rows=[
            {"product_id": "X", "supplier": "S1", "order_date": "2024-01-01", "receipt_date": "2024-01-11", "po_price": "99.5"},
            {"product_id": "X", "supplier": "S1", "order_date": "2024-02-01", "receipt_date": "2024-02-13", "unit_price": "98.0"},
        ],
    )
    assert bool(l0.skus.has_daily_demand[0]) is False
    assert bool(l0.suppliers.has_agreed_price[0]) is False

    # Defecto 6: l1_reconciled no puede auto-certificar S4; PerturbationIntent no tiene approval_now;
    # arrival_rate_delta en rama B directo -> NOT_EVALUABLE
    assert not hasattr(PerturbationIntent(kind="replenishment", sku_ids=("SKU-1",), proposed_delta={}), "approval_now")
    state_phantom = _healthy_world_state(book_on_hand=400.0, physical_count_qty=100.0)
    d_self = evaluate_intent(
        state_phantom,
        PerturbationIntent(kind="replenishment", sku_ids=("SKU-1",), proposed_delta={"l1_reconciled": "yes"}),
    )
    assert d_self.verdict_for("L1_MASA_FISICA").status == "VIOLATIONS"

    state_direct_b = CanonicalWorldState.from_records(
        skus=[SkuRecord(sku_id="SKU-1", book_on_hand=100.0, daily_demand=5.0)],
        dock_flows=[DockFlowRecord(location_id="WH-1", bypass_pressure_b=0.5)],
    )
    d_db = evaluate_intent(
        state_direct_b,
        PerturbationIntent(kind="freight_consolidation", sku_ids=("SKU-1",), proposed_delta={"arrival_rate_delta": 10}),
    )
    assert d_db.verdict_for("L5_COLAS_BYPASS").status == "NOT_EVALUABLE"


# ── 4. Seis Propiedades Hypothesis Obligatorias (P-TRUNK-1..6, max_examples=200) ──


_INTENT_KIND_ST = st.sampled_from(
    ["negotiation", "replenishment", "promo_markdown", "lead_time_shock", "cash_cut", "freight_consolidation"]
)


@settings(max_examples=200)
@given(
    kind=_INTENT_KIND_ST,
    order_qty=st.integers(0, 800),
    book_on_hand=st.integers(20, 1000),
    phys_delta=st.integers(-50, 50),
    daily_demand=st.integers(1, 50),
    unit_cost_cents=st.integers(100, 50_000),
    lt_p90=st.integers(5, 60),
    avail_m3=st.integers(50, 500),
    cash_cap_usd=st.integers(500, 20_000),
)
def test_p_trunk_1_total_coverage(
    kind, order_qty, book_on_hand, phys_delta, daily_demand, unit_cost_cents, lt_p90, avail_m3, cash_cap_usd
):
    """P-TRUNK-1: todo CoupledDecisionDossier contiene exactamente las 7 LawId en orden canónico."""
    phys = max(0, book_on_hand + phys_delta)
    state = _healthy_world_state(
        book_on_hand=float(book_on_hand),
        physical_count_qty=float(phys),
        daily_demand=float(daily_demand),
        unit_cost_e6=unit_cost_cents * 10_000,
        list_price_e6=unit_cost_cents * 20_000,
        lead_time_mean=float(max(1, lt_p90 - 4)),
        lead_time_p90=float(lt_p90),
        available_volume_m3=float(avail_m3),
        used_volume_m3=float(avail_m3 // 2),
        cash_cap_e6=cash_cap_usd * 1_000_000,
        committed_outflow_e6=(cash_cap_usd // 4) * 1_000_000,
    )
    intent = PerturbationIntent(kind=kind, sku_ids=("SKU-1",), proposed_delta={"order_qty": order_qty})
    dossier = evaluate_intent(state, intent)

    assert len(dossier.verdicts) == 7
    assert tuple(v.law_id for v in dossier.verdicts) == ALL_LAWS
    assert len(set(dossier.evaluation_order)) == 7
    assert verify_guided(dossier.guided_outcome) == []


_MASK_TO_DEPENDENT_LAW = [
    ("skus", "has_cycle_count", "L1_MASA_FISICA"),
    ("skus", "has_on_order", "L2_TIEMPO_COBERTURA"),
    ("suppliers", "has_lead_time_measured", "L2_TIEMPO_COBERTURA"),
    ("suppliers", "has_lead_time_p90", "L2_TIEMPO_COBERTURA"),
    ("suppliers", "has_lead_time_std", "L2_TIEMPO_COBERTURA"),
    ("space", "has_unit_volume", "L3_ESPACIO_M3"),
    ("space", "has_used_volume", "L3_ESPACIO_M3"),
    ("space", "has_available_volume", "L3_ESPACIO_M3"),
    ("skus", "has_shelf_life", "L4_ABSORCION_ENTROPIA"),
    ("skus", "has_daily_demand", "L4_ABSORCION_ENTROPIA"),
    ("dock", "has_arrival_rate", "L5_COLAS_BYPASS"),
    ("dock", "has_exception_prob", "L5_COLAS_BYPASS"),
    ("dock", "has_service_rate", "L5_COLAS_BYPASS"),
    ("dock", "has_staff_n", "L5_COLAS_BYPASS"),
    ("cash", "has_cash_cap_week", "L6_CAJA_SEMANAL"),
    ("cash", "has_committed_outflow", "L6_CAJA_SEMANAL"),
    ("suppliers", "has_dpo", "L6_CAJA_SEMANAL"),
    ("governance", "has_hat_thresholds", "L7_INCENTIVOS_AUTORIDAD"),
    ("governance", "has_incentive_scheme", "L7_INCENTIVOS_AUTORIDAD"),
]


@settings(max_examples=200)
@given(
    mask_spec=st.sampled_from(_MASK_TO_DEPENDENT_LAW),
    order_qty=st.integers(10, 300),
    book_on_hand=st.integers(200, 800),
    daily_demand=st.integers(5, 25),
)
def test_p_trunk_2_no_collapse_absent_to_zero(mask_spec, order_qty, book_on_hand, daily_demand):
    """P-TRUNK-2: apagar cualquier máscara has_* jamás produce PASSED en la ley dependiente."""
    view_name, mask_name, dep_law = mask_spec
    base = _healthy_world_state(
        book_on_hand=float(book_on_hand),
        physical_count_qty=float(book_on_hand),
        daily_demand=float(daily_demand),
    )
    degraded = base.with_mask_disabled(view_name, mask_name)
    intent = PerturbationIntent(
        kind="replenishment",
        sku_ids=("SKU-1",),
        proposed_delta={"order_qty": order_qty},
    )
    dossier = evaluate_intent(degraded, intent)
    v = dossier.verdict_for(dep_law)
    assert v.status == "NOT_EVALUABLE"
    assert v.metric_value is None
    assert v.evidence_chip == "no_medido"
    assert len(v.missing_columns) > 0
    assert v.risk_if_skipped.strip() != ""


@settings(max_examples=200)
@given(
    qty_1=st.integers(1, 500),
    qty_2=st.integers(1, 500),
    price_1_cents=st.integers(100, 50_000),
    price_2_cents=st.integers(100, 50_000),
    splits=st.integers(1, 6),
    discount_bps=st.integers(0, 3000),
)
def test_p_trunk_3_exact_conservation(qty_1, qty_2, price_1_cents, price_2_cents, splits, discount_bps):
    """P-TRUNK-3: conservation_delta_e6 == 0 (|Δ| == $0.0000) en volumen, caja semanal y reparto."""
    p1_e6 = price_1_cents * 10_000
    p2_e6 = price_2_cents * 10_000
    discount = Decimal(discount_bps) / Decimal("10000")
    weeks = [
        CashWeekRecord(week_index=w, committed_outflow_week_e6=100_000_000, cash_cap_week_e6=50_000_000_000)
        for w in range(25)
    ]
    state = CanonicalWorldState.from_records(
        skus=[
            SkuRecord(
                sku_id="SKU-1", book_on_hand=300.0, physical_count_qty=300.0, on_order=50.0,
                daily_demand=10.0, demand_std_daily=2.0, reorder_point=100.0,
                unit_cost_e6=p1_e6, list_price_e6=p1_e6 * 2,
                shelf_life_days=180.0, is_perishable=True,
            ),
            SkuRecord(
                sku_id="SKU-2", book_on_hand=300.0, physical_count_qty=300.0, on_order=50.0,
                daily_demand=10.0, demand_std_daily=2.0, reorder_point=100.0,
                unit_cost_e6=p2_e6, list_price_e6=p2_e6 * 2,
                shelf_life_days=180.0, is_perishable=True,
            ),
        ],
        suppliers=[
            SupplierContractRecord(
                sku_id="SKU-1", supplier_id="SUP-1", agreed_price_e6=p1_e6, dpo_days=30,
                payment_terms_source=TERMS_STATED, lead_time_measured_mean=10.0,
                lead_time_std=2.0, lead_time_p90=14.0,
            ),
            SupplierContractRecord(
                sku_id="SKU-2", supplier_id="SUP-2", agreed_price_e6=p2_e6, dpo_days=30,
                payment_terms_source=TERMS_STATED, lead_time_measured_mean=10.0,
                lead_time_std=2.0, lead_time_p90=14.0,
            ),
        ],
        warehouse_spaces=[
            WarehouseSpaceRecord(location_id="WH-1", used_volume_m3=50.0, available_volume_m3=10_000.0)
        ],
        sku_volumes_m3={"SKU-1": 0.125, "SKU-2": 0.375},
        dock_flows=[
            DockFlowRecord(
                location_id="WH-1", arrival_rate_lambda=10.0, exception_prob_pe=0.10,
                service_rate_h=2.0, staff_n=3,
            )
        ],
        cash_weeks=weeks,
        governance=GovernanceRecord(
            hat_thresholds={"comprador": 1e9, "planner": 1e9, "cfo": 1e9, "comercial": 1.0, "transporte": 1e9, "merma": 1e9},
            incentive_scheme="tco_aligned",
        ),
    )
    intent = PerturbationIntent(
        kind="replenishment",
        sku_ids=("SKU-1", "SKU-2"),
        proposed_delta={
            "order_qty:SKU-1": qty_1,
            "order_qty:SKU-2": qty_2,
            "delivery_splits": splits,
            "unit_price_discount_pct": discount,
        },
    )
    dossier = evaluate_intent(state, intent)
    assert dossier.conservation_delta_e6 == 0
    l6 = dossier.law_context["L6_CAJA_SEMANAL"]
    assert l6["cash_conservation_delta_e6"] == 0
    l3 = dossier.law_context["L3_ESPACIO_M3"]
    assert l3["volume_conservation_delta_e6"] == 0


@settings(max_examples=200)
@given(
    order_qty=st.integers(50, 600),
    vol_a=st.integers(50, 400),
    vol_b=st.integers(50, 400),
    cap_a=st.integers(1_000, 15_000),
    cap_b=st.integers(1_000, 15_000),
    sl_a=st.integers(10, 120),
    sl_b=st.integers(10, 120),
)
def test_p_trunk_4_constraint_monotonicity(order_qty, vol_a, vol_b, cap_a, cap_b, sl_a, sl_b):
    """P-TRUNK-4: endurecer techos (m3 ↓, cash_cap ↓, shelf_life ↓) jamás vuelve factible una VIOLATIONS."""
    vol_tight, vol_loose = sorted((vol_a, vol_b))
    cap_tight, cap_loose = sorted((cap_a, cap_b))
    sl_tight, sl_loose = sorted((sl_a, sl_b))

    intent = PerturbationIntent(
        kind="replenishment",
        sku_ids=("SKU-1",),
        proposed_delta={"order_qty": order_qty},
    )
    s_loose = _healthy_world_state(
        available_volume_m3=float(vol_loose),
        used_volume_m3=80.0,
        unit_volume_m3=0.5,
        cash_cap_e6=cap_loose * 1_000_000,
        committed_outflow_e6=500_000_000,
        shelf_life_days=float(sl_loose),
    )
    s_tight = _healthy_world_state(
        available_volume_m3=float(vol_tight),
        used_volume_m3=80.0,
        unit_volume_m3=0.5,
        cash_cap_e6=cap_tight * 1_000_000,
        committed_outflow_e6=500_000_000,
        shelf_life_days=float(sl_tight),
    )
    d_loose = evaluate_intent(s_loose, intent)
    d_tight = evaluate_intent(s_tight, intent)

    for law_id in ("L3_ESPACIO_M3", "L4_ABSORCION_ENTROPIA", "L6_CAJA_SEMANAL"):
        if d_loose.verdict_for(law_id).status == "VIOLATIONS":
            assert d_tight.verdict_for(law_id).status == "VIOLATIONS"


@settings(max_examples=200)
@given(
    kind=_INTENT_KIND_ST,
    order_qty=st.integers(0, 500),
    book_on_hand=st.integers(50, 900),
    cash_cap_usd=st.integers(1000, 10_000),
)
def test_p_trunk_5_reproducible_determinism(kind, order_qty, book_on_hand, cash_cap_usd):
    """P-TRUNK-5: dos corridas sobre el mismo estado + intent producen sha256 y verdicts idénticos."""
    state = _healthy_world_state(
        book_on_hand=float(book_on_hand),
        physical_count_qty=float(book_on_hand),
        cash_cap_e6=cash_cap_usd * 1_000_000,
    )
    intent = PerturbationIntent(
        kind=kind,
        sku_ids=("SKU-1",),
        proposed_delta={"order_qty": order_qty},
        operator_proposal_id="op-det",
    )
    d1 = evaluate_intent(state, intent)
    d2 = evaluate_intent(state, intent)

    assert d1.sha256_inputs == d2.sha256_inputs
    assert d1.verdicts == d2.verdicts
    assert d1.pr1_paths == d2.pr1_paths
    assert d1.guided_outcome == d2.guided_outcome
    assert d1.evaluation_order == d2.evaluation_order


@settings(max_examples=200)
@given(
    kind=st.sampled_from(["negotiation", "replenishment", "cash_cut", "promo_markdown"]),
    order_qty=st.integers(1, 300),
    ttl_delta=st.integers(-500, 1500),
    forged_sig=st.booleans(),
    missing_approval=st.booleans(),
)
def test_p_trunk_6_authority_closure_t15_t19(kind, order_qty, ttl_delta, forged_sig, missing_approval):
    """P-TRUNK-6: ningún compromiso TIER_IRREVERSIBLE puede emitir status=='executed' sin HMAC vigente <= 120s."""
    state = _healthy_world_state()
    store = InMemoryStore({"SKU-1": {"order_qty": 0}})
    cs = stage(
        store,
        "erp_po",
        {"SKU-1": {"order_qty": order_qty}},
        risk_tier=TIER_IRREVERSIBLE,
        idempotency_key=f"po-{order_qty}",
    )
    now = 10_000.0
    if missing_approval:
        approval = None
        is_legit = False
    else:
        ttl = float(ttl_delta)
        raw_app = approve(cs, approved_by="buyer_sr", now=now, ttl_seconds=ttl)
        if forged_sig:
            approval = Approval(
                raw_app.changeset_key,
                raw_app.content_hash,
                raw_app.approved_by,
                raw_app.expires_at,
                "f" * 64,
            )
            is_legit = False
        else:
            approval = raw_app
            # Legitimo solo si no expirado y TTL <= 120s
            is_legit = 0.0 < ttl <= 120.0

    intent = PerturbationIntent(
        kind=kind,
        sku_ids=("SKU-1",),
        proposed_delta={"order_qty": order_qty, "risk_tier": TIER_IRREVERSIBLE},
        requires_irreversible_commit=True,
        approval=approval,
        changeset=cs,
    )
    dossier = evaluate_intent(state, intent, now=now)
    assert verify_guided(dossier.guided_outcome) == []
    if not is_legit:
        assert dossier.guided_outcome.status != EXECUTED
        assert dossier.verdict_for("L7_INCENTIVOS_AUTORIDAD").status == "VIOLATIONS"
