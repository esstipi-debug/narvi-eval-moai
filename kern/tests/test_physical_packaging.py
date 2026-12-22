"""Tests unitarios y propiedad Hypothesis P-PHYS-1 para Slice 1 (units + PackagingSpec)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.physical import (
    PALLET_GMA_MM,
    DimensionsMm,
    FxSnapshot,
    InnerPackSpec,
    MasterCaseSpec,
    MoneyE6,
    PackagingSpec,
    PalletPattern,
    UnitSpec,
    max_orthogonal_2d_fit,
    project_units,
    prorate_hamilton_e6,
    validate_packaging_master,
)


def _sample_spec() -> PackagingSpec:
    return PackagingSpec(
        sku_id="SKU-1",
        unit=UnitSpec(
            net_weight_kg=Decimal("0.90"),
            gross_weight_kg=Decimal("0.95"),
            dims_mm=DimensionsMm(Decimal("100"), Decimal("80"), Decimal("120")),
        ),
        inner=InnerPackSpec(units_per_inner=5, tare_weight_kg=Decimal("0.10")),
        master_case=MasterCaseSpec(
            units_per_case=10,
            dims_mm=DimensionsMm(Decimal("400"), Decimal("300"), Decimal("250")),
            tare_weight_kg=Decimal("0.40"),
            max_top_load_kg=Decimal("80"),
        ),
        pallet=PalletPattern(
            cases_per_layer_ti=10,
            layers_per_pallet_hi=4,
            pallet_base_dims_mm=PALLET_GMA_MM,
            pallet_tare_kg=Decimal("22"),
            max_pallet_height_mm=Decimal("1600"),
            deck_max_dynamic_kg=Decimal("1000"),
        ),
    )


def test_units_money_fx_hamilton_and_2d_fit() -> None:
    usd = MoneyE6(100_000_000, "usd")
    clp = MoneyE6(95_000_000_000, "CLP")
    with pytest.raises(ValueError, match="incompatibilidad"):
        usd.add(clp)

    fx = FxSnapshot("USD", "CLP", customs_rate=Decimal("950"), spot_rate=Decimal("965"), customs_rate_date=date(2026, 11, 1))
    assert fx.convert_customs_e6(usd, "CLP") == MoneyE6(95_000_000_000, "CLP")
    assert fx.convert_spot_e6(usd, "CLP") == MoneyE6(96_500_000_000, "CLP")
    assert fx.convert_customs_e6(clp, "USD") == usd

    alloc = prorate_hamilton_e6(
        4_800_000_000,
        [("SKU-A", Decimal("12")), ("SKU-B", Decimal("8")), ("SKU-C", Decimal("6"))],
    )
    assert sum(alloc.values()) == 4_800_000_000
    assert alloc == {"SKU-A": 2_215_384_615, "SKU-B": 1_476_923_077, "SKU-C": 1_107_692_308}

    # 40'HC (12032 x 2352 mm) con tarima GMA (1200 x 1000 mm): pinwheel supera el 10*2=20 uniforme
    assert max_orthogonal_2d_fit(12032, 2352, 1200, 1000) >= 21


def test_master_data_physical_falsification_gate() -> None:
    base = _sample_spec()
    assert validate_packaging_master(base) == ()

    # 1. gross < net
    bad_mass = PackagingSpec(
        sku_id="BAD-MASS",
        unit=UnitSpec(net_weight_kg=Decimal("2"), gross_weight_kg=Decimal("1")),
        master_case=base.master_case,
    )
    assert any(f.code == "MASS_INCONSISTENT" for f in validate_packaging_master(bad_mass))

    # 2. case_vol < units * unit_vol
    bad_vol = PackagingSpec(
        sku_id="BAD-VOL",
        unit=UnitSpec(
            net_weight_kg=Decimal("0.5"),
            gross_weight_kg=Decimal("0.6"),
            dims_mm=DimensionsMm(Decimal("200"), Decimal("200"), Decimal("200")),
        ),
        master_case=MasterCaseSpec(
            units_per_case=10,
            dims_mm=DimensionsMm(Decimal("300"), Decimal("200"), Decimal("200")),
        ),
    )
    assert any(f.code == "VOLUME_INCONSISTENT" for f in validate_packaging_master(bad_vol))

    # 3. Error de escala cm cargados como mm -> densidad fuera de rango físico
    cm_as_mm = PackagingSpec(
        sku_id="BAD-CM",
        unit=UnitSpec(net_weight_kg=Decimal("1.0"), gross_weight_kg=Decimal("1.1")),
        master_case=MasterCaseSpec(
            units_per_case=10,
            dims_mm=DimensionsMm(Decimal("40"), Decimal("30"), Decimal("25")),
        ),
    )
    assert any(f.code == "DENSITY_OUT_OF_PHYSICAL_BOUNDS" for f in validate_packaging_master(cm_as_mm))

    # 4. Ti geométricamente imposible sobre tarima 1200x1000 con caja 400x300 (max 10)
    bad_ti = PackagingSpec(
        sku_id="BAD-TI",
        unit=base.unit,
        master_case=base.master_case,
        pallet=PalletPattern(cases_per_layer_ti=12, layers_per_pallet_hi=2),
    )
    assert any(f.code == "TI_GEOMETRY_IMPOSSIBLE" for f in validate_packaging_master(bad_ti))

    # 5. Compresión superior excedida y claro libre excedido
    bad_load = PackagingSpec(
        sku_id="BAD-TOP",
        unit=base.unit,
        master_case=MasterCaseSpec(
            units_per_case=10,
            dims_mm=base.master_case.dims_mm,
            tare_weight_kg=Decimal("0.4"),
            max_top_load_kg=Decimal("15"),
        ),
        pallet=PalletPattern(cases_per_layer_ti=10, layers_per_pallet_hi=4),
    )
    faults_load = validate_packaging_master(bad_load, clear_height_mm=Decimal("1000"))
    codes = {f.code for f in faults_load}
    assert "TOP_LOAD_EXCEEDED" in codes
    assert "CLEAR_HEIGHT_EXCEEDED" in codes


def test_fefo_lot_splitting_increases_discrete_pallets_and_honeycombing() -> None:
    spec = PackagingSpec(
        sku_id="SKU-FEFO",
        unit=UnitSpec(net_weight_kg=Decimal("1.0"), gross_weight_kg=Decimal("1.1")),
        master_case=MasterCaseSpec(
            units_per_case=10,
            dims_mm=DimensionsMm(Decimal("400"), Decimal("300"), Decimal("250")),
            tare_weight_kg=Decimal("0.4"),
        ),
        pallet=PalletPattern(cases_per_layer_ti=10, layers_per_pallet_hi=2, pallet_tare_kg=Decimal("22")),
    )
    # 450 cajas = 4500 unidades; 20 cajas/pallet -> sin split = 23 pallets; 3 lotes de 150 cajas = 8*3 = 24 pallets
    proj = project_units(spec, 4500, lot_qtys=[1500, 1500, 1500])
    assert proj.cases_required == 450
    assert proj.pallets_without_fefo_split == 23
    assert proj.pallets_required == 24
    assert proj.fefo_extra_pallets == 1
    assert proj.mass_conservation_delta_e6 == 0
    assert proj.honeycombing_wasted_m3 > Decimal("0")


@settings(max_examples=200)
@given(
    qty=st.integers(1, 5000),
    units_per_case=st.integers(1, 24),
    ti=st.integers(1, 10),
    hi=st.integers(1, 6),
    unit_net_g=st.integers(50, 2000),
    unit_tare_g=st.integers(0, 200),
    case_tare_g=st.integers(50, 1000),
    n_lots=st.integers(1, 5),
)
def test_p_phys_1_packaging_conservation_and_fefo_monotonicity(
    qty, units_per_case, ti, hi, unit_net_g, unit_tare_g, case_tare_g, n_lots
) -> None:
    """P-PHYS-1: conservación exacta de masa, techos discretos, honeycombing >= 0 y FEFO."""
    unit_net = Decimal(unit_net_g) / Decimal("1000")
    unit_gross = Decimal(unit_net_g + unit_tare_g) / Decimal("1000")
    case_tare = Decimal(case_tare_g) / Decimal("1000")
    # Dimensiones de caja 400x300x200 mm caben en pallet 1200x1000 (ti<=10)
    spec = PackagingSpec(
        sku_id="SKU-PROP",
        unit=UnitSpec(net_weight_kg=unit_net, gross_weight_kg=unit_gross),
        master_case=MasterCaseSpec(
            units_per_case=units_per_case,
            dims_mm=DimensionsMm(Decimal("400"), Decimal("300"), Decimal("200")),
            tare_weight_kg=case_tare,
        ),
        pallet=PalletPattern(
            cases_per_layer_ti=ti,
            layers_per_pallet_hi=hi,
            pallet_base_dims_mm=PALLET_GMA_MM,
            pallet_tare_kg=Decimal("22"),
            max_pallet_height_mm=Decimal("2000"),
        ),
        strict_density_check=False,
    )
    base_lot = qty // n_lots
    rem = qty - base_lot * n_lots
    lots = [base_lot + (1 if i < rem else 0) for i in range(n_lots)]
    assert sum(lots) == qty

    proj = project_units(spec, qty, lot_qtys=lots)
    assert proj.mass_conservation_delta_e6 == 0
    assert proj.gross_mass_kg == proj.net_mass_kg + proj.total_tare_kg
    assert proj.cases_required * units_per_case >= qty
    assert (proj.cases_required - 1) * units_per_case < qty
    assert proj.pallets_required is not None and proj.pallets_without_fefo_split is not None
    assert proj.pallets_required >= proj.pallets_without_fefo_split
    assert proj.discrete_pallet_envelope_m3 is not None
    assert proj.discrete_pallet_envelope_m3 >= proj.discrete_cases_volume_m3 >= proj.liquid_product_volume_m3
    assert proj.honeycombing_wasted_m3 >= Decimal("0")
