"""Puente Bodega 3D -> L3 y Showcase de los 4 Objetos Fisicos Discretos (Capa 5, 0 LLM)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any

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
    slot_pools_from_layout,
    valuate_shipment,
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
from warehouse.generator import generate_layout
from warehouse.model import Layout, Rack, Slot

if TYPE_CHECKING:
    from jobs.physical_audit_job import PhysicalAuditReport

_DEMO_AS_OF = date(2026, 11, 26)

_RACK_ZONE_CONFIG: dict[str, tuple[str, str, float, float]] = {
    "R1": ("DRY", "RELEASED", 1200.0, 4800.0),
    "R2": ("CHILLED", "RELEASED", 1100.0, 4000.0),
    "R3": ("HAZMAT", "RELEASED", 1000.0, 3500.0),
}


def _demo_governance(hat_thresholds: dict[str, float] | None = None) -> GovernanceRecord:
    thresholds = hat_thresholds or {
        h: 1e9 for h in ("comprador", "planner", "cfo", "comercial", "transporte", "merma")
    }
    return GovernanceRecord(hat_thresholds=thresholds, incentive_scheme="tco_aligned")


def _typed_3d_layout() -> Layout:
    base = generate_layout(
        {
            "site": {"width_m": 120.0, "depth_m": 100.0},
            "building": {"width_m": 60.0, "depth_m": 50.0, "height_m": 10.0, "levels": 4},
            "racks": {"modules": 3, "bays_per_rack": 5, "aisle_width_m": 3.5},
            "docks": {"count": 4},
            "gates": {"count": 2},
        }
    )
    typed_racks: list[Rack] = []
    for rack in base.racks:
        zk, hs, slot_w, bay_w = _RACK_ZONE_CONFIG.get(rack.id, ("DRY", "RELEASED", 1200.0, 4800.0))
        typed_racks.append(
            replace(
                rack,
                zone_kind=zk,
                hold_status=hs,
                max_weight_kg_per_slot=slot_w,
                bay_max_weight_kg=bay_w,
                beam_thickness_mm=120.0,
            )
        )
    typed_slots: list[Slot] = []
    for slot in base.slots:
        zk, hs, slot_w, _ = _RACK_ZONE_CONFIG.get(slot.rack_id, ("DRY", "RELEASED", 1200.0, 4800.0))
        typed_slots.append(
            replace(
                slot,
                zone_kind=zk,
                hold_status=hs,
                max_weight_kg=slot_w,
                capacity_pallets=1,
            )
        )
    return replace(base, racks=tuple(typed_racks), slots=tuple(typed_slots))


def build_3d_warehouse_bridge() -> tuple[tuple[StorageZone, ...], dict[str, Any]]:
    """Genera un Layout 3D real y lo compila en StorageZones no fungibles via slot_pools_from_layout."""
    layout = _typed_3d_layout()
    zones = slot_pools_from_layout(
        layout,
        location_id="WH-3D-1",
        used_by_zone={
            (ThermalClass.DRY, "RELEASED"): 5,
            (ThermalClass.CHILLED, "RELEASED"): 0,
        },
        overflow_rates_pallet_e6={
            (ThermalClass.CHILLED, "RELEASED"): 3_000_000,
        },
    )
    zone_rows = [
        {
            "zone_id": z.zone_id,
            "location_id": z.location_id,
            "thermal_class": z.compatibility.thermal_class.value,
            "hold_status": z.compatibility.hold_status,
            "hazmat_only": bool(z.compatibility.hazmat_only),
            "total_positions": z.total_positions,
            "used_positions": z.used_positions,
            "free_positions": z.free_positions,
            "free_ground_positions": z.free_ground_positions,
            "slot_max_weight_kg": str(z.min_slot_max_weight_kg) if z.min_slot_max_weight_kg is not None else None,
            "bay_max_weight_kg": str(z.min_bay_max_weight_kg) if z.min_bay_max_weight_kg is not None else None,
            "clear_slot_height_mm": str(z.min_clear_slot_height_mm) if z.min_clear_slot_height_mm is not None else None,
            "rack_ids": sorted({rid for p in z.pools for rid in p.rack_ids}),
            "overflow_3pl_cost_pallet_day_e6": z.overflow_3pl_cost_pallet_day_e6,
        }
        for z in zones
    ]
    bridge_meta = {
        "location_id": "WH-3D-1",
        "building": {
            "width_m": layout.building.width_m,
            "depth_m": layout.building.depth_m,
            "height_m": layout.building.height_m,
            "levels": layout.building.levels,
        },
        "racks_count": len(layout.racks),
        "slots_count": len(layout.slots),
        "docks_count": len(layout.docks),
        "zones": zone_rows,
    }
    return zones, bridge_meta


def _handoff_summary(dossier_outcome: Any) -> dict[str, Any]:
    first = dossier_outcome.handoffs[0] if dossier_outcome.handoffs else None
    return {
        "status": dossier_outcome.status,
        "required": dossier_outcome.status == "handoff",
        "title": first.title if first is not None else "",
        "steps": list(first.steps) if first is not None else [],
        "risk_if_skipped": first.risk_if_skipped if first is not None else "",
    }


def _run_fixture_a() -> dict[str, Any]:
    hc = container_40hc()
    door_fail = evaluate_equipment_load(
        hc,
        [CargoLine("TALL", Decimal("1"), Decimal("1000"), Decimal("3"), pallets_required=1, pallet_height_mm=Decimal("2620"))],
    )
    ev_load = evaluate_equipment_load(
        hc,
        [
            CargoLine("SKU-A1", Decimal("120"), Decimal("4500"), Decimal("33.75"), pallets_required=12, pallet_height_mm=Decimal("2344")),
            CargoLine("SKU-A2", Decimal("80"), Decimal("3000"), Decimal("22.50"), pallets_required=8, pallet_height_mm=Decimal("2344")),
            CargoLine("SKU-A3", Decimal("60"), Decimal("2280"), Decimal("16.88"), pallets_required=6, pallet_height_mm=Decimal("2344")),
        ],
    )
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
    val = valuate_shipment(sh_fob)
    state = CanonicalWorldState.from_records(
        skus=[
            SkuRecord(
                s.sku_id,
                book_on_hand=200.0,
                physical_count_qty=200.0,
                on_order=0.0,
                daily_demand=2.0,
                demand_std_daily=0.3,
                reorder_point=20.0,
                unit_cost_e6=s.invoice_unit_price_e6,
                list_price_e6=s.invoice_unit_price_e6 * 2,
                shelf_life_days=365.0,
            )
            for s in lines
        ],
        suppliers=[
            SupplierContractRecord(
                s.sku_id,
                "SUP-CN",
                agreed_price_e6=s.invoice_unit_price_e6,
                dpo_days=30,
                payment_terms_source="stated",
                lead_time_measured_mean=15.0,
                lead_time_std=2.0,
                lead_time_p90=20.0,
                kraljic_quadrant="leverage",
                qualified_alternates=2,
                switching_cost_e6=100_000_000,
            )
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
        governance=_demo_governance(),
        as_of_date=_DEMO_AS_OF,
    )
    dossier = evaluate_intent(
        state,
        PerturbationIntent(kind="replenishment", sku_ids=("SKU-A1", "SKU-A2", "SKU-A3"), proposed_delta={"shipment_id": "FCL-A"}),
    )
    return {
        "fixture_id": "FIXTURE-A",
        "title": "FCL 40'HC cube-out, puerta 2585 mm, doble FX e IVA aduanero en L6",
        "door_check_binding": door_fail.binding_constraint,
        "equipment_id": ev_load.equipment_id,
        "units_required": ev_load.units_required,
        "binding_constraint": ev_load.binding_constraint,
        "cif_total_e6": val.cif_total_e6,
        "inventory_landed_cost_e6": val.inventory_landed_cost_e6,
        "customs_vat_cash_outflow_e6": val.customs_vat_cash_outflow_e6,
        "total_cash_outflow_e6": val.total_cash_outflow_e6,
        "proration_conservation_delta_e6": val.proration_conservation_delta_e6,
        "l6_status": dossier.verdict_for("L6_CAJA_SEMANAL").status,
        "guided_status": dossier.guided_outcome.status,
        "broker_handoff": _handoff_summary(dossier.guided_outcome),
        "conservation_delta_e6": dossier.conservation_delta_e6,
    }


def _run_fixture_b(zones_3d: tuple[StorageZone, ...]) -> dict[str, Any]:
    reefer = container_40hc_reefer()
    pkg = PackagingSpec(
        sku_id="SKU-B1",
        unit=UnitSpec(Decimal("11.0"), Decimal("11.5"), thermal_class="CHILLED"),
        master_case=MasterCaseSpec(5, DimensionsMm(Decimal("400"), Decimal("300"), Decimal("250")), Decimal("0.5")),
        pallet=PalletPattern(10, 2, PALLET_GMA_MM, Decimal("22"), Decimal("1800"), deck_max_dynamic_kg=Decimal("1500")),
    )
    z_quar = StorageZone(
        "WH-3D-1",
        "CHILLED_QUARANTINE",
        ZoneCompatibilityKey(ThermalClass.CHILLED, "QUARANTINE"),
        (SlotPool("P-Q", ZoneCompatibilityKey(ThermalClass.CHILLED, "QUARANTINE"), 15, 0, Decimal("2.0"), Decimal("1200")),),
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
    case = merge_case(
        [
            DocumentSlice("commercial_invoice", {"total_qty": "2250", "total_value": "45000", "incoterm": "FOB", "currency": "USD"}),
            DocumentSlice("packing_list", {"total_qty": "2250", "gross_weight": "26400"}),
            DocumentSlice("bill_of_lading", {"bl_no": "BL-B", "gross_weight": "26000"}),
        ]
    )
    sh = ImportShipment(
        "SH-B",
        "FCL",
        "FOB",
        "USD",
        (ShipmentLine("SKU-B1", Decimal("2250"), 5_000_000, Decimal("26400"), Decimal("45"), hs_code="0304.81"),),
        international_freight_e6=5_500_000_000,
        international_insurance_e6=450_000_000,
        clearance_week=1,
        customs_clock=clk,
        import_case=case,
        aforo_delay_days_on_conflict=3,
    )
    gov = _demo_governance({"comprador": 1e9, "planner": 1e9, "cfo": 1e9, "comercial": 1.0, "transporte": 0.01, "merma": 1e9})
    state = CanonicalWorldState.from_records(
        skus=[
            SkuRecord(
                "SKU-B1",
                book_on_hand=900.0,
                physical_count_qty=900.0,
                on_order=0.0,
                daily_demand=90.0,
                demand_std_daily=5.0,
                reorder_point=200.0,
                unit_cost_e6=5_000_000,
                list_price_e6=12_000_000,
                shelf_life_days=120.0,
            ),
        ],
        suppliers=[
            SupplierContractRecord(
                "SKU-B1",
                "SUP-RF",
                agreed_price_e6=5_000_000,
                dpo_days=30,
                payment_terms_source="stated",
                lead_time_measured_mean=5.0,
                lead_time_std=1.0,
                lead_time_p90=8.0,
                kraljic_quadrant="leverage",
                qualified_alternates=2,
                switching_cost_e6=100_000_000,
            ),
        ],
        packaging_specs={"SKU-B1": pkg},
        sku_zone_profiles={"SKU-B1": ("CHILLED", "RELEASED", None)},
        storage_zones=(*zones_3d, z_quar),
        dock_flows=[DockFlowRecord("WH-3D-1", arrival_rate_lambda=8.0, exception_prob_pe=0.1, service_rate_h=2.0, staff_n=2)],
        cash_weeks=[CashWeekRecord(w, committed_outflow_week_e6=0, cash_cap_week_e6=200_000_000_000) for w in range(10)],
        transport_lanes=[
            TransportLaneRecord(
                "SKU-B1",
                unit_gross_weight_kg=11.8,
                lane_distance_km=120.0,
                default_equipment_id=reefer.equipment_id,
                packaging=pkg,
                thermal_class="CHILLED",
                equipment_trip_cost_e6=2_500_000_000,
            ),
        ],
        transport_equipments=(reefer,),
        road_jurisdiction="cl",
        comex_shipments=(sh,),
        governance=gov,
        as_of_date=_DEMO_AS_OF,
    )
    dossier = evaluate_intent(
        state,
        PerturbationIntent(
            kind="replenishment",
            sku_ids=("SKU-B1",),
            proposed_delta={"order_qty": 2250, "lot_qtys:SKU-B1": "750,750,750", "gate_out_date": "2026-11-09", "shipment_id": "SH-B"},
        ),
    )
    l3_ctx = dossier.law_context.get("L3_ESPACIO_M3", {})
    l5_ctx = dossier.law_context.get("L5_COLAS_BYPASS", {})
    l7_ctx = dossier.law_context.get("L7_INCENTIVOS_AUTORIDAD", {})
    tr_eval = l5_ctx.get("transport_evaluation")
    zone_eval = l3_ctx.get("zone_evaluation")
    breach_codes = [b.code for b in zone_eval.breaches] if zone_eval is not None else []
    hat_obj = list(l7_ctx.get("hat_objections", ()))
    return {
        "fixture_id": "FIXTURE-B",
        "title": "Precipicio intermodal D.S. 158 (26.4 t), puente 3D FEFO en rack y reloj LFD Reefer",
        "uses_3d_warehouse_bridge": True,
        "added_pallets": int(l3_ctx.get("added_pallets", 0)),
        "zone_breaches": breach_codes,
        "binding_constraint": tr_eval.binding_constraint if tr_eval is not None else None,
        "intermodal_cliff_hit": bool(tr_eval.intermodal_cliff_hit) if tr_eval is not None else False,
        "port_demurrage_e6": int(l5_ctx.get("port_demurrage_e6", 0)),
        "hat_objections": hat_obj,
        "hat_transporte_triggered": HAT_TRANSPORTE in [o.split(":")[1] for o in hat_obj if ":" in o],
        "l3_status": dossier.verdict_for("L3_ESPACIO_M3").status,
        "l5_status": dossier.verdict_for("L5_COLAS_BYPASS").status,
        "l7_status": dossier.verdict_for("L7_INCENTIVOS_AUTORIDAD").status,
        "conservation_delta_e6": dossier.conservation_delta_e6,
    }


def _run_fixture_c() -> dict[str, Any]:
    parcel = parcel_courier()
    sh_c1 = ImportShipment(
        "COU-1",
        "COURIER",
        "FOB",
        "USD",
        (ShipmentLine("SKU-C1", Decimal("10"), 42_000_000, chargeable_weight_kg=Decimal("26.5"), hs_code="6109.10"),),
        international_freight_e6=120_000_000,
        uninsured=True,
        clearance_week=1,
    )
    v_c1 = valuate_shipment(sh_c1)
    ev_c3 = evaluate_equipment_load(
        parcel,
        [CargoLine("SKU-C3", Decimal("1"), Decimal("10"), Decimal("0.2"), piece_dims_mm=DimensionsMm(Decimal("1350"), Decimal("400"), Decimal("400")))],
    )
    sh_c3 = ImportShipment(
        "COU-3",
        "COURIER",
        "FOB",
        "USD",
        (ShipmentLine("SKU-C3", Decimal("10"), 345_000_000, chargeable_weight_kg=Decimal("26.5"), hs_code="8471.30"),),
        international_freight_e6=250_000_000,
        international_insurance_e6=30_000_000,
        clearance_week=1,
    )
    state = CanonicalWorldState.from_records(
        skus=[
            SkuRecord(
                "SKU-C3",
                book_on_hand=50.0,
                physical_count_qty=50.0,
                on_order=0.0,
                daily_demand=2.0,
                demand_std_daily=0.5,
                reorder_point=10.0,
                unit_cost_e6=345_000_000,
                list_price_e6=500_000_000,
                shelf_life_days=365.0,
            ),
        ],
        suppliers=[
            SupplierContractRecord(
                "SKU-C3",
                "SUP-US",
                agreed_price_e6=345_000_000,
                dpo_days=30,
                payment_terms_source="stated",
                lead_time_measured_mean=4.0,
                lead_time_std=0.5,
                lead_time_p90=6.0,
                kraljic_quadrant="leverage",
                qualified_alternates=2,
                switching_cost_e6=50_000_000,
            ),
        ],
        warehouse_spaces=[WarehouseSpaceRecord("WH-1", used_volume_m3=10.0, available_volume_m3=200.0)],
        sku_volumes_m3={"SKU-C3": 0.05},
        dock_flows=[DockFlowRecord("WH-1", arrival_rate_lambda=4.0, exception_prob_pe=0.1, service_rate_h=2.0, staff_n=2)],
        cash_weeks=[CashWeekRecord(w, committed_outflow_week_e6=0, cash_cap_week_e6=20_000_000_000) for w in range(10)],
        comex_shipments=(sh_c3,),
        governance=_demo_governance(),
        as_of_date=_DEMO_AS_OF,
    )
    dossier = evaluate_intent(
        state,
        PerturbationIntent(kind="replenishment", sku_ids=("SKU-C3",), proposed_delta={"shipment_id": "COU-3"}),
    )
    return {
        "fixture_id": "FIXTURE-C",
        "title": "e-Comex Courier Jensen, techo dimensional 1200 mm y cruce Ley 21.713 -> DIN",
        "c1_regime": v_c1.regime,
        "c1_ad_valorem_e6": int(v_c1.ad_valorem_total_e6 or 0),
        "c1_vat_e6": int(v_c1.customs_vat_cash_outflow_e6 or 0),
        "c1_theoretical_insurance": bool(v_c1.theoretical_insurance_applied),
        "c3_dimensional_binding": ev_c3.binding_constraint,
        "c3_regime": "FORMAL_DIN",
        "c3_guided_status": dossier.guided_outcome.status,
        "broker_handoff": _handoff_summary(dossier.guided_outcome),
        "conservation_delta_e6": dossier.conservation_delta_e6 + v_c1.proration_conservation_delta_e6,
    }


def build_physical_showcase() -> dict[str, Any]:
    """Construye el showcase completo: puente 3D -> L3 y los 3 Casos Frontera."""
    zones_3d, bridge_meta = build_3d_warehouse_bridge()
    fix_a = _run_fixture_a()
    fix_b = _run_fixture_b(zones_3d)
    fix_c = _run_fixture_c()
    fixtures: Sequence[dict[str, Any]] = (fix_a, fix_b, fix_c)
    all_zero = all(int(f["conservation_delta_e6"]) == 0 for f in fixtures) and int(fix_a["proration_conservation_delta_e6"]) == 0
    handoffs_req = sum(
        1 for f in (fix_a, fix_c) if isinstance(f.get("broker_handoff"), dict) and f["broker_handoff"].get("required")
    )
    return {
        "warehouse_3d_bridge": bridge_meta,
        "fixtures": list(fixtures),
        "all_conservation_zero": all_zero,
        "summary_kpis": {
            "fixtures_count": len(fixtures),
            "warehouse_3d_racks": bridge_meta["racks_count"],
            "warehouse_3d_slots": bridge_meta["slots_count"],
            "warehouse_3d_zones": len(bridge_meta["zones"]),
            "port_demurrage_e6": fix_b["port_demurrage_e6"],
            "intermodal_cliffs_detected": 1 if fix_b["intermodal_cliff_hit"] else 0,
            "broker_handoffs_required": handoffs_req,
        },
    }


def summarize_physical_audit_report(report: PhysicalAuditReport) -> dict[str, Any]:
    """Serializa un PhysicalAuditReport real de Nivel 0 para trunk_demo_bundle."""
    breaches = (
        [{"zone_id": b.zone_id, "sku_id": b.sku_id, "code": b.code, "detail": b.detail} for b in report.zone_evaluation.breaches]
        if report.zone_evaluation is not None
        else []
    )
    return {
        "sha256_report": report.sha256_report,
        "summary": report.summary,
        "conservation_delta_e6": int(report.conservation_delta_e6),
        "domain_statuses": dict(report.domain_statuses),
        "missing_by_domain": {k: list(v) for k, v in sorted(report.missing_by_domain.items())},
        "packaging_faults": [
            {"sku_id": pf.sku_id, "code": pf.fault.code, "field": pf.fault.field, "message": pf.fault.message}
            for pf in report.packaging_faults
        ],
        "zone_breaches": breaches,
        "transport_loads": [
            {
                "load_id": lid,
                "equipment_id": ev.equipment_id,
                "is_feasible": bool(ev.is_feasible),
                "units_required": int(ev.units_required),
                "binding_constraint": ev.binding_constraint,
                "intermodal_cliff_hit": bool(ev.intermodal_cliff_hit),
                "chargeable_weight_kg": str(ev.chargeable_weight_kg),
            }
            for lid, ev in sorted(report.transport_evaluations.items())
        ],
        "comex_valuations": [
            {
                "shipment_id": v.shipment_id,
                "status": v.status,
                "regime": v.regime,
                "inventory_landed_cost_e6": v.inventory_landed_cost_e6,
                "customs_vat_cash_outflow_e6": v.customs_vat_cash_outflow_e6,
                "broker_handoff_required": bool(v.broker_handoff is not None and v.broker_handoff.required),
            }
            for v in report.comex_valuations
        ],
    }
