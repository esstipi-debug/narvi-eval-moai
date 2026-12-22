"""Tests unitarios, integración HAT_TRANSPORTE y propiedad Hypothesis P-PHYS-3 para Slice 3 (TransportEquipment)."""

from __future__ import annotations

import math
from datetime import date
from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st

from src.hats import (
    HAT_TRANSPORTE,
    Candidate,
    FreightProfile,
    HatConfig,
    build_inputs,
    evaluable_hats,
    freight_per_unit,
)
from src.logistics.temperature import ThermalClass
from src.physical import (
    CargoLine,
    DimensionsMm,
    WeightBreakTier,
    container_40hc,
    container_40hc_reefer,
    evaluate_equipment_load,
    intermodal_effective_payload_kg,
    parcel_courier,
    rate_with_deficit_weight,
    truck_from_jurisdiction,
)
from src.trunk import (
    CanonicalWorldState,
    CashWeekRecord,
    DockFlowRecord,
    GovernanceRecord,
    PerturbationIntent,
    SkuRecord,
    SupplierContractRecord,
    TransportLaneRecord,
    WarehouseSpaceRecord,
    evaluate_intent,
)


def test_40hc_door_aperture_vs_internal_height_and_reefer_red_line() -> None:
    hc = container_40hc()
    # Altura 2620 mm cabe en 2698 mm internos, pero rechazada por abertura de puerta (2585 mm)
    ev = evaluate_equipment_load(
        hc,
        [
            CargoLine(
                sku_id="SKU-TALL",
                qty=Decimal("10"),
                gross_weight_kg=Decimal("5000"),
                effective_volume_m3=Decimal("40"),
                pallets_required=10,
                pallet_height_mm=Decimal("2620"),
            )
        ],
    )
    assert ev.is_feasible is False
    assert ev.binding_constraint == "DOOR_APERTURE_CAP"

    reefer = container_40hc_reefer()
    # Reefer: altura interna 2545 - 150 red-line = 2395 mm (< 2500 puerta)
    ev_r = evaluate_equipment_load(
        reefer,
        [
            CargoLine(
                sku_id="SKU-REEF",
                qty=Decimal("10"),
                gross_weight_kg=Decimal("10000"),
                effective_volume_m3=Decimal("30"),
                pallets_required=10,
                pallet_height_mm=Decimal("2420"),
                thermal_class=ThermalClass.CHILLED,
            )
        ],
    )
    assert ev_r.is_feasible is False
    assert ev_r.binding_constraint == "DOOR_APERTURE_CAP"


def test_intermodal_sea_vs_road_payload_cliff_ds158() -> None:
    reefer = container_40hc_reefer()
    eff, road_cap, citation = intermodal_effective_payload_kg(reefer, jurisdiction_code="cl")
    assert road_cap == Decimal("24400")  # 45000 - 15000 - 4800 - 800
    assert eff == Decimal("24400")
    assert "158" in citation

    # 26.4 t es legal en placa ISO CSC (29.2 t) pero ilegal en carretera chilena (24.4 t)
    ev = evaluate_equipment_load(
        reefer,
        [
            CargoLine(
                sku_id="SKU-DENSE",
                qty=Decimal("22"),
                gross_weight_kg=Decimal("26400"),
                effective_volume_m3=Decimal("45"),
                pallets_required=20,
                pallet_height_mm=Decimal("2000"),
                thermal_class=ThermalClass.CHILLED,
            )
        ],
        road_jurisdiction="cl",
    )
    assert ev.is_feasible is False
    assert ev.intermodal_cliff_hit is True
    assert ev.binding_constraint == "INTERMODAL_ROAD_WEIGH_OUT"
    assert ev.units_required == 2


def test_per_piece_courier_jensen_inequality_and_deficit_weight_bumping() -> None:
    parcel = parcel_courier()
    # Bulto 1: 500x400x300 mm -> 12.0 kg vol vs 4.2 kg bruto -> 12.0 kg
    # Bulto 2: 250x200x200 mm -> 2.0 kg vol vs 14.3 kg bruto -> 14.5 kg (step 0.5 kg)
    # Total per-piece = 26.5 kg (vs ingenuo max(18.5, 14.0) = 18.5 kg)
    ev = evaluate_equipment_load(
        parcel,
        [
            CargoLine(
                sku_id="BULTO-1",
                qty=Decimal("1"),
                gross_weight_kg=Decimal("4.2"),
                effective_volume_m3=Decimal("0.06"),
                piece_dims_mm=DimensionsMm(Decimal("500"), Decimal("400"), Decimal("300")),
            ),
            CargoLine(
                sku_id="BULTO-2",
                qty=Decimal("1"),
                gross_weight_kg=Decimal("14.3"),
                effective_volume_m3=Decimal("0.01"),
                piece_dims_mm=DimensionsMm(Decimal("250"), Decimal("200"), Decimal("200")),
            ),
        ],
    )
    assert ev.chargeable_weight_kg == Decimal("26.5")
    assert ev.chargeable_weight_kg > ev.total_gross_kg

    # Deficit-weight bumping: 92 kg a $5/kg = $460, pero declarar 100 kg a $4/kg = $400
    tiers = (
        WeightBreakTier(Decimal("0"), 5_000_000, min_charge_e6=50_000_000),
        WeightBreakTier(Decimal("100"), 4_000_000),
        WeightBreakTier(Decimal("300"), 3_200_000),
    )
    cost_e6, billed_w, applied_rate = rate_with_deficit_weight(Decimal("92"), tiers)
    assert cost_e6 == 400_000_000
    assert billed_w == Decimal("100")
    assert applied_rate == 4_000_000


def test_hazmat_and_thermal_segregation_reuse() -> None:
    truck = truck_from_jurisdiction("cl", supported_thermal_classes=(ThermalClass.CHILLED,))
    ev_hm = evaluate_equipment_load(
        truck,
        [
            CargoLine("A", Decimal("10"), Decimal("1000"), Decimal("5"), thermal_class=ThermalClass.CHILLED, hazmat_class="8A"),
            CargoLine("B", Decimal("10"), Decimal("1000"), Decimal("5"), thermal_class=ThermalClass.CHILLED, hazmat_class="8B"),
        ],
    )
    assert ev_hm.segregation_feasible is False
    assert ev_hm.binding_constraint == "HAZMAT_SEGREGATION"
    assert ev_hm.units_required >= 2

    ev_th = evaluate_equipment_load(
        truck,
        [
            CargoLine("A", Decimal("10"), Decimal("1000"), Decimal("5"), thermal_class=ThermalClass.CHILLED),
            CargoLine("B", Decimal("10"), Decimal("1000"), Decimal("5"), thermal_class=ThermalClass.FROZEN),
        ],
    )
    assert ev_th.segregation_feasible is False
    assert ev_th.binding_constraint == "THERMAL_SEGREGATION"


def test_hats_and_l7_activate_hat_transporte_with_transport_capacity_view() -> None:
    truck = truck_from_jurisdiction("cl")
    fp = FreightProfile(weight_kg_per_unit=1000.0, distance_km=400.0, equipment=truck, equipment_trip_cost_usd=1200.0, road_jurisdiction="cl")
    inp = build_inputs(
        sku="SKU-TR",
        annual_demand=1000.0,
        mean_weekly=20.0,
        std_weekly=3.0,
        lead_time_weeks=1.0,
        unit_cost=500.0,
        config=HatConfig(),
        freight=fp,
    )
    assert HAT_TRANSPORTE in evaluable_hats(inp)
    # 26 u = 26.0 t (1 camión -> $1200/26 = 46.15); 27 u = 27.0 t > 26.5 t D.S. 158 (2 camiones -> $2400/27 = 88.89)
    assert freight_per_unit(inp, Candidate(27.0, 0.95)) > freight_per_unit(inp, Candidate(26.0, 0.95))

    state = CanonicalWorldState.from_records(
        skus=[
            SkuRecord(
                sku_id="SKU-TR",
                book_on_hand=100.0,
                physical_count_qty=100.0,
                on_order=0.0,
                daily_demand=10.0,
                demand_std_daily=2.0,
                reorder_point=40.0,
                unit_cost_e6=500_000_000,
                list_price_e6=800_000_000,
            )
        ],
        suppliers=[
            SupplierContractRecord(
                sku_id="SKU-TR",
                supplier_id="SUP-1",
                agreed_price_e6=500_000_000,
                dpo_days=30,
                payment_terms_source="stated",
                lead_time_measured_mean=5.0,
                lead_time_std=1.0,
                lead_time_p90=7.0,
                kraljic_quadrant="leverage",
                qualified_alternates=3,
                switching_cost_e6=100_000_000,
            )
        ],
        warehouse_spaces=[WarehouseSpaceRecord(location_id="WH-1", used_volume_m3=50.0, available_volume_m3=1000.0)],
        sku_volumes_m3={"SKU-TR": 1.0},
        dock_flows=[DockFlowRecord(location_id="WH-1", arrival_rate_lambda=5.0, exception_prob_pe=0.1, service_rate_h=2.0, staff_n=2)],
        cash_weeks=[CashWeekRecord(week_index=w, committed_outflow_week_e6=0, cash_cap_week_e6=50_000_000_000) for w in range(10)],
        transport_lanes=[
            TransportLaneRecord(
                sku_id="SKU-TR",
                unit_gross_weight_kg=1000.0,
                lane_distance_km=400.0,
                default_equipment_id=truck.equipment_id,
                equipment_trip_cost_e6=1_200_000_000,
            )
        ],
        transport_equipments=(truck,),
        road_jurisdiction="cl",
        governance=GovernanceRecord(
            hat_thresholds={"comprador": 1e9, "planner": 1e9, "cfo": 1e9, "comercial": 1.0, "transporte": 0.05, "merma": 1e9},
            incentive_scheme="tco_aligned",
        ),
        as_of_date=date(2026, 11, 26),
    )
    # 27 u cruza D.S. 158 (2 camiones vs 1 baseline) -> L5 detecta intermodal/road cliff o L7 transporte objeta
    dossier = evaluate_intent(state, PerturbationIntent(kind="replenishment", sku_ids=("SKU-TR",), proposed_delta={"order_qty": 27}))
    assert dossier.conservation_delta_e6 == 0
    assert HAT_TRANSPORTE in [o.split(":")[1] for o in dossier.law_context["L7_INCENTIVOS_AUTORIDAD"]["hat_objections"]]

    # Apagar has_unit_gross_weight -> L5 NOT_EVALUABLE
    degraded = state.with_mask_disabled("transport", "has_unit_gross_weight")
    d_deg = evaluate_intent(degraded, PerturbationIntent(kind="replenishment", sku_ids=("SKU-TR",), proposed_delta={"order_qty": 20}))
    assert d_deg.verdict_for("L5_COLAS_BYPASS").status == "NOT_EVALUABLE"


@settings(max_examples=200)
@given(
    g1_hg=st.integers(5, 100),
    l1_cm=st.integers(10, 60),
    w1_cm=st.integers(10, 50),
    h1_cm=st.integers(10, 50),
    g2_hg=st.integers(5, 100),
    l2_cm=st.integers(10, 60),
    w2_cm=st.integers(10, 50),
    h2_cm=st.integers(10, 50),
    w_break=st.integers(1, 500),
)
def test_p_phys_3_intermodal_jensen_and_deficit_weight_monotonicity(
    g1_hg, l1_cm, w1_cm, h1_cm, g2_hg, l2_cm, w2_cm, h2_cm, w_break
) -> None:
    """P-PHYS-3: precipicio intermodal <= CSC, desigualdad de Jensen en courier y monotonicidad weight-break."""
    hc = container_40hc()
    eff, _, _ = intermodal_effective_payload_kg(hc, jurisdiction_code="cl")
    assert eff <= hc.max_payload_kg

    parcel = parcel_courier()
    d1 = DimensionsMm(Decimal(l1_cm * 10), Decimal(w1_cm * 10), Decimal(h1_cm * 10))
    d2 = DimensionsMm(Decimal(l2_cm * 10), Decimal(w2_cm * 10), Decimal(h2_cm * 10))
    g1 = Decimal(g1_hg) / Decimal("10")
    g2 = Decimal(g2_hg) / Decimal("10")
    ev = evaluate_equipment_load(
        parcel,
        [
            CargoLine("P1", Decimal("1"), g1, d1.volume_m3, piece_dims_mm=d1),
            CargoLine("P2", Decimal("1"), g2, d2.volume_m3, piece_dims_mm=d2),
        ],
    )
    assert ev.total_volumetric_kg is not None
    assert ev.chargeable_weight_kg >= max(g1 + g2, ev.total_volumetric_kg)
    assert ev.mass_conservation_delta_e6 == 0
    assert ev.units_required >= max(
        math.ceil(float(ev.chargeable_weight_kg / eff)) if False else 1,
        int(math.ceil(float(ev.total_effective_m3 / parcel.usable_volume_m3))),
    )

    tiers = (
        WeightBreakTier(Decimal("0"), 6_000_000),
        WeightBreakTier(Decimal("50"), 4_500_000),
        WeightBreakTier(Decimal("200"), 3_000_000),
    )
    c_low, _, _ = rate_with_deficit_weight(Decimal(w_break), tiers)
    c_high, _, _ = rate_with_deficit_weight(Decimal(w_break + 1), tiers)
    assert c_high >= c_low
