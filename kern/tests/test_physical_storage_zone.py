"""Tests unitarios, puente 3D, degradación y propiedad Hypothesis P-PHYS-2 para Slice 2 (StorageZone)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st

from src.logistics.temperature import ThermalClass
from src.physical import (
    PALLET_GMA_MM,
    DimensionsMm,
    MasterCaseSpec,
    PackagingSpec,
    PalletPattern,
    SkuZoneDemand,
    SlotPool,
    StorageZone,
    UnitSpec,
    ZoneCompatibilityKey,
    evaluate_zone_capacity,
    slot_pools_from_layout,
)
from src.trunk import (
    CanonicalWorldState,
    CashWeekRecord,
    DockFlowRecord,
    GovernanceRecord,
    PerturbationIntent,
    SkuRecord,
    SupplierContractRecord,
    evaluate_intent,
)
from warehouse.generator import generate_layout


def _pkg(sku: str, unit_kg: str = "10.0", ti: int = 4, hi: int = 5) -> PackagingSpec:
    return PackagingSpec(
        sku_id=sku,
        unit=UnitSpec(net_weight_kg=Decimal(unit_kg), gross_weight_kg=Decimal(unit_kg)),
        master_case=MasterCaseSpec(
            units_per_case=1,
            dims_mm=DimensionsMm(Decimal("500"), Decimal("400"), Decimal("250")),
        ),
        pallet=PalletPattern(
            cases_per_layer_ti=ti,
            layers_per_pallet_hi=hi,
            pallet_base_dims_mm=PALLET_GMA_MM,
            pallet_tare_kg=Decimal("22"),
            max_pallet_height_mm=Decimal("1800"),
        ),
    )


def test_warehouse_3d_layout_bridges_to_storage_zones_without_src_importing_warehouse() -> None:
    layout = generate_layout({"racks": {"modules": 2, "bays_per_rack": 5}, "building": {"levels": 4}})
    zones = slot_pools_from_layout(
        layout,
        location_id="WH-3D",
        used_by_zone={(ThermalClass.DRY, "RELEASED"): 10},
        overflow_rates_pallet_e6={(ThermalClass.DRY, "RELEASED"): 2_000_000},
    )
    assert len(zones) == 1
    z = zones[0]
    assert z.location_id == "WH-3D"
    assert z.total_positions == 2 * 5 * 4
    assert z.used_positions == 10
    assert z.free_positions == 30
    assert z.min_clear_slot_height_mm is not None and z.min_clear_slot_height_mm > Decimal("2000")


def test_orthogonal_axes_hazmat_ds43_and_structural_rack_limits() -> None:
    z_dry = StorageZone(
        location_id="WH-1",
        zone_id="DRY_REL",
        compatibility=ZoneCompatibilityKey(ThermalClass.DRY, "RELEASED"),
        pools=(SlotPool("P-DRY", ZoneCompatibilityKey(ThermalClass.DRY, "RELEASED"), 100, 0, Decimal("2.0"), Decimal("1000")),),
        overflow_3pl_cost_pallet_day_e6=1_000_000,
    )
    z_frozen_q = StorageZone(
        location_id="WH-1",
        zone_id="FROZEN_QUAR",
        compatibility=ZoneCompatibilityKey(ThermalClass.FROZEN, "QUARANTINE"),
        pools=(
            SlotPool(
                "P-FQ",
                ZoneCompatibilityKey(ThermalClass.FROZEN, "QUARANTINE"),
                total_pallet_positions=10,
                used_pallet_positions=2,
                slot_envelope_m3=Decimal("2.0"),
                slot_max_weight_kg=Decimal("800"),
                bay_max_weight_kg=Decimal("2800"),
                levels=4,
                clear_slot_height_mm=Decimal("1500"),
            ),
        ),
    )
    z_hazmat = StorageZone(
        location_id="WH-1",
        zone_id="HAZMAT",
        compatibility=ZoneCompatibilityKey(ThermalClass.DRY, "RELEASED", hazmat_only=True),
        pools=(
            SlotPool(
                "P-HM",
                ZoneCompatibilityKey(ThermalClass.DRY, "RELEASED", hazmat_only=True),
                total_pallet_positions=12,
                used_pallet_positions=0,
                slot_envelope_m3=Decimal("2.0"),
                slot_max_weight_kg=Decimal("1200"),
                hazmat_ground_only=True,
                ground_positions_total=2,
                ground_positions_used=0,
            ),
        ),
        existing_hazmat_classes=("8A",),
    )

    # 1. FROZEN+QUARANTINE excede slot_max_weight (900 > 800), bay_max (3600 > 2800), clear_height (1600 > 1500)
    #    DRY con 100 posiciones libres no compensa, y no hay tarifa 3PL en FROZEN_QUAR
    ev = evaluate_zone_capacity(
        (z_dry, z_frozen_q),
        [
            SkuZoneDemand(
                sku_id="SKU-FQ",
                thermal_class=ThermalClass.FROZEN,
                hold_status="QUARANTINE",
                pallets_required=10,
                max_single_pallet_gross_kg=Decimal("900"),
                pallet_height_mm=Decimal("1600"),
                occupied_volume_m3=Decimal("18"),
                gross_mass_kg=Decimal("9000"),
            )
        ],
        allow_3pl_overflow=True,
    )
    assert ev.is_feasible is False
    codes = {b.code for b in ev.breaches}
    assert {"SLOT_WEIGHT_EXCEEDED", "BAY_FRAME_WEIGHT_EXCEEDED", "SLOT_CLEAR_HEIGHT_EXCEEDED", "ZONE_PALLET_OVERFLOW"} <= codes
    assert ev.missing_zone_3pl_rate is True
    assert ev.overflow_3pl_fee_e6 is None

    # 2. HazMat 8B en zona con 8A existente + >2 posiciones en piso -> segregación D.S. 43 + ground level
    ev_hm = evaluate_zone_capacity(
        (z_hazmat,),
        [
            SkuZoneDemand(
                sku_id="SKU-ALK",
                thermal_class=ThermalClass.DRY,
                hold_status="RELEASED",
                hazmat_class="8B",
                pallets_required=3,
                max_single_pallet_gross_kg=Decimal("600"),
                occupied_volume_m3=Decimal("6"),
                gross_mass_kg=Decimal("1800"),
                requires_ground_containment=True,
            )
        ],
    )
    hm_codes = {b.code for b in ev_hm.breaches}
    assert "HAZMAT_ZONE_SEGREGATION" in hm_codes
    assert "HAZMAT_GROUND_LEVEL_REQUIRED" in hm_codes


def test_l3_trunk_integration_and_level0_degradation() -> None:
    z_dry = StorageZone(
        location_id="WH-1",
        zone_id="DRY_REL",
        compatibility=ZoneCompatibilityKey(ThermalClass.DRY, "RELEASED"),
        pools=(SlotPool("P-DRY", ZoneCompatibilityKey(ThermalClass.DRY, "RELEASED"), 50, 48, Decimal("2.0"), Decimal("1000")),),
        overflow_3pl_cost_pallet_day_e6=1_500_000,
    )
    state = CanonicalWorldState.from_records(
        skus=[
            SkuRecord(
                sku_id="SKU-1",
                book_on_hand=200.0,
                physical_count_qty=200.0,
                on_order=0.0,
                daily_demand=10.0,
                demand_std_daily=1.0,
                reorder_point=50.0,
                unit_cost_e6=10_000_000,
                list_price_e6=20_000_000,
                shelf_life_days=90.0,
            )
        ],
        suppliers=[
            SupplierContractRecord(
                sku_id="SKU-1",
                supplier_id="SUP-1",
                agreed_price_e6=10_000_000,
                dpo_days=30,
                payment_terms_source="stated",
                lead_time_measured_mean=5.0,
                lead_time_std=1.0,
                lead_time_p90=7.0,
                kraljic_quadrant="leverage",
                qualified_alternates=2,
                switching_cost_e6=100_000_000,
            )
        ],
        packaging_specs={"SKU-1": _pkg("SKU-1")},
        sku_zone_profiles={"SKU-1": ("DRY", "RELEASED", None)},
        storage_zones=(z_dry,),
        dock_flows=[DockFlowRecord(location_id="WH-1", arrival_rate_lambda=10.0, exception_prob_pe=0.1, service_rate_h=2.0, staff_n=2)],
        cash_weeks=[CashWeekRecord(week_index=w, committed_outflow_week_e6=0, cash_cap_week_e6=10_000_000_000) for w in range(10)],
        governance=GovernanceRecord(
            hat_thresholds={h: 1e9 for h in ("comprador", "planner", "cfo", "comercial", "transporte", "merma")},
            incentive_scheme="tco_aligned",
        ),
        as_of_date=date(2026, 11, 26),
    )

    # 60 unidades -> 3 pallets > 2 libres -> VIOLATIONS en L3 con conservación exacta
    d_bad = evaluate_intent(state, PerturbationIntent(kind="replenishment", sku_ids=("SKU-1",), proposed_delta={"order_qty": 60}))
    v3 = d_bad.verdict_for("L3_ESPACIO_M3")
    assert v3.status == "VIOLATIONS"
    assert d_bad.conservation_delta_e6 == 0
    assert d_bad.law_context["L3_ESPACIO_M3"]["overflow_pallets"] == 1

    # Apagar has_sku_zone_profile o has_packaging -> NOT_EVALUABLE (jamás colapsa a PASSED)
    for mask in ("has_sku_zone_profile", "has_packaging"):
        degraded = state.with_mask_disabled("space", mask)
        d_deg = evaluate_intent(degraded, PerturbationIntent(kind="replenishment", sku_ids=("SKU-1",), proposed_delta={"order_qty": 20}))
        assert d_deg.verdict_for("L3_ESPACIO_M3").status == "NOT_EVALUABLE"
        assert d_deg.verdict_for("L3_ESPACIO_M3").metric_value is None


@settings(max_examples=200)
@given(
    pallets_chilled=st.integers(1, 30),
    free_chilled=st.integers(0, 15),
    free_dry_extra=st.integers(0, 5000),
    free_quarantine_extra=st.integers(0, 5000),
)
def test_p_phys_2_orthogonal_non_fungibility_and_conservation(
    pallets_chilled, free_chilled, free_dry_extra, free_quarantine_extra
) -> None:
    """P-PHYS-2: holgura en DRY o QUARANTINE jamás vuelve factible un déficit en CHILLED+RELEASED."""
    chilled_used = 20
    chilled_total = chilled_used + free_chilled
    z_chilled = StorageZone(
        location_id="WH-1",
        zone_id="CHILLED_REL",
        compatibility=ZoneCompatibilityKey(ThermalClass.CHILLED, "RELEASED"),
        pools=(SlotPool("P-CH", ZoneCompatibilityKey(ThermalClass.CHILLED, "RELEASED"), chilled_total, chilled_used, Decimal("2.0"), Decimal("1000")),),
    )
    z_dry = StorageZone(
        location_id="WH-1",
        zone_id="DRY_REL",
        compatibility=ZoneCompatibilityKey(ThermalClass.DRY, "RELEASED"),
        pools=(SlotPool("P-DRY", ZoneCompatibilityKey(ThermalClass.DRY, "RELEASED"), free_dry_extra, 0, Decimal("2.0"), Decimal("1000")),),
    )
    z_quar = StorageZone(
        location_id="WH-1",
        zone_id="CHILLED_QUAR",
        compatibility=ZoneCompatibilityKey(ThermalClass.CHILLED, "QUARANTINE"),
        pools=(SlotPool("P-CQ", ZoneCompatibilityKey(ThermalClass.CHILLED, "QUARANTINE"), free_quarantine_extra, 0, Decimal("2.0"), Decimal("1000")),),
    )
    demand = SkuZoneDemand(
        sku_id="SKU-CH",
        thermal_class=ThermalClass.CHILLED,
        hold_status="RELEASED",
        pallets_required=pallets_chilled,
        max_single_pallet_gross_kg=Decimal("500"),
        occupied_volume_m3=Decimal(pallets_chilled) * Decimal("1.8"),
        gross_mass_kg=Decimal(pallets_chilled * 500),
    )

    ev_only = evaluate_zone_capacity((z_chilled,), (demand,))
    ev_with_others = evaluate_zone_capacity((z_chilled, z_dry, z_quar), (demand,))
    assert ev_only.is_feasible == ev_with_others.is_feasible
    assert ev_with_others.is_feasible == (pallets_chilled <= free_chilled)
    assert ev_with_others.pallet_conservation_delta == 0
    assert ev_with_others.volume_conservation_delta_e6 == 0
    assert ev_with_others.mass_conservation_delta_e6 == 0
