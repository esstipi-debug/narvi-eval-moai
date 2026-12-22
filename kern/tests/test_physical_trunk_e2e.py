"""Golden Fixtures A, B, C end-to-end sobre OperationalConstraintDAG y propiedad Hypothesis P-PHYS-6."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st

from nosilo_core.guided import HANDOFF, verify_guided
from src.hats import HAT_TRANSPORTE
from src.import_case import DocumentSlice, merge_case
from src.logistics.temperature import ThermalClass
from src.physical import (
    PALLET_GMA_MM,
    CargoLine,
    CustomsClock,
    DimensionsMm,
    FxSnapshot,
    ImportShipment,
    MasterCaseSpec,
    MoneyE6,
    PackagingSpec,
    PalletPattern,
    PortFeeBracket,
    ShipmentLine,
    SlotPool,
    StorageZone,
    UnitSpec,
    ZoneCompatibilityKey,
    container_40hc,
    container_40hc_reefer,
    evaluate_equipment_load,
    parcel_courier,
    valuate_shipment,
)
from src.trunk import (
    ALL_LAWS,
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


def _gov() -> GovernanceRecord:
    return GovernanceRecord(
        hat_thresholds={h: 1e9 for h in ("comprador", "planner", "cfo", "comercial", "transporte", "merma")},
        incentive_scheme="tco_aligned",
    )


def test_golden_fixture_a_40hc_cube_out_incoterm_invariance_and_vat_cash_shock() -> None:
    """Fixture A: FCL 40'HC cube-out + puerta 2585 mm + doble FX + IVA aduanero L6 + BrokerHandoff."""
    hc = container_40hc()
    # Sub-chequeo puerta 2585 mm vs interno 2698 mm
    door_fail = evaluate_equipment_load(
        hc, [CargoLine("TALL", Decimal("1"), Decimal("1000"), Decimal("3"), pallets_required=1, pallet_height_mm=Decimal("2620"))]
    )
    assert door_fail.binding_constraint == "DOOR_APERTURE_CAP"

    # 3 SKUs livianos/voluminosos: 9,780 kg (37% payload) pero 26 pallets GMA / 73.13 m3 > 68.0 m3 -> 2 contenedores
    ev_load = evaluate_equipment_load(
        hc,
        [
            CargoLine("SKU-A1", Decimal("120"), Decimal("4500"), Decimal("33.75"), pallets_required=12, pallet_height_mm=Decimal("2344")),
            CargoLine("SKU-A2", Decimal("80"), Decimal("3000"), Decimal("22.50"), pallets_required=8, pallet_height_mm=Decimal("2344")),
            CargoLine("SKU-A3", Decimal("60"), Decimal("2280"), Decimal("16.88"), pallets_required=6, pallet_height_mm=Decimal("2344")),
        ],
    )
    assert ev_load.units_required == 2
    assert ev_load.binding_constraint in ("CUBE_OUT", "PALLET_OUT")

    fx = FxSnapshot("USD", "CLP", customs_rate=Decimal("950"), spot_rate=Decimal("965"), customs_rate_date=date(2026, 11, 1))
    lines = (
        ShipmentLine("SKU-A1", Decimal("100"), 200_000_000, Decimal("4500"), Decimal("12"), hs_code="3923.10"),
        ShipmentLine("SKU-A2", Decimal("100"), 120_000_000, Decimal("3000"), Decimal("8"), hs_code="8517.62"),
        ShipmentLine("SKU-A3", Decimal("100"), 80_000_000, Decimal("2280"), Decimal("6"), hs_code="9403.60", tlc_origin_certified=True),
    )
    sh_fob = ImportShipment(
        shipment_id="FCL-A",
        mode="FCL",
        incoterm="FOB",
        currency="USD",
        lines=lines,
        international_freight_e6=4_800_000_000,
        international_insurance_e6=320_000_000,
        destination_local_charges=MoneyE6(1_140_000_000_000, "CLP"),
        fx=fx,
        clearance_week=1,
    )
    val_fob = valuate_shipment(sh_fob)
    assert val_fob.cif_total_e6 == 45_120_000_000  # 40000 + 4800 + 320
    # Prorrateo CBM Hamilton exacto sobre flete 4800 USD (pesos 12:8:6)
    assert [lv.freight_e6 for lv in val_fob.lines] == [2_215_384_615, 1_476_923_077, 1_107_692_308]
    assert val_fob.proration_conservation_delta_e6 == 0

    # Estado donde el techo de caja semanal absorbe compras FOB pero rompe L6 al entrar TGR + IVA aduanero
    state = CanonicalWorldState.from_records(
        skus=[
            SkuRecord(s.sku_id, book_on_hand=200.0, physical_count_qty=200.0, on_order=0.0, daily_demand=2.0, demand_std_daily=0.3,
                      reorder_point=20.0, unit_cost_e6=s.invoice_unit_price_e6, list_price_e6=s.invoice_unit_price_e6 * 2, shelf_life_days=365.0)
            for s in lines
        ],
        suppliers=[
            SupplierContractRecord(s.sku_id, "SUP-CN", agreed_price_e6=s.invoice_unit_price_e6, dpo_days=30,
                                   payment_terms_source="stated", lead_time_measured_mean=15.0, lead_time_std=2.0, lead_time_p90=20.0,
                                   kraljic_quadrant="leverage", qualified_alternates=2, switching_cost_e6=100_000_000)
            for s in lines
        ],
        warehouse_spaces=[WarehouseSpaceRecord("WH-1", used_volume_m3=100.0, available_volume_m3=1000.0)],
        sku_volumes_m3={"SKU-A1": 0.12, "SKU-A2": 0.08, "SKU-A3": 0.06},
        dock_flows=[DockFlowRecord("WH-1", arrival_rate_lambda=5.0, exception_prob_pe=0.1, service_rate_h=2.0, staff_n=2)],
        cash_weeks=[
            CashWeekRecord(w, committed_outflow_week_e6=0, cash_cap_week_e6=(10_000_000_000 if w == 1 else 60_000_000_000))
            for w in range(10)
        ],
        comex_shipments=(sh_fob,),
        governance=_gov(),
        as_of_date=date(2026, 11, 26),
    )
    dossier = evaluate_intent(
        state,
        PerturbationIntent(kind="replenishment", sku_ids=("SKU-A1", "SKU-A2", "SKU-A3"), proposed_delta={"shipment_id": "FCL-A"}),
    )
    assert dossier.conservation_delta_e6 == 0
    assert dossier.verdict_for("L6_CAJA_SEMANAL").status == "VIOLATIONS"
    assert dossier.guided_outcome.status == HANDOFF
    assert verify_guided(dossier.guided_outcome) == []


def test_golden_fixture_b_intermodal_cliff_orthogonal_fefo_rack_and_reefer_clock() -> None:
    """Fixture B: Reefer 26.4 t cliff D.S.158 + CHILLED vs DRY/QUARANTINE + FEFO + CustomsClock + HAT_TRANSPORTE."""
    reefer = container_40hc_reefer()
    pkg = PackagingSpec(
        sku_id="SKU-B1",
        unit=UnitSpec(Decimal("11.0"), Decimal("11.5"), thermal_class="CHILLED"),
        master_case=MasterCaseSpec(5, DimensionsMm(Decimal("400"), Decimal("300"), Decimal("250")), Decimal("0.5")),
        pallet=PalletPattern(10, 2, PALLET_GMA_MM, Decimal("22"), Decimal("1800"), deck_max_dynamic_kg=Decimal("1500")),
    )
    # 450 cajas (2250 u) en 3 lotes de 750 u -> 24 pallets FEFO vs 23 sin split; peso pallet lleno = 1,182 kg
    z_dry = StorageZone("WH-1", "DRY_REL", ZoneCompatibilityKey(ThermalClass.DRY, "RELEASED"),
                        (SlotPool("P-D", ZoneCompatibilityKey(ThermalClass.DRY, "RELEASED"), 150, 0, Decimal("2.0"), Decimal("1200")),))
    z_quar = StorageZone("WH-1", "CHILLED_QUAR", ZoneCompatibilityKey(ThermalClass.CHILLED, "QUARANTINE"),
                         (SlotPool("P-Q", ZoneCompatibilityKey(ThermalClass.CHILLED, "QUARANTINE"), 15, 0, Decimal("2.0"), Decimal("1200")),))
    z_chilled = StorageZone(
        "WH-1",
        "CHILLED_REL",
        ZoneCompatibilityKey(ThermalClass.CHILLED, "RELEASED"),
        (
            SlotPool("P-CH", ZoneCompatibilityKey(ThermalClass.CHILLED, "RELEASED"), 20, 0, Decimal("2.0"),
                     slot_max_weight_kg=Decimal("1100"), bay_max_weight_kg=Decimal("4000"), levels=4, clear_slot_height_mm=Decimal("1900")),
        ),
        overflow_3pl_cost_pallet_day_e6=3_000_000,
    )
    clk = CustomsClock(
        clock_id="CLK-B",
        eta_date=date(2026, 11, 1),
        discharge_date=date(2026, 11, 4),
        free_days_demurrage=3,
        demurrage_brackets=(PortFeeBracket(1, 3, 200_000_000), PortFeeBracket(4, None, 350_000_000)),
        is_reefer=True,
        reefer_plugin_free_days=1,
        reefer_plugin_daily_rate_e6=95_000_000,
    )
    case = merge_case([
        DocumentSlice("commercial_invoice", {"total_qty": "2250", "total_value": "45000", "incoterm": "FOB", "currency": "USD"}),
        DocumentSlice("packing_list", {"total_qty": "2250", "gross_weight": "26400"}),
        DocumentSlice("bill_of_lading", {"bl_no": "BL-B", "gross_weight": "26000"}),  # conflicto peso!
    ])
    sh = ImportShipment(
        "SH-B", "FCL", "FOB", "USD",
        (ShipmentLine("SKU-B1", Decimal("2250"), 5_000_000, Decimal("26400"), Decimal("45"), hs_code="0304.81"),),
        international_freight_e6=5_500_000_000, international_insurance_e6=450_000_000,
        clearance_week=1, customs_clock=clk, import_case=case, aforo_delay_days_on_conflict=3,
    )
    gov = GovernanceRecord(
        hat_thresholds={"comprador": 1e9, "planner": 1e9, "cfo": 1e9, "comercial": 1.0, "transporte": 0.01, "merma": 1e9},
        incentive_scheme="tco_aligned",
    )
    state = CanonicalWorldState.from_records(
        skus=[
            SkuRecord("SKU-B1", book_on_hand=900.0, physical_count_qty=900.0, on_order=0.0, daily_demand=90.0, demand_std_daily=5.0,
                      reorder_point=200.0, unit_cost_e6=5_000_000, list_price_e6=12_000_000, shelf_life_days=120.0),
        ],
        suppliers=[
            SupplierContractRecord("SKU-B1", "SUP-RF", agreed_price_e6=5_000_000, dpo_days=30,
                                   payment_terms_source="stated", lead_time_measured_mean=5.0, lead_time_std=1.0, lead_time_p90=8.0,
                                   kraljic_quadrant="leverage", qualified_alternates=2, switching_cost_e6=100_000_000),
        ],
        packaging_specs={"SKU-B1": pkg},
        sku_zone_profiles={"SKU-B1": ("CHILLED", "RELEASED", None)},
        storage_zones=(z_dry, z_quar, z_chilled),
        dock_flows=[DockFlowRecord("WH-1", arrival_rate_lambda=8.0, exception_prob_pe=0.1, service_rate_h=2.0, staff_n=2)],
        cash_weeks=[CashWeekRecord(w, committed_outflow_week_e6=0, cash_cap_week_e6=200_000_000_000) for w in range(10)],
        transport_lanes=[
            TransportLaneRecord("SKU-B1", unit_gross_weight_kg=11.8, lane_distance_km=120.0,
                                default_equipment_id=reefer.equipment_id, packaging=pkg, thermal_class="CHILLED",
                                equipment_trip_cost_e6=2_500_000_000),
        ],
        transport_equipments=(reefer,),
        road_jurisdiction="cl",
        comex_shipments=(sh,),
        governance=gov,
        as_of_date=date(2026, 11, 26),
    )

    dossier = evaluate_intent(
        state,
        PerturbationIntent(
            kind="replenishment",
            sku_ids=("SKU-B1",),
            proposed_delta={"order_qty": 2250, "lot_qtys:SKU-B1": "750,750,750", "gate_out_date": "2026-11-09", "shipment_id": "SH-B"},
        ),
    )
    assert dossier.conservation_delta_e6 == 0
    assert dossier.verdict_for("L3_ESPACIO_M3").status == "VIOLATIONS"
    assert dossier.law_context["L3_ESPACIO_M3"]["added_pallets"] == 24
    assert dossier.verdict_for("L5_COLAS_BYPASS").status == "VIOLATIONS"
    assert dossier.law_context["L5_COLAS_BYPASS"]["transport_evaluation"].binding_constraint == "INTERMODAL_ROAD_WEIGH_OUT"
    assert dossier.law_context["L5_COLAS_BYPASS"]["port_demurrage_e6"] == 1_965_000_000
    assert HAT_TRANSPORTE in [o.split(":")[1] for o in dossier.law_context["L7_INCENTIVOS_AUTORIDAD"]["hat_objections"]]


def test_golden_fixture_c_ecomex_courier_ley_21713_and_dimensional_cap() -> None:
    """Fixture C: e-Comex courier multi-bulto Jensen + cruces $500 / SAG / $3,000 + dimensional cap."""
    parcel = parcel_courier()
    # C1: $420 FOB, uninsured=True -> 2% teórico ($8.40), 0% AV + 19% IVA
    sh_c1 = ImportShipment(
        "COU-1", "COURIER", "FOB", "USD",
        (ShipmentLine("SKU-C1", Decimal("10"), 42_000_000, chargeable_weight_kg=Decimal("26.5"), hs_code="6109.10"),),
        international_freight_e6=120_000_000, uninsured=True, clearance_week=1,
    )
    v_c1 = valuate_shipment(sh_c1)
    assert v_c1.regime == "SIMPLIFIED_LOW_VALUE_LE_500"
    assert v_c1.ad_valorem_total_e6 == 0
    assert v_c1.customs_vat_cash_outflow_e6 > 0

    # C3: $3,450 FOB > $3,000 + bulto 1350 mm > 1200 mm -> DIMENSIONAL_CAP + FORMAL_DIN HANDOFF
    ev_c3 = evaluate_equipment_load(
        parcel,
        [CargoLine("SKU-C3", Decimal("1"), Decimal("10"), Decimal("0.2"), piece_dims_mm=DimensionsMm(Decimal("1350"), Decimal("400"), Decimal("400")))],
    )
    assert ev_c3.is_feasible is False
    assert ev_c3.binding_constraint == "DIMENSIONAL_CAP"

    sh_c3 = ImportShipment(
        "COU-3", "COURIER", "FOB", "USD",
        (ShipmentLine("SKU-C3", Decimal("10"), 345_000_000, chargeable_weight_kg=Decimal("26.5"), hs_code="8471.30"),),
        international_freight_e6=250_000_000, international_insurance_e6=30_000_000, clearance_week=1,
    )
    state = CanonicalWorldState.from_records(
        skus=[SkuRecord("SKU-C3", book_on_hand=50.0, physical_count_qty=50.0, on_order=0.0, daily_demand=2.0, demand_std_daily=0.5,
                        reorder_point=10.0, unit_cost_e6=345_000_000, list_price_e6=500_000_000, shelf_life_days=365.0)],
        suppliers=[SupplierContractRecord("SKU-C3", "SUP-US", agreed_price_e6=345_000_000, dpo_days=30,
                                          payment_terms_source="stated", lead_time_measured_mean=4.0, lead_time_std=0.5, lead_time_p90=6.0,
                                          kraljic_quadrant="leverage", qualified_alternates=2, switching_cost_e6=50_000_000)],
        warehouse_spaces=[WarehouseSpaceRecord("WH-1", used_volume_m3=10.0, available_volume_m3=200.0)],
        sku_volumes_m3={"SKU-C3": 0.05},
        dock_flows=[DockFlowRecord("WH-1", arrival_rate_lambda=4.0, exception_prob_pe=0.1, service_rate_h=2.0, staff_n=2)],
        cash_weeks=[CashWeekRecord(w, committed_outflow_week_e6=0, cash_cap_week_e6=20_000_000_000) for w in range(10)],
        comex_shipments=(sh_c3,),
        governance=_gov(),
        as_of_date=date(2026, 11, 26),
    )
    dossier = evaluate_intent(state, PerturbationIntent(kind="replenishment", sku_ids=("SKU-C3",), proposed_delta={"shipment_id": "COU-3"}))
    assert dossier.guided_outcome.status == HANDOFF
    assert "Agente de Aduanas" in dossier.guided_outcome.handoffs[0].title


_NEW_MASKS = (
    ("space", "has_sku_zone_profile", "L3_ESPACIO_M3"),
    ("space", "has_packaging", "L3_ESPACIO_M3"),
    ("transport", "has_unit_gross_weight", "L5_COLAS_BYPASS"),
    ("transport", "has_equipment", "L5_COLAS_BYPASS"),
    ("comex", "has_customs_clock", "L5_COLAS_BYPASS"),
    ("comex", "has_shipments", "L6_CAJA_SEMANAL"),
)


@settings(max_examples=200)
@given(
    mask_spec=st.sampled_from(_NEW_MASKS),
    order_qty=st.integers(20, 200),
)
def test_p_phys_6_no_collapse_and_determinism_on_new_masks(mask_spec, order_qty) -> None:
    """P-PHYS-6: apagar cualquier nueva máscara has_* nunca da PASSED silencioso y mantiene contrato."""
    view_name, mask_name, dep_law = mask_spec
    pkg = PackagingSpec(
        "SKU-1",
        UnitSpec(Decimal("10"), Decimal("10.5")),
        MasterCaseSpec(2, DimensionsMm(Decimal("400"), Decimal("300"), Decimal("200")), Decimal("0.3")),
        pallet=PalletPattern(5, 2, PALLET_GMA_MM, Decimal("22"), Decimal("1500")),
    )
    zone = StorageZone("WH-1", "DRY_REL", ZoneCompatibilityKey(ThermalClass.DRY, "RELEASED"),
                       (SlotPool("P-1", ZoneCompatibilityKey(ThermalClass.DRY, "RELEASED"), 100, 0, Decimal("2.0"), Decimal("1000")),))
    hc = container_40hc()
    clk = CustomsClock("CLK-1", date(2026, 11, 1), date(2026, 11, 2), free_days_demurrage=3,
                       demurrage_brackets=(PortFeeBracket(1, None, 100_000_000),))
    sh = ImportShipment(
        "SH-1", "FCL", "FOB", "USD",
        (ShipmentLine("SKU-1", Decimal(order_qty), 10_000_000, Decimal(order_qty * 10), Decimal("2"), hs_code="8471.30"),),
        international_freight_e6=500_000_000, international_insurance_e6=50_000_000, clearance_week=1, customs_clock=clk,
    )
    state = CanonicalWorldState.from_records(
        skus=[SkuRecord("SKU-1", 200.0, 0.0, 5.0, 1.0, 30.0, 1.0, 10_000_000, 20_000_000, 120.0, physical_count_qty=200.0)],
        suppliers=[SupplierContractRecord("SKU-1", "SUP-1", 10_000_000, dpo_days=30, payment_terms_source="stated",
                                          lead_time_measured_mean=5.0, lead_time_std=1.0, lead_time_p90=7.0)],
        packaging_specs={"SKU-1": pkg},
        sku_zone_profiles={"SKU-1": ("DRY", "RELEASED", None)},
        storage_zones=(zone,),
        dock_flows=[DockFlowRecord("WH-1", 5.0, 0.1, 2.0, 2)],
        cash_weeks=[CashWeekRecord(w, 0, 50_000_000_000) for w in range(10)],
        transport_lanes=[TransportLaneRecord("SKU-1", 10.5, lane_distance_km=100.0, default_equipment_id=hc.equipment_id, packaging=pkg)],
        transport_equipments=(hc,),
        comex_shipments=(sh,),
        customs_clocks=(clk,),
        governance=_gov(),
        as_of_date=date(2026, 11, 26),
    )
    intent = PerturbationIntent(
        kind="replenishment",
        sku_ids=("SKU-1",),
        proposed_delta={"order_qty": order_qty, "gate_out_date": "2026-11-04", "shipment_id": "SH-1"},
    )
    d1 = evaluate_intent(state, intent)
    d2 = evaluate_intent(state, intent)
    assert d1.sha256_inputs == d2.sha256_inputs
    assert d1.verdicts == d2.verdicts

    # Cuando has_equipment se apaga, L5 sigue evaluando dock si hay gate_out_date; por eso quitamos gate_out_date salvo para clocks
    degraded = state.with_mask_disabled(view_name, mask_name)
    d_deg = evaluate_intent(degraded, intent)
    assert len(d_deg.verdicts) == 7
    assert tuple(v.law_id for v in d_deg.verdicts) == ALL_LAWS
    assert d_deg.conservation_delta_e6 == 0
    assert verify_guided(d_deg.guided_outcome) == []
    if mask_name != "has_equipment":
        assert d_deg.verdict_for(dep_law).status == "NOT_EVALUABLE"
