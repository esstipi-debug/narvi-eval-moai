"""Objeto 3 — ``TransportEquipment``: física intermodal mar-carretera, geometría y tarifas.

Modela ``Parcel`` (peso volumétrico por bulto con paso de redondeo respetando Jensen,
más techos dimensionales), ``Truck`` (D.S. 158 MOP / 8 jurisdicciones con límites por eje
y PBV) y ``Container`` (ISO 668/1496 ``20'``, ``40'``, ``40'HC``, ``40'HC Reefer`` con
abertura de puerta, línea roja Reefer y ajuste 2D pinwheel de piso).

Evalúa simultáneamente *weigh-out* (CSC vs. carretera destino), *cube-out*, *pallet-out*,
*door/dimensional cap*, *chargeable weight* / ``W-M``, *deficit-weight bumping* y
segregación delegada a ``src.logistics.hazmat`` y ``src.logistics.temperature``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import Literal

from src.logistics.hazmat import (
    HazmatItem,
    normalize_hazmat_class,
    partition_hazmat_shipment,
    validate_manifest_hazmat,
)
from src.logistics.temperature import (
    ReeferEquipment,
    ThermalCargoItem,
    ThermalClass,
    normalize_thermal_class,
    validate_thermal_loading,
)
from src.physical.units import (
    DimensionsMm,
    decimal_ctx,
    decimal_to_e6,
    e6_to_decimal,
    max_orthogonal_2d_fit,
    to_decimal,
)
from src.regulatory.jurisdictions import load_jurisdiction_profile

EquipmentKind = Literal["parcel", "truck", "container"]
_ZERO = Decimal("0")
_THOUSAND = Decimal("1000")
_CUBIC_CM_PER_M3 = Decimal("1000000")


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


def _ceil_int(num: Decimal, den: Decimal) -> int:
    if num <= _ZERO:
        return 0
    return int(decimal_ctx().divide(num, den).to_integral_value(rounding=ROUND_CEILING))


@dataclass(frozen=True)
class AxleLimitsKg:
    """Límites estatutarios por eje en carretera (ej. D.S. 158 MOP Chile)."""

    single_steer_kg: Decimal
    single_dual_kg: Decimal
    tandem_kg: Decimal
    tridem_kg: Decimal
    statutory_citation: str

    def __post_init__(self) -> None:
        for fname in ("single_steer_kg", "single_dual_kg", "tandem_kg", "tridem_kg"):
            object.__setattr__(self, fname, _pos_dec(getattr(self, fname), fname))


CL_DS158_AXLES = AxleLimitsKg(
    single_steer_kg=Decimal("7000"),
    single_dual_kg=Decimal("11000"),
    tandem_kg=Decimal("18000"),
    tridem_kg=Decimal("25000"),
    statutory_citation="Decreto Supremo MOP N° 158/1980 (Chile)",
)


@dataclass(frozen=True)
class WeightBreakTier:
    """Tramo tarifario por peso (aéreo IATA TACT / LTL) en ``*_e6`` por kg."""

    min_weight_kg: Decimal
    rate_per_kg_e6: int
    min_charge_e6: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "min_weight_kg", _nonneg_dec(self.min_weight_kg, "min_weight_kg"))
        if isinstance(self.rate_per_kg_e6, bool) or not isinstance(self.rate_per_kg_e6, int) or self.rate_per_kg_e6 < 0:
            raise ValueError(f"rate_per_kg_e6 inválido: {self.rate_per_kg_e6!r}")
        if isinstance(self.min_charge_e6, bool) or not isinstance(self.min_charge_e6, int) or self.min_charge_e6 < 0:
            raise ValueError(f"min_charge_e6 inválido: {self.min_charge_e6!r}")


def rate_with_deficit_weight(
    chargeable_kg: Decimal | int | float | str,
    tiers: Sequence[WeightBreakTier],
) -> tuple[int, Decimal, int]:
    """Calcula tarifa mínima legal aplicando *deficit-weight bumping* (as-weight).

    Retorna ``(best_cost_e6, billed_weight_kg, applied_rate_per_kg_e6)``.
    """
    if not tiers:
        raise ValueError("tiers no puede estar vacío")
    ctx = decimal_ctx()
    w = _nonneg_dec(chargeable_kg, "chargeable_kg")
    ordered = sorted(tiers, key=lambda t: t.min_weight_kg)

    active = ordered[0]
    for tier in ordered:
        if w >= tier.min_weight_kg:
            active = tier

    best_cost_e6 = max(
        active.min_charge_e6,
        decimal_to_e6(ctx.multiply(w, e6_to_decimal(active.rate_per_kg_e6))),
    )
    best_weight = w
    best_rate = active.rate_per_kg_e6

    for tier in ordered:
        if tier.min_weight_kg > w:
            bump_cost = max(
                tier.min_charge_e6,
                decimal_to_e6(ctx.multiply(tier.min_weight_kg, e6_to_decimal(tier.rate_per_kg_e6))),
            )
            if bump_cost < best_cost_e6:
                best_cost_e6 = bump_cost
                best_weight = tier.min_weight_kg
                best_rate = tier.rate_per_kg_e6

    return best_cost_e6, best_weight, best_rate


@dataclass(frozen=True)
class TransportEquipment:
    """Equipo físico discreto de transporte (``Parcel``, ``Truck`` o ``Container``)."""

    equipment_id: str
    kind: EquipmentKind
    subtype: str
    max_payload_kg: Decimal
    usable_volume_m3: Decimal
    internal_dims_mm: DimensionsMm | None = None
    door_aperture_mm: tuple[Decimal, Decimal] | None = None
    reefer_red_line_clearance_mm: Decimal = _ZERO
    max_pallet_positions: int | None = None
    supported_thermal_classes: tuple[ThermalClass, ...] = (ThermalClass.DRY,)
    multi_compartment: bool = False
    hazmat_allowed: bool = True
    volumetric_divisor_cm3_per_kg: Decimal | None = None
    weight_rounding_step_kg: Decimal | None = None
    wm_ratio_kg_per_m3: Decimal | None = None
    max_dims_mm: DimensionsMm | None = None
    max_length_plus_girth_mm: Decimal | None = None
    container_tare_kg: Decimal = _ZERO
    genset_tare_kg: Decimal = _ZERO
    tractor_chassis_tare_kg: Decimal | None = None
    jurisdiction_code: str | None = None
    axle_limits: AxleLimitsKg | None = None
    statutory_citation: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.equipment_id, str) or not self.equipment_id.strip():
            raise ValueError(f"equipment_id inválido: {self.equipment_id!r}")
        object.__setattr__(self, "max_payload_kg", _pos_dec(self.max_payload_kg, "max_payload_kg"))
        object.__setattr__(self, "usable_volume_m3", _pos_dec(self.usable_volume_m3, "usable_volume_m3"))
        object.__setattr__(
            self, "reefer_red_line_clearance_mm", _nonneg_dec(self.reefer_red_line_clearance_mm, "reefer_red_line_clearance_mm")
        )
        object.__setattr__(self, "container_tare_kg", _nonneg_dec(self.container_tare_kg, "container_tare_kg"))
        object.__setattr__(self, "genset_tare_kg", _nonneg_dec(self.genset_tare_kg, "genset_tare_kg"))
        if self.door_aperture_mm is not None:
            dw = _pos_dec(self.door_aperture_mm[0], "door_width_mm")
            dh = _pos_dec(self.door_aperture_mm[1], "door_height_mm")
            object.__setattr__(self, "door_aperture_mm", (dw, dh))
        if self.volumetric_divisor_cm3_per_kg is not None:
            object.__setattr__(
                self, "volumetric_divisor_cm3_per_kg", _pos_dec(self.volumetric_divisor_cm3_per_kg, "volumetric_divisor")
            )
        if self.weight_rounding_step_kg is not None:
            object.__setattr__(
                self, "weight_rounding_step_kg", _pos_dec(self.weight_rounding_step_kg, "weight_rounding_step_kg")
            )
        if self.wm_ratio_kg_per_m3 is not None:
            object.__setattr__(self, "wm_ratio_kg_per_m3", _pos_dec(self.wm_ratio_kg_per_m3, "wm_ratio_kg_per_m3"))
        if self.max_length_plus_girth_mm is not None:
            object.__setattr__(
                self, "max_length_plus_girth_mm", _pos_dec(self.max_length_plus_girth_mm, "max_length_plus_girth_mm")
            )
        if self.tractor_chassis_tare_kg is not None:
            object.__setattr__(
                self, "tractor_chassis_tare_kg", _nonneg_dec(self.tractor_chassis_tare_kg, "tractor_chassis_tare_kg")
            )

    @property
    def max_load_height_mm(self) -> Decimal | None:
        candidates: list[Decimal] = []
        if self.internal_dims_mm is not None:
            candidates.append(
                decimal_ctx().subtract(self.internal_dims_mm.height_mm, self.reefer_red_line_clearance_mm)
            )
        if self.door_aperture_mm is not None:
            candidates.append(self.door_aperture_mm[1])
        return min(candidates) if candidates else None


def parcel_courier(
    *,
    equipment_id: str = "PARCEL-COURIER",
    max_weight_kg: Decimal = Decimal("30"),
    volumetric_divisor_cm3_per_kg: Decimal = Decimal("5000"),
    weight_rounding_step_kg: Decimal = Decimal("0.5"),
    max_dims_mm: DimensionsMm = DimensionsMm(Decimal("1200"), Decimal("800"), Decimal("800")),
    max_length_plus_girth_mm: Decimal = Decimal("3000"),
) -> TransportEquipment:
    """Courier / paquete expreso con peso volumétrico por bulto y techo dimensional."""
    return TransportEquipment(
        equipment_id=equipment_id,
        kind="parcel",
        subtype="COURIER_PARCEL",
        max_payload_kg=max_weight_kg,
        usable_volume_m3=max_dims_mm.volume_m3,
        volumetric_divisor_cm3_per_kg=volumetric_divisor_cm3_per_kg,
        weight_rounding_step_kg=weight_rounding_step_kg,
        max_dims_mm=max_dims_mm,
        max_length_plus_girth_mm=max_length_plus_girth_mm,
        hazmat_allowed=False,
        statutory_citation="IATA / Courier Dimensional & Piece-Weight Rule",
    )


def truck_from_jurisdiction(
    jurisdiction_code: str = "cl",
    *,
    equipment_id: str | None = None,
    tractor_trailer_tare_kg: Decimal = Decimal("15000"),
    usable_volume_m3: Decimal = Decimal("75"),
    max_pallet_positions: int = 26,
    supported_thermal_classes: tuple[ThermalClass, ...] = (ThermalClass.DRY,),
    multi_compartment: bool = False,
    hazmat_allowed: bool = True,
) -> TransportEquipment:
    """Construye un ``Truck`` anclado en ``src.regulatory.jurisdictions`` (ej. D.S. 158 MOP)."""
    prof = load_jurisdiction_profile(jurisdiction_code)
    tare = _nonneg_dec(tractor_trailer_tare_kg, "tractor_trailer_tare_kg")
    gvw_cap = to_decimal(prof.transport.max_standard_gvw_kg)
    legal_road_payload = min(
        to_decimal(prof.transport.max_payload_kg),
        max(Decimal("1"), decimal_ctx().subtract(gvw_cap, tare)),
    )
    norm_code = prof.code.lower()
    return TransportEquipment(
        equipment_id=equipment_id or f"TRUCK-{norm_code.upper()}",
        kind="truck",
        subtype=f"TRUCK_{norm_code.upper()}",
        max_payload_kg=legal_road_payload,
        usable_volume_m3=usable_volume_m3,
        internal_dims_mm=DimensionsMm(Decimal("13500"), Decimal("2450"), Decimal("2600")),
        door_aperture_mm=(Decimal("2420"), Decimal("2550")),
        max_pallet_positions=max_pallet_positions,
        supported_thermal_classes=supported_thermal_classes,
        multi_compartment=multi_compartment,
        hazmat_allowed=hazmat_allowed,
        tractor_chassis_tare_kg=tare,
        jurisdiction_code=norm_code,
        axle_limits=CL_DS158_AXLES if norm_code == "cl" else None,
        statutory_citation=prof.transport.statutory_citation,
    )


def container_20ft(*, equipment_id: str = "CONT-20FT") -> TransportEquipment:
    """Contenedor marítimo ISO 20' Dry."""
    return TransportEquipment(
        equipment_id=equipment_id,
        kind="container",
        subtype="20FT",
        max_payload_kg=Decimal("28200"),
        usable_volume_m3=Decimal("33.2"),
        internal_dims_mm=DimensionsMm(Decimal("5898"), Decimal("2352"), Decimal("2393")),
        door_aperture_mm=(Decimal("2340"), Decimal("2280")),
        max_pallet_positions=10,
        wm_ratio_kg_per_m3=_THOUSAND,
        container_tare_kg=Decimal("2280"),
        statutory_citation="ISO 668 / ISO 1496-1 (20ft Dry)",
    )


def container_40ft(*, equipment_id: str = "CONT-40FT") -> TransportEquipment:
    """Contenedor marítimo ISO 40' Dry."""
    return TransportEquipment(
        equipment_id=equipment_id,
        kind="container",
        subtype="40FT",
        max_payload_kg=Decimal("26730"),
        usable_volume_m3=Decimal("67.7"),
        internal_dims_mm=DimensionsMm(Decimal("12032"), Decimal("2352"), Decimal("2393")),
        door_aperture_mm=(Decimal("2340"), Decimal("2280")),
        max_pallet_positions=21,
        wm_ratio_kg_per_m3=_THOUSAND,
        container_tare_kg=Decimal("3750"),
        statutory_citation="ISO 668 / ISO 1496-1 (40ft Dry)",
    )


def container_40hc(*, equipment_id: str = "CONT-40HC") -> TransportEquipment:
    """Contenedor marítimo ISO 40' High Cube (puerta 2585 mm < interno 2698 mm)."""
    return TransportEquipment(
        equipment_id=equipment_id,
        kind="container",
        subtype="40HC",
        max_payload_kg=Decimal("26580"),
        usable_volume_m3=Decimal("68.0"),
        internal_dims_mm=DimensionsMm(Decimal("12032"), Decimal("2352"), Decimal("2698")),
        door_aperture_mm=(Decimal("2340"), Decimal("2585")),
        max_pallet_positions=21,
        wm_ratio_kg_per_m3=_THOUSAND,
        container_tare_kg=Decimal("3900"),
        statutory_citation="ISO 668 / ISO 1496-1 (40ft High Cube)",
    )


def container_40hc_reefer(
    *,
    equipment_id: str = "CONT-40HC-REEFER",
    genset_tare_kg: Decimal = Decimal("800"),
    multi_compartment: bool = False,
) -> TransportEquipment:
    """Contenedor ISO 40'HC Reefer con línea roja de aire frío (150 mm) y tara genset."""
    return TransportEquipment(
        equipment_id=equipment_id,
        kind="container",
        subtype="40HC_REEFER",
        max_payload_kg=Decimal("29200"),
        usable_volume_m3=Decimal("67.0"),
        internal_dims_mm=DimensionsMm(Decimal("11585"), Decimal("2285"), Decimal("2545")),
        door_aperture_mm=(Decimal("2280"), Decimal("2500")),
        reefer_red_line_clearance_mm=Decimal("150"),
        max_pallet_positions=20,
        supported_thermal_classes=(ThermalClass.COOL, ThermalClass.CHILLED, ThermalClass.FROZEN),
        multi_compartment=multi_compartment,
        wm_ratio_kg_per_m3=_THOUSAND,
        container_tare_kg=Decimal("4800"),
        genset_tare_kg=genset_tare_kg,
        statutory_citation="ISO 1496-2 (40ft HC Reefer)",
    )


def intermodal_effective_payload_kg(
    equipment: TransportEquipment,
    *,
    jurisdiction_code: str | None = None,
    tractor_chassis_tare_kg: Decimal | None = None,
) -> tuple[Decimal, Decimal | None, str]:
    """Calcula ``min(CSC_payload, road_legal_payload)`` detectando el precipicio mar-carretera."""
    jcode = jurisdiction_code or equipment.jurisdiction_code
    if jcode is None:
        return equipment.max_payload_kg, None, equipment.statutory_citation

    prof = load_jurisdiction_profile(jcode)
    if equipment.kind == "truck":
        return equipment.max_payload_kg, equipment.max_payload_kg, prof.transport.statutory_citation

    chassis = (
        _nonneg_dec(tractor_chassis_tare_kg, "tractor_chassis_tare_kg")
        if tractor_chassis_tare_kg is not None
        else (equipment.tractor_chassis_tare_kg or Decimal("15000"))
    )
    gvw_limit = to_decimal(prof.transport.max_standard_gvw_kg)
    ctx = decimal_ctx()
    total_tare = ctx.add(ctx.add(chassis, equipment.container_tare_kg), equipment.genset_tare_kg)
    road_legal = max(_ZERO, ctx.subtract(gvw_limit, total_tare))
    return min(equipment.max_payload_kg, road_legal), road_legal, prof.transport.statutory_citation


@dataclass(frozen=True)
class CargoLine:
    """Línea de carga física asignada a un ``TransportEquipment``."""

    sku_id: str
    qty: Decimal
    gross_weight_kg: Decimal
    effective_volume_m3: Decimal
    pallets_required: int | None = None
    piece_count: int = 1
    piece_dims_mm: DimensionsMm | None = None
    pallet_height_mm: Decimal | None = None
    pallet_footprint_mm: tuple[Decimal, Decimal] | None = None
    thermal_class: ThermalClass = ThermalClass.DRY
    target_temp_c: float | None = None
    max_temp_c: float | None = None
    hazmat_class: str | None = None
    is_food_grade: bool = False
    absorbs_odors: bool = False
    emits_strong_odors: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "qty", _nonneg_dec(self.qty, "qty"))
        object.__setattr__(self, "gross_weight_kg", _nonneg_dec(self.gross_weight_kg, "gross_weight_kg"))
        object.__setattr__(self, "effective_volume_m3", _nonneg_dec(self.effective_volume_m3, "effective_volume_m3"))
        if isinstance(self.piece_count, bool) or not isinstance(self.piece_count, int) or self.piece_count < 1:
            raise ValueError(f"piece_count debe ser >= 1, recibido {self.piece_count!r}")
        raw_t = self.thermal_class.value if isinstance(self.thermal_class, ThermalClass) else str(self.thermal_class)
        object.__setattr__(self, "thermal_class", normalize_thermal_class(raw_t))
        if self.hazmat_class is not None:
            object.__setattr__(self, "hazmat_class", normalize_hazmat_class(self.hazmat_class))


@dataclass(frozen=True)
class EquipmentLoadEvaluation:
    """Resultado completo multi-eje de carga sobre ``TransportEquipment``."""

    equipment_id: str
    is_feasible: bool
    units_required: int
    binding_constraint: str
    total_gross_kg: Decimal
    total_volumetric_kg: Decimal | None
    chargeable_weight_kg: Decimal
    total_effective_m3: Decimal
    chargeable_wm: Decimal
    total_pallets: int
    effective_payload_kg: Decimal
    csc_payload_kg: Decimal
    road_legal_payload_kg: Decimal | None
    intermodal_cliff_hit: bool
    weight_utilization: Decimal
    volume_utilization: Decimal
    pallet_utilization: Decimal | None
    segregation_feasible: bool
    dimensional_breaches: tuple[str, ...]
    segregation_breaches: tuple[str, ...]
    mass_conservation_delta_e6: int


def _round_up_step(value: Decimal, step: Decimal | None) -> Decimal:
    if step is None or value <= _ZERO:
        return value
    ctx = decimal_ctx()
    steps = ctx.divide(value, step).to_integral_value(rounding=ROUND_CEILING)
    return ctx.multiply(steps, step)


def _eval_chargeable_and_dims(
    equipment: TransportEquipment,
    lines: Sequence[CargoLine],
) -> tuple[Decimal, Decimal | None, Decimal, Decimal, Decimal, int, list[str]]:
    ctx = decimal_ctx()
    total_gross = _ZERO
    total_vol_m3 = _ZERO
    total_pallets = 0
    per_piece_vol_kg = _ZERO
    has_vol_kg = equipment.volumetric_divisor_cm3_per_kg is not None
    chargeable_total = _ZERO
    dim_breaches: list[str] = []
    max_h = equipment.max_load_height_mm

    for line in lines:
        total_gross = ctx.add(total_gross, line.gross_weight_kg)
        total_vol_m3 = ctx.add(total_vol_m3, line.effective_volume_m3)
        if line.pallets_required is not None:
            total_pallets += line.pallets_required

        if max_h is not None and line.pallet_height_mm is not None and line.pallet_height_mm > max_h:
            dim_breaches.append(
                f"{line.sku_id}: altura {line.pallet_height_mm} mm > máximo puerta/línea roja {max_h} mm"
            )
        _check_parcel_line_dims(equipment, line, dim_breaches)

        piece_gross = ctx.divide(line.gross_weight_kg, Decimal(line.piece_count))
        if has_vol_kg:
            assert equipment.volumetric_divisor_cm3_per_kg is not None
            if line.piece_dims_mm is not None:
                piece_cm3 = line.piece_dims_mm.volume_cm3
            else:
                piece_cm3 = ctx.divide(
                    ctx.multiply(line.effective_volume_m3, _CUBIC_CM_PER_M3), Decimal(line.piece_count)
                )
            piece_vol_kg = ctx.divide(piece_cm3, equipment.volumetric_divisor_cm3_per_kg)
            per_piece_vol_kg = ctx.add(per_piece_vol_kg, ctx.multiply(piece_vol_kg, Decimal(line.piece_count)))
            piece_bill = _round_up_step(max(piece_gross, piece_vol_kg), equipment.weight_rounding_step_kg)
        else:
            piece_bill = _round_up_step(piece_gross, equipment.weight_rounding_step_kg)
        chargeable_total = ctx.add(chargeable_total, ctx.multiply(piece_bill, Decimal(line.piece_count)))

    if equipment.internal_dims_mm is not None and total_pallets > 0:
        fp_lines = [line.pallet_footprint_mm for line in lines if line.pallet_footprint_mm is not None]
        if fp_lines:
            max_pl = max(fp[0] for fp in fp_lines)
            max_pw = max(fp[1] for fp in fp_lines)
            fit_2d = max_orthogonal_2d_fit(
                equipment.internal_dims_mm.length_mm, equipment.internal_dims_mm.width_mm, max_pl, max_pw
            )
            if fit_2d == 0:
                dim_breaches.append(f"tarima ({max_pl}x{max_pw} mm) no cabe en piso interno")

    wm_ratio = equipment.wm_ratio_kg_per_m3 or _THOUSAND
    chargeable_wm = max(ctx.divide(total_gross, wm_ratio), total_vol_m3)
    return (
        total_gross,
        per_piece_vol_kg if has_vol_kg else None,
        chargeable_total,
        total_vol_m3,
        chargeable_wm,
        total_pallets,
        dim_breaches,
    )


def _check_parcel_line_dims(
    equipment: TransportEquipment, line: CargoLine, dim_breaches: list[str]
) -> None:
    if line.piece_dims_mm is None:
        return
    if equipment.max_dims_mm is not None:
        s_piece = sorted((line.piece_dims_mm.length_mm, line.piece_dims_mm.width_mm, line.piece_dims_mm.height_mm))
        s_cap = sorted((equipment.max_dims_mm.length_mm, equipment.max_dims_mm.width_mm, equipment.max_dims_mm.height_mm))
        if any(p > c for p, c in zip(s_piece, s_cap)):
            dim_breaches.append(f"{line.sku_id}: bulto {s_piece} mm excede cota parcel {s_cap} mm")
    if equipment.max_length_plus_girth_mm is not None:
        lpg = line.piece_dims_mm.length_plus_girth_mm
        if lpg > equipment.max_length_plus_girth_mm:
            dim_breaches.append(f"{line.sku_id}: L+girth ({lpg} mm) > tope {equipment.max_length_plus_girth_mm} mm")


def _eval_segregation(
    equipment: TransportEquipment, lines: Sequence[CargoLine]
) -> tuple[bool, int, list[str]]:
    breaches: list[str] = []
    min_seg_units = 1 if lines else 0

    haz_items = [
        HazmatItem(
            sku=line.sku_id,
            hazmat_class=line.hazmat_class,
            weight_kg=max(0.01, float(line.gross_weight_kg)),
            is_food_grade=line.is_food_grade,
        )
        for line in lines
        if line.hazmat_class is not None
    ]
    if haz_items and not equipment.hazmat_allowed:
        breaches.append(f"equipo {equipment.equipment_id} prohíbe carga HazMat")
    elif haz_items:
        # Incluir carga alimentaria sin clase hazmat si coexiste en el manifiesto
        food_items = [
            HazmatItem(sku=line.sku_id, hazmat_class="9", weight_kg=max(0.01, float(line.gross_weight_kg)), is_food_grade=True)
            for line in lines
            if line.hazmat_class is None and line.is_food_grade
        ]
        manifest = haz_items + food_items
        h_res = validate_manifest_hazmat(manifest)
        if not h_res.is_legally_feasible:
            breaches.extend(msg for _, _, msg in h_res.prohibited_conflicts)
            breaches.extend(h_res.food_poisoning_violations)
            min_seg_units = max(min_seg_units, len(partition_hazmat_shipment(manifest)))

    if lines:
        t_items = [
            ThermalCargoItem(
                sku=line.sku_id,
                thermal_class=line.thermal_class,
                target_temperature_c=line.target_temp_c if line.target_temp_c is not None else 4.0,
                max_temperature_threshold_c=line.max_temp_c if line.max_temp_c is not None else 8.0,
                weight_kg=max(0.01, float(line.gross_weight_kg)),
                base_shelf_life_days=30.0,
                absorbs_odors=line.absorbs_odors,
                emits_strong_odors=line.emits_strong_odors,
            )
            for line in lines
        ]
        reefer = ReeferEquipment(
            equipment_id=equipment.equipment_id,
            supported_thermal_classes=equipment.supported_thermal_classes,
            multi_compartment=equipment.multi_compartment,
            # Desacopla sobrepeso del chequeo térmico/olores; el peso se reporta en units_w.
            max_payload_weight_kg=max(float(equipment.max_payload_kg), sum(it.weight_kg for it in t_items) + 1.0),
        )
        t_res = validate_thermal_loading(t_items, reefer)
        if not t_res.is_compatible:
            breaches.append(t_res.verdict)
            breaches.extend(t_res.odor_contamination_violations)
            if len({it.thermal_class for it in t_items}) > 1 and not equipment.multi_compartment:
                min_seg_units = max(min_seg_units, len({it.thermal_class for it in t_items}))

    return (len(breaches) == 0), min_seg_units, breaches


def _resolve_binding_constraint(
    dim_breaches: Sequence[str],
    seg_breaches: Sequence[str],
    units_w: int,
    units_v: int,
    units_p: int,
    units_req: int,
    intermodal_cliff: bool,
) -> str:
    if dim_breaches:
        return "DOOR_APERTURE_CAP" if any("puerta" in b or "línea roja" in b or "piso" in b for b in dim_breaches) else "DIMENSIONAL_CAP"
    if seg_breaches:
        return "HAZMAT_SEGREGATION" if any("Class" in b or "HazMat" in b or "FDA" in b for b in seg_breaches) else "THERMAL_SEGREGATION"
    if units_req <= 1 and not intermodal_cliff:
        return "OK"
    if units_w >= units_v and units_w >= units_p and units_w > 1:
        return "INTERMODAL_ROAD_WEIGH_OUT" if intermodal_cliff else "WEIGH_OUT"
    if units_p >= units_v and units_p > 1:
        return "PALLET_OUT"
    if units_v > 1:
        return "CUBE_OUT"
    return "INTERMODAL_ROAD_WEIGH_OUT" if intermodal_cliff else "OK"


def evaluate_equipment_load(
    equipment: TransportEquipment,
    lines: Sequence[CargoLine],
    *,
    road_jurisdiction: str | None = None,
    tractor_chassis_tare_kg: Decimal | None = None,
) -> EquipmentLoadEvaluation:
    """Evalúa simultáneamente peso (CSC/vial), cubo, pallets, dimensiones y segregación."""
    ctx = decimal_ctx()
    (
        total_gross,
        total_vol_kg,
        chargeable_kg,
        total_m3,
        chargeable_wm,
        total_pallets,
        dim_breaches,
    ) = _eval_chargeable_and_dims(equipment, lines)

    eff_payload, road_payload, _ = intermodal_effective_payload_kg(
        equipment,
        jurisdiction_code=road_jurisdiction,
        tractor_chassis_tare_kg=tractor_chassis_tare_kg,
    )
    intermodal_cliff = (
        road_payload is not None
        and total_gross <= equipment.max_payload_kg
        and total_gross > road_payload
    )

    seg_ok, min_seg_units, seg_breaches = _eval_segregation(equipment, lines)

    eff_weight_for_units = chargeable_kg if equipment.kind == "parcel" else total_gross
    units_w = _ceil_int(eff_weight_for_units, eff_payload) if eff_payload > _ZERO else (1 if eff_weight_for_units > _ZERO else 0)
    units_v = _ceil_int(total_m3, equipment.usable_volume_m3)
    units_p = (
        _ceil_int(Decimal(total_pallets), Decimal(equipment.max_pallet_positions))
        if (equipment.max_pallet_positions is not None and total_pallets > 0)
        else 0
    )
    units_req = max(1 if lines else 0, units_w, units_v, units_p, min_seg_units)
    binding = _resolve_binding_constraint(dim_breaches, seg_breaches, units_w, units_v, units_p, units_req, intermodal_cliff)

    per_line_mass_e6 = [decimal_to_e6(line.gross_weight_kg) for line in lines]
    mass_delta_e6 = decimal_to_e6(total_gross) - sum(per_line_mass_e6)

    w_util = ctx.divide(eff_weight_for_units, eff_payload) if eff_payload > _ZERO else _ZERO
    v_util = ctx.divide(total_m3, equipment.usable_volume_m3)
    p_util = (
        ctx.divide(Decimal(total_pallets), Decimal(equipment.max_pallet_positions))
        if equipment.max_pallet_positions is not None
        else None
    )
    is_feasible = (len(dim_breaches) == 0) and seg_ok and not intermodal_cliff

    return EquipmentLoadEvaluation(
        equipment_id=equipment.equipment_id,
        is_feasible=is_feasible,
        units_required=units_req,
        binding_constraint=binding,
        total_gross_kg=total_gross,
        total_volumetric_kg=total_vol_kg,
        chargeable_weight_kg=chargeable_kg,
        total_effective_m3=total_m3,
        chargeable_wm=chargeable_wm,
        total_pallets=total_pallets,
        effective_payload_kg=eff_payload,
        csc_payload_kg=equipment.max_payload_kg,
        road_legal_payload_kg=road_payload,
        intermodal_cliff_hit=intermodal_cliff,
        weight_utilization=w_util,
        volume_utilization=v_util,
        pallet_utilization=p_util,
        segregation_feasible=seg_ok,
        dimensional_breaches=tuple(dim_breaches),
        segregation_breaches=tuple(seg_breaches),
        mass_conservation_delta_e6=mass_delta_e6,
    )


__all__ = [
    "CL_DS158_AXLES",
    "AxleLimitsKg",
    "CargoLine",
    "EquipmentKind",
    "EquipmentLoadEvaluation",
    "TransportEquipment",
    "WeightBreakTier",
    "container_20ft",
    "container_40ft",
    "container_40hc",
    "container_40hc_reefer",
    "evaluate_equipment_load",
    "intermodal_effective_payload_kg",
    "parcel_courier",
    "rate_with_deficit_weight",
    "truck_from_jurisdiction",
]
