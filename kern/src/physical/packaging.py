"""Objeto 1 — ``PackagingSpec``: jerarquía discreta de empaque y falsificación física Nivel 0.

Modela ``unit -> inner (opcional) -> master_case -> pallet (Ti x Hi)`` en unidades exactas
(``Decimal(prec=100)`` y ``*_e6``), detecta maestros ERP físicamente imposibles y
proyecta unidades a cajas/pallets discretos con *honeycombing* explícito y fragmentación
por lotes FEFO.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal

from src.physical.units import (
    DimensionsMm,
    PhysicalFault,
    decimal_ctx,
    decimal_to_e6,
    max_orthogonal_2d_fit,
    to_decimal,
)

_ZERO = Decimal("0")
_MIN_PHYSICAL_DENSITY_KG_M3 = Decimal("0.5")
_MAX_PHYSICAL_DENSITY_KG_M3 = Decimal("25000")

PALLET_GMA_MM = DimensionsMm(Decimal("1200"), Decimal("1000"), Decimal("144"))
PALLET_EUR_MM = DimensionsMm(Decimal("1200"), Decimal("800"), Decimal("144"))


def _pos_int(value: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{label} debe ser entero >= 1, recibido {value!r}")
    return int(value)


def _pos_dec(value: Decimal | int | float | str, label: str) -> Decimal:
    dec = to_decimal(value)
    if dec <= _ZERO:
        raise ValueError(f"{label} debe ser > 0, recibido {value!r}")
    return dec


def _nonneg_dec(value: Decimal | int | float | str, label: str) -> Decimal:
    dec = to_decimal(value)
    if dec < _ZERO:
        raise ValueError(f"{label} debe ser >= 0, recibido {value!r}")
    return dec


@dataclass(frozen=True)
class UnitSpec:
    """Especificación física de una unidad vendible (SKU base)."""

    net_weight_kg: Decimal
    gross_weight_kg: Decimal
    dims_mm: DimensionsMm | None = None
    thermal_class: str = "DRY"
    hazmat_class: str | None = None
    is_food_grade: bool = False
    absorbs_odors: bool = False
    emits_strong_odors: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "net_weight_kg", _nonneg_dec(self.net_weight_kg, "net_weight_kg"))
        object.__setattr__(self, "gross_weight_kg", _pos_dec(self.gross_weight_kg, "gross_weight_kg"))


@dataclass(frozen=True)
class InnerPackSpec:
    """Empaque intermedio opcional dentro de la caja maestra."""

    units_per_inner: int
    tare_weight_kg: Decimal = _ZERO
    dims_mm: DimensionsMm | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "units_per_inner", _pos_int(self.units_per_inner, "units_per_inner"))
        object.__setattr__(self, "tare_weight_kg", _nonneg_dec(self.tare_weight_kg, "tare_weight_kg"))


@dataclass(frozen=True)
class MasterCaseSpec:
    """Caja maestra discreta con cotas externas, tara y límite de compresión."""

    units_per_case: int
    dims_mm: DimensionsMm
    tare_weight_kg: Decimal = _ZERO
    stackable: bool = True
    max_stack_layers: int | None = None
    max_top_load_kg: Decimal | None = None
    declared_gross_weight_kg: Decimal | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "units_per_case", _pos_int(self.units_per_case, "units_per_case"))
        object.__setattr__(self, "tare_weight_kg", _nonneg_dec(self.tare_weight_kg, "tare_weight_kg"))
        if self.max_stack_layers is not None:
            object.__setattr__(
                self, "max_stack_layers", _pos_int(self.max_stack_layers, "max_stack_layers")
            )
        if self.max_top_load_kg is not None:
            object.__setattr__(
                self, "max_top_load_kg", _nonneg_dec(self.max_top_load_kg, "max_top_load_kg")
            )
        if self.declared_gross_weight_kg is not None:
            object.__setattr__(
                self,
                "declared_gross_weight_kg",
                _pos_dec(self.declared_gross_weight_kg, "declared_gross_weight_kg"),
            )


@dataclass(frozen=True)
class PalletPattern:
    """Patrón de estiba discreta en tarima (``Ti x Hi`` + tarima ISO 6780)."""

    cases_per_layer_ti: int
    layers_per_pallet_hi: int
    pallet_base_dims_mm: DimensionsMm = PALLET_GMA_MM
    pallet_tare_kg: Decimal = Decimal("22")
    max_pallet_height_mm: Decimal = Decimal("1800")
    max_overhang_mm: Decimal = _ZERO
    deck_max_dynamic_kg: Decimal | None = None
    pallet_stackable: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "cases_per_layer_ti", _pos_int(self.cases_per_layer_ti, "cases_per_layer_ti")
        )
        object.__setattr__(
            self, "layers_per_pallet_hi", _pos_int(self.layers_per_pallet_hi, "layers_per_pallet_hi")
        )
        object.__setattr__(self, "pallet_tare_kg", _nonneg_dec(self.pallet_tare_kg, "pallet_tare_kg"))
        object.__setattr__(
            self, "max_pallet_height_mm", _pos_dec(self.max_pallet_height_mm, "max_pallet_height_mm")
        )
        object.__setattr__(self, "max_overhang_mm", _nonneg_dec(self.max_overhang_mm, "max_overhang_mm"))
        if self.deck_max_dynamic_kg is not None:
            object.__setattr__(
                self,
                "deck_max_dynamic_kg",
                _pos_dec(self.deck_max_dynamic_kg, "deck_max_dynamic_kg"),
            )

    @property
    def cases_per_pallet(self) -> int:
        return self.cases_per_layer_ti * self.layers_per_pallet_hi


@dataclass(frozen=True)
class PackagingSpec:
    """Jerarquía completa inmutable de empaque de un SKU."""

    sku_id: str
    unit: UnitSpec
    master_case: MasterCaseSpec
    inner: InnerPackSpec | None = None
    pallet: PalletPattern | None = None
    strict_density_check: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.sku_id, str) or not self.sku_id.strip():
            raise ValueError(f"sku_id inválido: {self.sku_id!r}")

    @property
    def units_per_pallet(self) -> int | None:
        if self.pallet is None:
            return None
        return self.pallet.cases_per_pallet * self.master_case.units_per_case

    @property
    def inners_per_case(self) -> int | None:
        if self.inner is None:
            return None
        return self.master_case.units_per_case // self.inner.units_per_inner

    @property
    def case_net_weight_kg(self) -> Decimal:
        return decimal_ctx().multiply(self.unit.net_weight_kg, Decimal(self.master_case.units_per_case))

    @property
    def case_tare_total_kg(self) -> Decimal:
        ctx = decimal_ctx()
        unit_tare = ctx.subtract(self.unit.gross_weight_kg, self.unit.net_weight_kg)
        total = ctx.multiply(unit_tare, Decimal(self.master_case.units_per_case))
        if self.inner is not None and self.master_case.units_per_case % self.inner.units_per_inner == 0:
            n_inners = self.master_case.units_per_case // self.inner.units_per_inner
            total = ctx.add(total, ctx.multiply(self.inner.tare_weight_kg, Decimal(n_inners)))
        return ctx.add(total, self.master_case.tare_weight_kg)

    @property
    def case_gross_weight_kg(self) -> Decimal:
        return decimal_ctx().add(self.case_net_weight_kg, self.case_tare_total_kg)

    @property
    def full_pallet_gross_weight_kg(self) -> Decimal | None:
        if self.pallet is None:
            return None
        ctx = decimal_ctx()
        cases_mass = ctx.multiply(self.case_gross_weight_kg, Decimal(self.pallet.cases_per_pallet))
        return ctx.add(cases_mass, self.pallet.pallet_tare_kg)

    @property
    def full_pallet_height_mm(self) -> Decimal | None:
        if self.pallet is None:
            return None
        ctx = decimal_ctx()
        cargo_h = ctx.multiply(self.master_case.dims_mm.height_mm, Decimal(self.pallet.layers_per_pallet_hi))
        return ctx.add(self.pallet.pallet_base_dims_mm.height_mm, cargo_h)

    @property
    def full_pallet_envelope_m3(self) -> Decimal | None:
        if self.pallet is None:
            return None
        height_mm = self.full_pallet_height_mm
        assert height_mm is not None
        env = DimensionsMm(
            self.pallet.pallet_base_dims_mm.length_mm,
            self.pallet.pallet_base_dims_mm.width_mm,
            height_mm,
        )
        return env.volume_m3


def _check_unit_and_case_faults(spec: PackagingSpec) -> list[PhysicalFault]:
    ctx = decimal_ctx()
    faults: list[PhysicalFault] = []
    if spec.unit.gross_weight_kg < spec.unit.net_weight_kg:
        faults.append(
            PhysicalFault(
                "MASS_INCONSISTENT",
                "unit.gross_weight_kg",
                f"peso bruto unitario ({spec.unit.gross_weight_kg}) < peso neto ({spec.unit.net_weight_kg})",
            )
        )
    if spec.inner is not None and spec.master_case.units_per_case % spec.inner.units_per_inner != 0:
        faults.append(
            PhysicalFault(
                "INNER_DIVISIBILITY",
                "master_case.units_per_case",
                f"units_per_case={spec.master_case.units_per_case} no es múltiplo de units_per_inner={spec.inner.units_per_inner}",
            )
        )
    if spec.master_case.declared_gross_weight_kg is not None:
        computed = spec.case_gross_weight_kg
        if spec.master_case.declared_gross_weight_kg < computed:
            faults.append(
                PhysicalFault(
                    "MASS_INCONSISTENT",
                    "master_case.declared_gross_weight_kg",
                    f"peso bruto declarado ({spec.master_case.declared_gross_weight_kg} kg) < suma física ({computed} kg)",
                )
            )
    if spec.unit.dims_mm is not None:
        packed_vol = ctx.multiply(spec.unit.dims_mm.volume_mm3, Decimal(spec.master_case.units_per_case))
        if spec.master_case.dims_mm.volume_mm3 < packed_vol:
            faults.append(
                PhysicalFault(
                    "VOLUME_INCONSISTENT",
                    "master_case.dims_mm",
                    f"volumen de caja ({spec.master_case.dims_mm.volume_mm3} mm3) < {spec.master_case.units_per_case} * unidad ({packed_vol} mm3)",
                )
            )
    if spec.strict_density_check:
        density = ctx.divide(spec.case_gross_weight_kg, spec.master_case.dims_mm.volume_m3)
        if density > _MAX_PHYSICAL_DENSITY_KG_M3 or density < _MIN_PHYSICAL_DENSITY_KG_M3:
            faults.append(
                PhysicalFault(
                    "DENSITY_OUT_OF_PHYSICAL_BOUNDS",
                    "master_case.dims_mm",
                    f"densidad aparente {density:.2f} kg/m3 fuera de rango físico (probable error cm/mm o g/kg)",
                )
            )
    return faults


def _check_pallet_faults(spec: PackagingSpec, clear_height_mm: Decimal | None) -> list[PhysicalFault]:
    pallet = spec.pallet
    if pallet is None:
        return []
    ctx = decimal_ctx()
    faults: list[PhysicalFault] = []
    avail_l = ctx.add(pallet.pallet_base_dims_mm.length_mm, ctx.multiply(Decimal("2"), pallet.max_overhang_mm))
    avail_w = ctx.add(pallet.pallet_base_dims_mm.width_mm, ctx.multiply(Decimal("2"), pallet.max_overhang_mm))
    max_ti = max_orthogonal_2d_fit(
        avail_l, avail_w, spec.master_case.dims_mm.length_mm, spec.master_case.dims_mm.width_mm
    )
    if pallet.cases_per_layer_ti > max_ti:
        faults.append(
            PhysicalFault(
                "TI_GEOMETRY_IMPOSSIBLE",
                "pallet.cases_per_layer_ti",
                f"Ti={pallet.cases_per_layer_ti} excede ajuste 2D ortogonal máximo ({max_ti}) sobre tarima",
            )
        )
    pallet_h = spec.full_pallet_height_mm
    assert pallet_h is not None
    if pallet_h > pallet.max_pallet_height_mm:
        faults.append(
            PhysicalFault(
                "PALLET_HEIGHT_EXCEEDED",
                "pallet.layers_per_pallet_hi",
                f"altura pallet ({pallet_h} mm) > tope declarado ({pallet.max_pallet_height_mm} mm)",
            )
        )
    if clear_height_mm is not None and pallet_h > clear_height_mm:
        faults.append(
            PhysicalFault(
                "CLEAR_HEIGHT_EXCEEDED",
                "pallet.layers_per_pallet_hi",
                f"altura pallet ({pallet_h} mm) > claro libre ({clear_height_mm} mm)",
            )
        )
    _check_pallet_load_faults(spec, pallet, faults)
    return faults


def _check_pallet_load_faults(
    spec: PackagingSpec, pallet: PalletPattern, faults: list[PhysicalFault]
) -> None:
    ctx = decimal_ctx()
    if not spec.master_case.stackable and pallet.layers_per_pallet_hi > 1:
        faults.append(
            PhysicalFault(
                "NON_STACKABLE_VIOLATED",
                "master_case.stackable",
                f"caja no apilable con Hi={pallet.layers_per_pallet_hi} > 1",
            )
        )
    if spec.master_case.max_stack_layers is not None and pallet.layers_per_pallet_hi > spec.master_case.max_stack_layers:
        faults.append(
            PhysicalFault(
                "MAX_STACK_LAYERS_EXCEEDED",
                "pallet.layers_per_pallet_hi",
                f"Hi={pallet.layers_per_pallet_hi} excede max_stack_layers={spec.master_case.max_stack_layers}",
            )
        )
    if spec.master_case.max_top_load_kg is not None and pallet.layers_per_pallet_hi > 1:
        load_above = ctx.multiply(spec.case_gross_weight_kg, Decimal(pallet.layers_per_pallet_hi - 1))
        if load_above > spec.master_case.max_top_load_kg:
            faults.append(
                PhysicalFault(
                    "TOP_LOAD_EXCEEDED",
                    "master_case.max_top_load_kg",
                    f"compresión superior ({load_above} kg) > límite ({spec.master_case.max_top_load_kg} kg)",
                )
            )
    full_kg = spec.full_pallet_gross_weight_kg
    if pallet.deck_max_dynamic_kg is not None and full_kg is not None and full_kg > pallet.deck_max_dynamic_kg:
        faults.append(
            PhysicalFault(
                "PALLET_DECK_OVERLOAD",
                "pallet.deck_max_dynamic_kg",
                f"masa pallet ({full_kg} kg) > límite dinámico tarima ({pallet.deck_max_dynamic_kg} kg)",
            )
        )


def validate_packaging_master(
    spec: PackagingSpec,
    *,
    clear_height_mm: Decimal | int | float | str | None = None,
) -> tuple[PhysicalFault, ...]:
    """Valida consistencia física y geométrica completa de un ``PackagingSpec``."""
    ch = None if clear_height_mm is None else _pos_dec(clear_height_mm, "clear_height_mm")
    faults = _check_unit_and_case_faults(spec)
    faults.extend(_check_pallet_faults(spec, ch))
    return tuple(faults)


@dataclass(frozen=True)
class PackagingProjection:
    """Proyección discreta exacta de ``qty`` unidades a cajas, pallets y masa."""

    sku_id: str
    qty: Decimal
    inners_required: int | None
    cases_required: int
    pallets_required: int | None
    pallets_without_fefo_split: int | None
    fefo_extra_pallets: int
    net_mass_kg: Decimal
    total_tare_kg: Decimal
    gross_mass_kg: Decimal
    mass_conservation_delta_e6: int
    liquid_product_volume_m3: Decimal
    discrete_cases_volume_m3: Decimal
    discrete_pallet_envelope_m3: Decimal | None
    honeycombing_wasted_m3: Decimal
    honeycombing_ratio: Decimal
    max_single_pallet_gross_kg: Decimal | None
    pallet_height_mm: Decimal | None
    faults: tuple[PhysicalFault, ...]

    @property
    def is_physically_valid(self) -> bool:
        return len(self.faults) == 0


def _ceil_div(num: Decimal, den: int) -> int:
    if num <= _ZERO:
        return 0
    return int(decimal_ctx().divide(num, Decimal(den)).to_integral_value(rounding=ROUND_CEILING))


def _project_pallets(
    spec: PackagingSpec,
    qty_dec: Decimal,
    cases_req: int,
    lot_qtys: Sequence[int | Decimal] | None,
) -> tuple[int | None, int | None, int]:
    if spec.pallet is None:
        return None, None, 0
    cap_c = spec.pallet.cases_per_pallet
    single_pallets = _ceil_div(Decimal(cases_req), cap_c)
    if lot_qtys is None:
        return single_pallets, single_pallets, 0

    ctx = decimal_ctx()
    lot_sum = _ZERO
    fefo_pallets = 0
    for q_raw in lot_qtys:
        q_lot = _nonneg_dec(q_raw, "lot_qty")
        lot_sum = ctx.add(lot_sum, q_lot)
        if q_lot > _ZERO:
            c_lot = _ceil_div(q_lot, spec.master_case.units_per_case)
            fefo_pallets += _ceil_div(Decimal(c_lot), cap_c)
    if lot_sum != qty_dec:
        raise ValueError(f"suma de lotes FEFO ({lot_sum}) != qty total ({qty_dec})")
    return fefo_pallets, single_pallets, max(0, fefo_pallets - single_pallets)


def _compute_masses(
    spec: PackagingSpec,
    qty_dec: Decimal,
    inners_req: int | None,
    cases_req: int,
    pallets_req: int | None,
) -> tuple[Decimal, Decimal, Decimal, int]:
    ctx = decimal_ctx()
    net_mass = ctx.multiply(qty_dec, spec.unit.net_weight_kg)
    unit_tare = ctx.multiply(qty_dec, ctx.subtract(spec.unit.gross_weight_kg, spec.unit.net_weight_kg))
    inner_tare = (
        ctx.multiply(Decimal(inners_req), spec.inner.tare_weight_kg)
        if (inners_req is not None and spec.inner is not None)
        else _ZERO
    )
    case_tare = ctx.multiply(Decimal(cases_req), spec.master_case.tare_weight_kg)
    pallet_tare = (
        ctx.multiply(Decimal(pallets_req), spec.pallet.pallet_tare_kg)
        if (pallets_req is not None and spec.pallet is not None)
        else _ZERO
    )
    total_tare = ctx.add(ctx.add(unit_tare, inner_tare), ctx.add(case_tare, pallet_tare))
    gross_mass = ctx.add(net_mass, total_tare)
    delta_e6 = decimal_to_e6(gross_mass) - decimal_to_e6(ctx.add(net_mass, total_tare))
    return net_mass, total_tare, gross_mass, delta_e6


def _max_single_pallet_kg(
    spec: PackagingSpec, qty_dec: Decimal, cases_req: int, pallets_req: int | None
) -> Decimal | None:
    if spec.pallet is None or pallets_req is None:
        return None
    if pallets_req == 0:
        return _ZERO
    ctx = decimal_ctx()
    if cases_req >= spec.pallet.cases_per_pallet:
        return spec.full_pallet_gross_weight_kg
    unit_mass = ctx.multiply(qty_dec, spec.unit.gross_weight_kg)
    case_tares = ctx.multiply(Decimal(cases_req), spec.master_case.tare_weight_kg)
    inner_tares = _ZERO
    if spec.inner is not None:
        inner_tares = ctx.multiply(
            Decimal(_ceil_div(qty_dec, spec.inner.units_per_inner)), spec.inner.tare_weight_kg
        )
    return ctx.add(ctx.add(unit_mass, case_tares), ctx.add(inner_tares, spec.pallet.pallet_tare_kg))


def project_units(
    spec: PackagingSpec,
    qty: int | Decimal | float | str,
    *,
    lot_qtys: Sequence[int | Decimal] | None = None,
    clear_height_mm: Decimal | int | float | str | None = None,
) -> PackagingProjection:
    """Proyecta ``qty`` unidades discretamente a cajas, pallets, masa exacta y honeycombing."""
    ctx = decimal_ctx()
    qty_dec = _nonneg_dec(qty, "qty")
    faults = validate_packaging_master(spec, clear_height_mm=clear_height_mm)

    inners_req = _ceil_div(qty_dec, spec.inner.units_per_inner) if spec.inner is not None else None
    cases_req = _ceil_div(qty_dec, spec.master_case.units_per_case)
    pallets_req, pallets_no_split, fefo_extra = _project_pallets(spec, qty_dec, cases_req, lot_qtys)
    net_mass, total_tare, gross_mass, mass_delta_e6 = _compute_masses(
        spec, qty_dec, inners_req, cases_req, pallets_req
    )

    if spec.unit.dims_mm is not None:
        liquid_vol = ctx.multiply(qty_dec, spec.unit.dims_mm.volume_m3)
    else:
        liquid_vol = ctx.divide(
            ctx.multiply(qty_dec, spec.master_case.dims_mm.volume_m3),
            Decimal(spec.master_case.units_per_case),
        )

    discrete_cases_vol = ctx.multiply(Decimal(cases_req), spec.master_case.dims_mm.volume_m3)
    discrete_pallet_env = (
        ctx.multiply(Decimal(pallets_req), spec.full_pallet_envelope_m3)
        if (pallets_req is not None and spec.full_pallet_envelope_m3 is not None)
        else None
    )
    eff_cube = discrete_pallet_env if discrete_pallet_env is not None else discrete_cases_vol
    wasted = max(_ZERO, ctx.subtract(eff_cube, liquid_vol))
    ratio = ctx.divide(wasted, eff_cube) if eff_cube > _ZERO else _ZERO

    return PackagingProjection(
        sku_id=spec.sku_id,
        qty=qty_dec,
        inners_required=inners_req,
        cases_required=cases_req,
        pallets_required=pallets_req,
        pallets_without_fefo_split=pallets_no_split,
        fefo_extra_pallets=fefo_extra,
        net_mass_kg=net_mass,
        total_tare_kg=total_tare,
        gross_mass_kg=gross_mass,
        mass_conservation_delta_e6=mass_delta_e6,
        liquid_product_volume_m3=liquid_vol,
        discrete_cases_volume_m3=discrete_cases_vol,
        discrete_pallet_envelope_m3=discrete_pallet_env,
        honeycombing_wasted_m3=wasted,
        honeycombing_ratio=ratio,
        max_single_pallet_gross_kg=_max_single_pallet_kg(spec, qty_dec, cases_req, pallets_req),
        pallet_height_mm=spec.full_pallet_height_mm,
        faults=faults,
    )


__all__ = [
    "PALLET_EUR_MM",
    "PALLET_GMA_MM",
    "InnerPackSpec",
    "MasterCaseSpec",
    "PackagingProjection",
    "PackagingSpec",
    "PalletPattern",
    "UnitSpec",
    "project_units",
    "validate_packaging_master",
]
