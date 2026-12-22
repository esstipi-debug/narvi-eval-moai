"""Objeto 2 — ``StorageZone`` & ``SlotPool``: capacidad no fungible por ejes ortogonales.

Modela compatibilidad de bodega como producto cartesiano ortogonal
``(ThermalClass x HoldStatus[RELEASED|QUARANTINE] x HazmatClass)`` reutilizando
``src.logistics.temperature`` y ``src.logistics.hazmat``, restricciones estructurales
de rack (peso por posición, peso acumulado por marco vertical ``bay_max_weight_kg``,
claro libre vertical, nivel de piso ``level=0`` para HazMat con contención) y tarifa
diferenciada de *overflow* 3PL por zona.

Se alinea estructuralmente con ``warehouse/model.py`` vía ``typing.Protocol`` sin
importar ``warehouse`` desde ``src/`` (respetando la frontera del wheel).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, Protocol, runtime_checkable

from src.logistics.hazmat import (
    HazmatItem,
    normalize_hazmat_class,
    validate_manifest_hazmat,
)
from src.logistics.temperature import ThermalClass, normalize_thermal_class
from src.physical.units import decimal_ctx, decimal_to_e6, e6_to_decimal, to_decimal

HoldStatus = Literal["RELEASED", "QUARANTINE"]
_VALID_HOLD_STATUSES: tuple[HoldStatus, ...] = ("RELEASED", "QUARANTINE")
_ZERO = Decimal("0")


def _nonneg_int(value: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{label} debe ser entero >= 0, recibido {value!r}")
    return int(value)


def _pos_int(value: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{label} debe ser entero >= 1, recibido {value!r}")
    return int(value)


def _pos_dec(value: Decimal | int | float | str, label: str) -> Decimal:
    dec = to_decimal(value)
    if dec <= _ZERO:
        raise ValueError(f"{label} debe ser > 0, recibido {value!r}")
    return dec


def _normalize_hold(raw: str) -> HoldStatus:
    clean = str(raw).strip().upper()
    if clean not in _VALID_HOLD_STATUSES:
        raise ValueError(f"hold_status inválido: {raw!r} (esperado {_VALID_HOLD_STATUSES})")
    return clean  # type: ignore[return-value]


@dataclass(frozen=True)
class ZoneCompatibilityKey:
    """Celda ortogonal ``(ThermalClass x HoldStatus x Hazmat)`` no fungible."""

    thermal_class: ThermalClass
    hold_status: HoldStatus = "RELEASED"
    hazmat_only: bool = False
    allowed_hazmat_classes: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        raw_t = self.thermal_class.value if isinstance(self.thermal_class, ThermalClass) else str(self.thermal_class)
        object.__setattr__(self, "thermal_class", normalize_thermal_class(raw_t))
        object.__setattr__(self, "hold_status", _normalize_hold(self.hold_status))
        norm_hm = frozenset(normalize_hazmat_class(c) for c in self.allowed_hazmat_classes)
        object.__setattr__(self, "allowed_hazmat_classes", norm_hm)

    def accepts_demand(self, demand: SkuZoneDemand) -> bool:
        if demand.thermal_class != self.thermal_class or demand.hold_status != self.hold_status:
            return False
        if demand.hazmat_class is None:
            return not self.hazmat_only
        norm_c = normalize_hazmat_class(demand.hazmat_class)
        if self.allowed_hazmat_classes:
            return norm_c in self.allowed_hazmat_classes
        return self.hazmat_only


@dataclass(frozen=True)
class SlotPool:
    """Pool discreto de posiciones pallet y capacidad estructural de racks."""

    pool_id: str
    compatibility: ZoneCompatibilityKey
    total_pallet_positions: int
    used_pallet_positions: int
    slot_envelope_m3: Decimal
    slot_max_weight_kg: Decimal | None = None
    bay_max_weight_kg: Decimal | None = None
    levels: int = 1
    clear_slot_height_mm: Decimal | None = None
    hazmat_ground_only: bool = True
    ground_positions_total: int | None = None
    ground_positions_used: int = 0
    lane_depth: int = 1
    rack_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.pool_id, str) or not self.pool_id.strip():
            raise ValueError(f"pool_id inválido: {self.pool_id!r}")
        object.__setattr__(self, "total_pallet_positions", _nonneg_int(self.total_pallet_positions, "total_pallet_positions"))
        object.__setattr__(self, "used_pallet_positions", _nonneg_int(self.used_pallet_positions, "used_pallet_positions"))
        object.__setattr__(self, "slot_envelope_m3", _pos_dec(self.slot_envelope_m3, "slot_envelope_m3"))
        object.__setattr__(self, "levels", _pos_int(self.levels, "levels"))
        object.__setattr__(self, "lane_depth", _pos_int(self.lane_depth, "lane_depth"))
        object.__setattr__(self, "ground_positions_used", _nonneg_int(self.ground_positions_used, "ground_positions_used"))
        if self.slot_max_weight_kg is not None:
            object.__setattr__(self, "slot_max_weight_kg", _pos_dec(self.slot_max_weight_kg, "slot_max_weight_kg"))
        if self.bay_max_weight_kg is not None:
            object.__setattr__(self, "bay_max_weight_kg", _pos_dec(self.bay_max_weight_kg, "bay_max_weight_kg"))
        if self.clear_slot_height_mm is not None:
            object.__setattr__(self, "clear_slot_height_mm", _pos_dec(self.clear_slot_height_mm, "clear_slot_height_mm"))
        if self.ground_positions_total is not None:
            object.__setattr__(self, "ground_positions_total", _nonneg_int(self.ground_positions_total, "ground_positions_total"))

    @property
    def free_positions(self) -> int:
        return max(0, self.total_pallet_positions - self.used_pallet_positions)

    @property
    def free_ground_positions(self) -> int | None:
        if self.ground_positions_total is None:
            return None
        return max(0, self.ground_positions_total - self.ground_positions_used)


@dataclass(frozen=True)
class StorageZone:
    """Zona física no fungible de bodega compuesta por uno o más ``SlotPool``."""

    location_id: str
    zone_id: str
    compatibility: ZoneCompatibilityKey
    pools: tuple[SlotPool, ...]
    existing_hazmat_classes: tuple[str, ...] = ()
    overflow_3pl_cost_pallet_day_e6: int | None = None
    overflow_3pl_cost_m3_day_e6: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.location_id, str) or not self.location_id.strip():
            raise ValueError(f"location_id inválido: {self.location_id!r}")
        if not isinstance(self.zone_id, str) or not self.zone_id.strip():
            raise ValueError(f"zone_id inválido: {self.zone_id!r}")
        for pool in self.pools:
            if pool.compatibility != self.compatibility:
                raise ValueError(
                    f"pool {pool.pool_id} tiene compatibilidad {pool.compatibility} != zona {self.compatibility}"
                )
        norm_existing = tuple(normalize_hazmat_class(c) for c in self.existing_hazmat_classes)
        object.__setattr__(self, "existing_hazmat_classes", norm_existing)

    @property
    def total_positions(self) -> int:
        return sum(p.total_pallet_positions for p in self.pools)

    @property
    def used_positions(self) -> int:
        return sum(p.used_pallet_positions for p in self.pools)

    @property
    def free_positions(self) -> int:
        return sum(p.free_positions for p in self.pools)

    @property
    def free_ground_positions(self) -> int | None:
        vals = [p.free_ground_positions for p in self.pools if p.free_ground_positions is not None]
        return sum(vals) if vals else None

    @property
    def min_slot_max_weight_kg(self) -> Decimal | None:
        vals = [p.slot_max_weight_kg for p in self.pools if p.slot_max_weight_kg is not None]
        return min(vals) if vals else None

    @property
    def min_bay_max_weight_kg(self) -> Decimal | None:
        vals = [p.bay_max_weight_kg for p in self.pools if p.bay_max_weight_kg is not None]
        return min(vals) if vals else None

    @property
    def min_clear_slot_height_mm(self) -> Decimal | None:
        vals = [p.clear_slot_height_mm for p in self.pools if p.clear_slot_height_mm is not None]
        return min(vals) if vals else None


@dataclass(frozen=True)
class SkuZoneDemand:
    """Demanda física discreta de un SKU hacia una celda ortogonal de bodega."""

    sku_id: str
    thermal_class: ThermalClass
    hold_status: HoldStatus = "RELEASED"
    hazmat_class: str | None = None
    is_food_grade: bool = False
    pallets_required: int = 0
    max_single_pallet_gross_kg: Decimal | None = None
    pallet_height_mm: Decimal | None = None
    occupied_volume_m3: Decimal = _ZERO
    honeycombing_wasted_m3: Decimal = _ZERO
    gross_mass_kg: Decimal = _ZERO
    requires_ground_containment: bool = False

    def __post_init__(self) -> None:
        raw_t = self.thermal_class.value if isinstance(self.thermal_class, ThermalClass) else str(self.thermal_class)
        object.__setattr__(self, "thermal_class", normalize_thermal_class(raw_t))
        object.__setattr__(self, "hold_status", _normalize_hold(self.hold_status))
        if self.hazmat_class is not None:
            object.__setattr__(self, "hazmat_class", normalize_hazmat_class(self.hazmat_class))
        object.__setattr__(self, "pallets_required", _nonneg_int(self.pallets_required, "pallets_required"))


@dataclass(frozen=True)
class ZoneBreach:
    """Incumplimiento físico o normativo concreto en una zona."""

    zone_id: str
    sku_id: str
    code: str
    detail: str


@dataclass(frozen=True)
class ZoneCapacityEvaluation:
    """Resultado consolidado y conservado de capacidad multi-zona."""

    is_feasible: bool
    overflow_covered_by_3pl: bool
    breaches: tuple[ZoneBreach, ...]
    overflow_pallets_by_zone: dict[str, int]
    overflow_3pl_fee_e6: int | None
    missing_zone_3pl_rate: bool
    structural_weight_checked: bool
    total_added_pallets: int
    total_occupied_m3: Decimal
    total_honeycombing_m3: Decimal
    total_gross_mass_kg: Decimal
    pallet_conservation_delta: int
    volume_conservation_delta_e6: int
    mass_conservation_delta_e6: int


def _match_zone_for_demand(zones: Sequence[StorageZone], demand: SkuZoneDemand) -> StorageZone | None:
    for zone in zones:
        if zone.compatibility.accepts_demand(demand):
            return zone
    return None


def _check_zone_hazmat(zone: StorageZone, demands: Sequence[SkuZoneDemand]) -> list[ZoneBreach]:
    items: list[HazmatItem] = [
        HazmatItem(sku=f"EXISTING-{i}", hazmat_class=cls_code, weight_kg=1.0)
        for i, cls_code in enumerate(zone.existing_hazmat_classes)
    ]
    for d in demands:
        if d.hazmat_class is not None:
            items.append(
                HazmatItem(
                    sku=d.sku_id,
                    hazmat_class=d.hazmat_class,
                    weight_kg=max(0.01, float(d.gross_mass_kg)),
                    is_food_grade=d.is_food_grade,
                )
            )
    if items and any(d.is_food_grade and d.hazmat_class is None for d in demands):
        items.append(HazmatItem(sku="FOOD-LOAD", hazmat_class="9", weight_kg=1.0, is_food_grade=True))

    if not items:
        return []
    res = validate_manifest_hazmat(items)
    if res.is_legally_feasible:
        return []
    breaches: list[ZoneBreach] = []
    for a, b, reason in res.prohibited_conflicts:
        breaches.append(ZoneBreach(zone.zone_id, f"{a}+{b}", "HAZMAT_ZONE_SEGREGATION", reason))
    for msg in res.food_poisoning_violations:
        breaches.append(ZoneBreach(zone.zone_id, "FOOD", "HAZMAT_FOOD_CONTAMINATION", msg))
    return breaches


def _check_zone_structural(zone: StorageZone, demands: Sequence[SkuZoneDemand]) -> tuple[list[ZoneBreach], bool]:
    breaches: list[ZoneBreach] = []
    slot_cap = zone.min_slot_max_weight_kg
    bay_cap = zone.min_bay_max_weight_kg
    clear_h = zone.min_clear_slot_height_mm
    checked = slot_cap is not None

    max_levels = max((p.levels for p in zone.pools), default=1)
    ground_needed = sum(
        d.pallets_required
        for d in demands
        if (d.requires_ground_containment or d.hazmat_class is not None) and any(p.hazmat_ground_only for p in zone.pools)
    )
    free_ground = zone.free_ground_positions
    if ground_needed > 0 and free_ground is not None and ground_needed > free_ground:
        breaches.append(
            ZoneBreach(
                zone.zone_id,
                ",".join(d.sku_id for d in demands if d.hazmat_class is not None or d.requires_ground_containment),
                "HAZMAT_GROUND_LEVEL_REQUIRED",
                f"requiere {ground_needed} posiciones en nivel 0 (piso) y solo hay {free_ground} libres",
            )
        )

    for d in demands:
        if d.pallets_required <= 0:
            continue
        if slot_cap is not None and d.max_single_pallet_gross_kg is not None and d.max_single_pallet_gross_kg > slot_cap:
            breaches.append(
                ZoneBreach(
                    zone.zone_id,
                    d.sku_id,
                    "SLOT_WEIGHT_EXCEEDED",
                    f"peso pallet {d.max_single_pallet_gross_kg} kg > límite viga/posición {slot_cap} kg",
                )
            )
        if bay_cap is not None and d.max_single_pallet_gross_kg is not None:
            bay_load = decimal_ctx().multiply(d.max_single_pallet_gross_kg, Decimal(max_levels))
            if bay_load > bay_cap:
                breaches.append(
                    ZoneBreach(
                        zone.zone_id,
                        d.sku_id,
                        "BAY_FRAME_WEIGHT_EXCEEDED",
                        f"carga vertical acumulada ({bay_load} kg en {max_levels} niveles) > marco {bay_cap} kg",
                    )
                )
        if clear_h is not None and d.pallet_height_mm is not None and d.pallet_height_mm > clear_h:
            breaches.append(
                ZoneBreach(
                    zone.zone_id,
                    d.sku_id,
                    "SLOT_CLEAR_HEIGHT_EXCEEDED",
                    f"altura pallet {d.pallet_height_mm} mm > claro libre nivel {clear_h} mm",
                )
            )
    return breaches, checked


def _compute_zone_overflow_fee(
    zone: StorageZone,
    overflow_pallets: int,
    zone_demands: Sequence[SkuZoneDemand],
    overflow_days: Decimal,
) -> int | None:
    ctx = decimal_ctx()
    if overflow_pallets <= 0:
        return 0
    if zone.overflow_3pl_cost_pallet_day_e6 is not None:
        daily = e6_to_decimal(zone.overflow_3pl_cost_pallet_day_e6)
        return decimal_to_e6(ctx.multiply(ctx.multiply(Decimal(overflow_pallets), overflow_days), daily))
    if zone.overflow_3pl_cost_m3_day_e6 is not None:
        total_pallets = sum(d.pallets_required for d in zone_demands)
        total_vol = sum((d.occupied_volume_m3 for d in zone_demands), _ZERO)
        if total_pallets > 0 and total_vol > _ZERO:
            avg_m3_per_pallet = ctx.divide(total_vol, Decimal(total_pallets))
            ov_vol = ctx.multiply(Decimal(overflow_pallets), avg_m3_per_pallet)
            daily = e6_to_decimal(zone.overflow_3pl_cost_m3_day_e6)
            return decimal_to_e6(ctx.multiply(ctx.multiply(ov_vol, overflow_days), daily))
    return None


def evaluate_zone_capacity(
    zones: Sequence[StorageZone],
    demands: Sequence[SkuZoneDemand],
    *,
    allow_3pl_overflow: bool = False,
    overflow_days: Decimal = Decimal("30"),
) -> ZoneCapacityEvaluation:
    """Evalúa capacidad discreta por zona ortogonal sin fungibilidad entre zonas."""
    ctx = decimal_ctx()
    breaches: list[ZoneBreach] = []
    demands_by_zone: dict[str, list[SkuZoneDemand]] = {}
    zone_by_id = {z.zone_id: z for z in zones}

    for d in demands:
        matched = _match_zone_for_demand(zones, d)
        if matched is None:
            breaches.append(
                ZoneBreach(
                    "NONE",
                    d.sku_id,
                    "MISSING_COMPATIBLE_ZONE",
                    f"sin zona compatible para ({d.thermal_class.value}, {d.hold_status}, hazmat={d.hazmat_class})",
                )
            )
        else:
            demands_by_zone.setdefault(matched.zone_id, []).append(d)

    overflow_pallets_by_zone: dict[str, int] = {}
    structural_checked = bool(demands)
    total_fee_e6 = 0
    missing_3pl_rate = False
    zone_pallets_sum = 0

    for zid, z_demands in demands_by_zone.items():
        zone = zone_by_id[zid]
        breaches.extend(_check_zone_hazmat(zone, z_demands))
        s_breaches, s_checked = _check_zone_structural(zone, z_demands)
        breaches.extend(s_breaches)
        structural_checked = structural_checked and s_checked

        req_pallets = sum(d.pallets_required for d in z_demands)
        zone_pallets_sum += req_pallets
        ov_pallets = max(0, req_pallets - zone.free_positions)
        if ov_pallets > 0:
            overflow_pallets_by_zone[zid] = ov_pallets
            fee = _compute_zone_overflow_fee(zone, ov_pallets, z_demands, overflow_days)
            if fee is None:
                missing_3pl_rate = True
            else:
                total_fee_e6 += fee

    total_added_pallets = sum(d.pallets_required for d in demands)
    # Si hubo demandas sin zona compatible, no pasan al sumatorio por zona; la conservación compara solo asignadas + no asignadas
    unmatched_pallets = sum(d.pallets_required for d in demands if _match_zone_for_demand(zones, d) is None)
    pallet_delta = total_added_pallets - (zone_pallets_sum + unmatched_pallets)

    per_sku_vol_e6 = [decimal_to_e6(d.occupied_volume_m3) for d in demands]
    total_vol = sum((d.occupied_volume_m3 for d in demands), _ZERO)
    vol_delta_e6 = decimal_to_e6(total_vol) - sum(per_sku_vol_e6)

    per_sku_mass_e6 = [decimal_to_e6(d.gross_mass_kg) for d in demands]
    total_mass = sum((d.gross_mass_kg for d in demands), _ZERO)
    mass_delta_e6 = decimal_to_e6(total_mass) - sum(per_sku_mass_e6)

    total_honey = sum((d.honeycombing_wasted_m3 for d in demands), _ZERO)
    if overflow_pallets_by_zone and (not allow_3pl_overflow or missing_3pl_rate):
        for zid, ov_p in overflow_pallets_by_zone.items():
            breaches.append(
                ZoneBreach(
                    zid,
                    ",".join(d.sku_id for d in demands_by_zone[zid]),
                    "ZONE_PALLET_OVERFLOW",
                    f"desborde de {ov_p} posiciones pallet en zona {zid} (3PL={'sin tarifa' if missing_3pl_rate else 'no autorizado'})",
                )
            )

    ov_covered = bool(overflow_pallets_by_zone) and allow_3pl_overflow and not missing_3pl_rate and len(breaches) == 0
    return ZoneCapacityEvaluation(
        is_feasible=(len(breaches) == 0),
        overflow_covered_by_3pl=ov_covered,
        breaches=tuple(breaches),
        overflow_pallets_by_zone=overflow_pallets_by_zone,
        overflow_3pl_fee_e6=None if (missing_3pl_rate or not overflow_pallets_by_zone) else total_fee_e6,
        missing_zone_3pl_rate=missing_3pl_rate,
        structural_weight_checked=structural_checked,
        total_added_pallets=total_added_pallets,
        total_occupied_m3=ctx.add(_ZERO, total_vol),
        total_honeycombing_m3=total_honey,
        total_gross_mass_kg=total_mass,
        pallet_conservation_delta=pallet_delta,
        volume_conservation_delta_e6=vol_delta_e6,
        mass_conservation_delta_e6=mass_delta_e6,
    )


# ── Puente estructural con warehouse/model.py (0 import de warehouse/) ───────


@runtime_checkable
class BuildingLike(Protocol):
    height_m: float
    levels: int


@runtime_checkable
class RackLike(Protocol):
    id: str
    width_m: float
    depth_m: float
    bays: int
    levels: int


@runtime_checkable
class SlotLike(Protocol):
    rack_id: str
    bay: int
    level: int
    capacity_units: float


@runtime_checkable
class LayoutLike(Protocol):
    building: BuildingLike
    racks: Sequence[RackLike]
    slots: Sequence[SlotLike]


def _slot_key(slot: SlotLike, rack: RackLike | None) -> tuple[ThermalClass, HoldStatus, bool]:
    raw_z = str(getattr(slot, "zone_kind", getattr(rack, "zone_kind", "DRY"))).strip().upper()
    raw_h = str(getattr(slot, "hold_status", getattr(rack, "hold_status", "RELEASED"))).strip().upper()
    haz_only = raw_z == "HAZMAT"
    t_cls = ThermalClass.DRY if raw_z in ("HAZMAT", "QUARANTINE") else normalize_thermal_class(raw_z)
    h_stat: HoldStatus = "QUARANTINE" if (raw_z == "QUARANTINE" or raw_h == "QUARANTINE") else "RELEASED"
    return t_cls, h_stat, haz_only


def _build_zone_from_slots(
    location_id: str,
    t_cls: ThermalClass,
    h_stat: HoldStatus,
    haz_only: bool,
    slots: Sequence[SlotLike],
    racks_by_id: Mapping[str, RackLike],
    b_height_mm: Decimal,
    used_pos: int,
    rate_e6: int | None,
    forklift_clearance_mm: Decimal,
) -> StorageZone:
    ctx = decimal_ctx()
    compat = ZoneCompatibilityKey(thermal_class=t_cls, hold_status=h_stat, hazmat_only=haz_only)
    rack_ids = tuple(sorted({s.rack_id for s in slots}))
    total_pos = sum(int(getattr(s, "capacity_pallets", 1)) for s in slots)
    ground_pos = sum(int(getattr(s, "capacity_pallets", 1)) for s in slots if s.level == 0)

    ref_rack = racks_by_id[rack_ids[0]] if rack_ids and rack_ids[0] in racks_by_id else None
    clear_h: Decimal | None = None
    slot_m3 = Decimal("1.5")
    bay_w_kg: Decimal | None = None
    if ref_rack is not None:
        level_pitch_mm = ctx.divide(b_height_mm, Decimal(max(1, ref_rack.levels)))
        beam_mm = to_decimal(getattr(ref_rack, "beam_thickness_mm", 120.0))
        cand_h = ctx.subtract(ctx.subtract(level_pitch_mm, beam_mm), forklift_clearance_mm)
        clear_h = cand_h if cand_h > _ZERO else level_pitch_mm
        bay_len_m = ctx.divide(to_decimal(ref_rack.depth_m), Decimal(max(1, ref_rack.bays)))
        slot_m3 = ctx.multiply(
            ctx.multiply(to_decimal(ref_rack.width_m), bay_len_m),
            ctx.divide(clear_h, Decimal("1000")),
        )
        raw_bay_w = getattr(ref_rack, "bay_max_weight_kg", None)
        if raw_bay_w is not None:
            bay_w_kg = to_decimal(raw_bay_w)

    slot_weights = [
        to_decimal(w)
        for s in slots
        if (w := getattr(s, "max_weight_kg", getattr(racks_by_id.get(s.rack_id), "max_weight_kg_per_slot", None))) is not None
    ]
    pool = SlotPool(
        pool_id=f"{location_id}:{t_cls.value}:{h_stat}{':HM' if haz_only else ''}",
        compatibility=compat,
        total_pallet_positions=total_pos,
        used_pallet_positions=min(total_pos, used_pos),
        slot_envelope_m3=slot_m3,
        slot_max_weight_kg=min(slot_weights) if slot_weights else None,
        bay_max_weight_kg=bay_w_kg,
        levels=max((s.level + 1 for s in slots), default=1),
        clear_slot_height_mm=clear_h,
        hazmat_ground_only=haz_only,
        ground_positions_total=ground_pos,
        rack_ids=rack_ids,
    )
    return StorageZone(
        location_id=location_id,
        zone_id=f"{t_cls.value}_{h_stat}{'_HAZMAT' if haz_only else ''}",
        compatibility=compat,
        pools=(pool,),
        overflow_3pl_cost_pallet_day_e6=rate_e6,
    )


def slot_pools_from_layout(
    layout: LayoutLike,
    *,
    location_id: str = "WH-1",
    used_by_zone: Mapping[tuple[ThermalClass, HoldStatus], int] | None = None,
    overflow_rates_pallet_e6: Mapping[tuple[ThermalClass, HoldStatus], int] | None = None,
    forklift_clearance_mm: Decimal = Decimal("150"),
) -> tuple[StorageZone, ...]:
    """Proyecta un ``warehouse.model.Layout`` a zonas físicas ``StorageZone`` sin importar ``warehouse``."""
    ctx = decimal_ctx()
    racks_by_id = {r.id: r for r in layout.racks}
    grouped: dict[tuple[ThermalClass, HoldStatus, bool], list[SlotLike]] = {}
    for slot in layout.slots:
        key = _slot_key(slot, racks_by_id.get(slot.rack_id))
        grouped.setdefault(key, []).append(slot)

    used_map = dict(used_by_zone or {})
    rates_map = dict(overflow_rates_pallet_e6 or {})
    b_height_mm = ctx.multiply(to_decimal(layout.building.height_m), Decimal("1000"))
    return tuple(
        _build_zone_from_slots(
            location_id,
            t_cls,
            h_stat,
            haz_only,
            slots,
            racks_by_id,
            b_height_mm,
            int(used_map.get((t_cls, h_stat), 0)),
            rates_map.get((t_cls, h_stat)),
            forklift_clearance_mm,
        )
        for (t_cls, h_stat, haz_only), slots in sorted(
            grouped.items(), key=lambda kv: (kv[0][0].value, kv[0][1], kv[0][2])
        )
    )


__all__ = [
    "BuildingLike",
    "HoldStatus",
    "LayoutLike",
    "RackLike",
    "SkuZoneDemand",
    "SlotLike",
    "SlotPool",
    "StorageZone",
    "ZoneBreach",
    "ZoneCapacityEvaluation",
    "ZoneCompatibilityKey",
    "evaluate_zone_capacity",
    "slot_pools_from_layout",
]
