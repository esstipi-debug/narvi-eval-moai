r"""Estado Operativo Canónico (`CanonicalWorldState`): patrón `AoS <-> SoA` con máscaras `has_*`.

Generaliza el diseño columnar con máscaras booleanas explícitas a los 5 dominios
físicos y contables del Tronco Operativo Canónico:
  1. `SkuStateView` (inventario libro/físico, demanda, costos `*_e6`, caducidad, sesgo S4)
  2. `SupplierContractView` (precios acordados `*_e6`, MOQ, múltiplo, DPO, lead time medido, Kraljic)
  3. `WarehouseSpaceView` (volumen unitario $m^3$, usado, disponible, tarifa *overflow* 3PL `*_e6`)
  4. `DockFlowView` (tasa de llegada $\lambda$, $p_e$, servicio $h$, dotación $n$, presión $B$, $W_q$)
  5. `CashCalendarView` (desembolsos comprometidos y tope de caja semanal `*_e6`, presupuesto, WACC)

Regla invariante: `ABSENT` jamás colapsa a `0.0`. Todo acceso verifica primero la
máscara booleana `has_*` y devuelve `None` si el dato no fue suministrado.

Incluye cargadores Nivel 0 (`load_level0_from_csvs`, `load_level0_from_rows`) con
degradación honesta desde 2 CSVs (`ventas.csv` + `stock.csv`) hasta N dominios.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, Mapping, Sequence

import numpy as np

from src.hats import HatConfig
from src.org_friction import ControlPoint
from src.physical.comex import CustomsClock, ImportShipment
from src.physical.packaging import PackagingSpec
from src.physical.storage_zone import StorageZone
from src.physical.transport import TransportEquipment
from src.sop_engine.cash_plan import TERMS_STATED, parse_payment_terms
from src.supplier_scorecard import LEAD_TIME_MEASURED, score_supplier
from src.trunk.types import (
    EvidenceChip,
    decimal_ctx,
    decimal_to_e6,
    to_decimal,
)

IncentiveScheme = Literal["ppv_only", "tco_aligned", "unknown"]
KraljicQuadrant = Literal["strategic", "bottleneck", "leverage", "non_critical"]


# ── Helpers SoA seguros (ABSENT nunca colapsa a 0.0) ─────────────────────────


def _build_float_soa(values: Sequence[float | Decimal | int | None]) -> tuple[np.ndarray, np.ndarray]:
    n = len(values)
    data = np.full(n, np.nan, dtype=np.float64)
    mask = np.zeros(n, dtype=bool)
    for i, val in enumerate(values):
        if val is None:
            continue
        fval = float(val)
        if not math.isfinite(fval):
            raise ValueError(f"valor flotante no finito en posición {i}: {val!r}")
        data[i] = fval
        mask[i] = True
    return data, mask


def _build_int_soa(values: Sequence[int | None]) -> tuple[np.ndarray, np.ndarray]:
    n = len(values)
    data = np.empty(n, dtype=object)
    mask = np.zeros(n, dtype=bool)
    for i, val in enumerate(values):
        if val is None:
            data[i] = None
            continue
        if isinstance(val, bool) or not isinstance(val, int):
            raise TypeError(f"valor entero exacto requerido en posición {i}, recibido {val!r}")
        data[i] = int(val)
        mask[i] = True
    return data, mask


def _validate_soa_pair(
    name: str,
    expected_len: int,
    data: np.ndarray,
    mask: np.ndarray,
    *,
    is_float: bool,
) -> None:
    if len(data) != expected_len or len(mask) != expected_len:
        raise ValueError(
            f"{name}: largo inconsistente data={len(data)}, mask={len(mask)}, esperado={expected_len}"
        )
    if mask.dtype != bool:
        raise TypeError(f"{name}: máscara debe ser dtype=bool, recibido {mask.dtype}")
    for i in range(expected_len):
        if bool(mask[i]):
            val = data[i]
            if val is None:
                raise ValueError(f"{name}[{i}]: has_* es True pero el valor es None")
            if is_float and not math.isfinite(float(val)):
                raise ValueError(f"{name}[{i}]: has_* es True pero el valor no es finito ({val!r})")
            if not is_float and (isinstance(val, bool) or not isinstance(val, (int, np.integer))):
                raise TypeError(f"{name}[{i}]: has_* es True pero el valor no es int ({val!r})")


def _read_float_dec(data: np.ndarray, mask: np.ndarray, idx: int) -> Decimal | None:
    if not bool(mask[idx]):
        return None
    val = data[idx]
    if val is None:
        return None
    fval = float(val)
    if not math.isfinite(fval):
        return None
    return to_decimal(fval)


def _read_int(data: np.ndarray, mask: np.ndarray, idx: int) -> int | None:
    if not bool(mask[idx]):
        return None
    val = data[idx]
    if val is None:
        return None
    return int(val)


def _serialize_soa_float(data: np.ndarray, mask: np.ndarray) -> list[str | None]:
    out: list[str | None] = []
    for i in range(len(mask)):
        dec = _read_float_dec(data, mask, i)
        out.append(None if dec is None else str(dec.normalize()))
    return out


def _serialize_soa_int(data: np.ndarray, mask: np.ndarray) -> list[int | None]:
    return [_read_int(data, mask, i) for i in range(len(mask))]


# ── Registros AoS de entrada/salida ──────────────────────────────────────────


@dataclass(frozen=True)
class SkuRecord:
    """Registro AoS de un SKU para construir o proyectar `SkuStateView`."""

    sku_id: str
    book_on_hand: float | Decimal | None = None
    on_order: float | Decimal | None = None
    daily_demand: float | Decimal | None = None
    demand_std_daily: float | Decimal | None = None
    reorder_point: float | Decimal | None = None
    days_since_last_sale: float | Decimal | None = None
    unit_cost_e6: int | None = None
    list_price_e6: int | None = None
    shelf_life_days: float | Decimal | None = None
    is_perishable: bool | None = None  # None -> True si shelf_life_days is not None, si no False
    channel_gating_pct: float | Decimal = 0.0
    physical_count_qty: float | Decimal | None = None
    ira_rate: float | Decimal | None = None
    book_bias_pct: float | Decimal | None = None
    s4_unresolved_phantom: bool | None = None
    unexplained_shrinkage_rate: float | Decimal | None = None
    observed_defect_rate: float | Decimal | None = None


@dataclass(frozen=True)
class SupplierContractRecord:
    """Registro AoS de contrato y desempeño medido de proveedor por SKU."""

    sku_id: str
    supplier_id: str
    agreed_price_e6: int | None = None
    moq: float | Decimal | None = None
    order_multiple: float | Decimal | None = None
    dpo_days: int | None = None
    payment_terms_source: str | None = None  # "stated" | "assumed_default" | None
    lead_time_measured_mean: float | Decimal | None = None
    lead_time_std: float | Decimal | None = None
    lead_time_p90: float | Decimal | None = None
    lead_time_declared: float | Decimal | None = None
    kraljic_quadrant: str | None = None
    capacity_units: float | Decimal | None = None
    qualified_alternates: int | None = None
    switching_cost_e6: int | None = None


@dataclass(frozen=True)
class WarehouseSpaceRecord:
    """Registro AoS de capacidad cúbica ($m^3$) de una bodega."""

    location_id: str
    used_volume_m3: float | Decimal | None = None
    available_volume_m3: float | Decimal | None = None
    overflow_3pl_cost_m3_day_e6: int | None = None


@dataclass(frozen=True)
class DockFlowRecord:
    """Registro AoS de flujo de recepción y colas de muelle por ubicación."""

    location_id: str
    arrival_rate_lambda: float | Decimal | None = None
    exception_prob_pe: float | Decimal | None = None
    service_rate_h: float | Decimal | None = None
    staff_n: int | None = None
    bypass_pressure_b: float | Decimal | None = None
    queue_wait_wq: float | Decimal | None = None
    cv_arrival: float | Decimal | None = None
    cv_service: float | Decimal | None = None
    max_wait_limit_hours: float | Decimal | None = None
    demurrage_cost_per_hour_e6: int | None = None


@dataclass(frozen=True)
class CashWeekRecord:
    """Registro AoS de caja comprometida y tope semanal (`*_e6`)."""

    week_index: int
    committed_outflow_week_e6: int | None = None
    cash_cap_week_e6: int | None = None


@dataclass(frozen=True)
class GovernanceRecord:
    """Perfil de gobernanza, umbrales de objeción e incentivos (`L7`)."""

    hat_thresholds: dict[str, float | None] | None = None
    incentive_scheme: IncentiveScheme | None = None
    control_points: tuple[ControlPoint, ...] = ()
    hat_config: HatConfig | None = None
    approval_required_threshold_e6: int | None = None
    participants_include_horizontal_competitors: bool = False
    has_hat_thresholds: bool | None = None
    has_incentive_scheme: bool | None = None

    @property
    def hat_thresholds_present(self) -> bool:
        if self.has_hat_thresholds is not None:
            return bool(self.has_hat_thresholds)
        return self.hat_thresholds is not None and len(self.hat_thresholds) > 0

    @property
    def incentive_scheme_present(self) -> bool:
        if self.has_incentive_scheme is not None:
            return bool(self.has_incentive_scheme)
        return self.incentive_scheme is not None


# ── Las 5 Vistas Columnares SoA con Máscaras Explícitas `has_*` ──────────────


@dataclass(frozen=True)
class SkuStateView:
    """Vista SoA #1: estado de SKU con máscaras booleanas explícitas `has_*`."""

    sku_ids: tuple[str, ...]
    book_on_hand: np.ndarray
    has_book_on_hand: np.ndarray
    on_order: np.ndarray
    has_on_order: np.ndarray
    daily_demand: np.ndarray
    has_daily_demand: np.ndarray
    demand_std_daily: np.ndarray
    has_demand_std_daily: np.ndarray
    reorder_point: np.ndarray
    has_reorder_point: np.ndarray
    days_since_last_sale: np.ndarray
    has_days_since_last_sale: np.ndarray
    unit_cost_e6: np.ndarray
    has_unit_cost: np.ndarray
    list_price_e6: np.ndarray
    has_list_price: np.ndarray
    shelf_life_days: np.ndarray
    has_shelf_life: np.ndarray
    is_perishable: np.ndarray
    channel_gating_pct: np.ndarray
    physical_count_qty: np.ndarray
    has_cycle_count: np.ndarray
    ira_rate: np.ndarray
    has_ira_rate: np.ndarray
    book_bias_pct: np.ndarray
    has_book_bias: np.ndarray
    s4_unresolved_phantom: np.ndarray
    has_s4_audit: np.ndarray
    unexplained_shrinkage_rate: np.ndarray
    has_shrinkage: np.ndarray
    observed_defect_rate: np.ndarray
    has_defect_rate: np.ndarray

    def __post_init__(self) -> None:
        n = len(self.sku_ids)
        if len(set(self.sku_ids)) != n:
            raise ValueError(f"sku_ids contiene duplicados: {self.sku_ids!r}")
        float_pairs = (
            ("book_on_hand", self.book_on_hand, self.has_book_on_hand),
            ("on_order", self.on_order, self.has_on_order),
            ("daily_demand", self.daily_demand, self.has_daily_demand),
            ("demand_std_daily", self.demand_std_daily, self.has_demand_std_daily),
            ("reorder_point", self.reorder_point, self.has_reorder_point),
            ("days_since_last_sale", self.days_since_last_sale, self.has_days_since_last_sale),
            ("shelf_life_days", self.shelf_life_days, self.has_shelf_life),
            ("physical_count_qty", self.physical_count_qty, self.has_cycle_count),
            ("ira_rate", self.ira_rate, self.has_ira_rate),
            ("book_bias_pct", self.book_bias_pct, self.has_book_bias),
            ("unexplained_shrinkage_rate", self.unexplained_shrinkage_rate, self.has_shrinkage),
            ("observed_defect_rate", self.observed_defect_rate, self.has_defect_rate),
        )
        for name, data, mask in float_pairs:
            _validate_soa_pair(f"SkuStateView.{name}", n, data, mask, is_float=True)
        _validate_soa_pair("SkuStateView.unit_cost_e6", n, self.unit_cost_e6, self.has_unit_cost, is_float=False)
        _validate_soa_pair("SkuStateView.list_price_e6", n, self.list_price_e6, self.has_list_price, is_float=False)
        if len(self.is_perishable) != n or self.is_perishable.dtype != bool:
            raise ValueError("SkuStateView.is_perishable debe ser bool de largo len(sku_ids)")
        if len(self.channel_gating_pct) != n:
            raise ValueError("SkuStateView.channel_gating_pct largo inconsistente")
        if len(self.s4_unresolved_phantom) != n or len(self.has_s4_audit) != n:
            raise ValueError("SkuStateView.s4_unresolved_phantom / has_s4_audit largo inconsistente")

    @classmethod
    def from_records(cls, records: Sequence[SkuRecord]) -> "SkuStateView":
        sku_ids = tuple(r.sku_id for r in records)
        book_on_hand, has_book_on_hand = _build_float_soa([r.book_on_hand for r in records])
        on_order, has_on_order = _build_float_soa([r.on_order for r in records])
        daily_demand, has_daily_demand = _build_float_soa([r.daily_demand for r in records])
        demand_std_daily, has_demand_std_daily = _build_float_soa([r.demand_std_daily for r in records])
        reorder_point, has_reorder_point = _build_float_soa([r.reorder_point for r in records])
        days_since_last_sale, has_days_since_last_sale = _build_float_soa(
            [r.days_since_last_sale for r in records]
        )
        unit_cost_e6, has_unit_cost = _build_int_soa([r.unit_cost_e6 for r in records])
        list_price_e6, has_list_price = _build_int_soa([r.list_price_e6 for r in records])
        shelf_life_days, has_shelf_life = _build_float_soa([r.shelf_life_days for r in records])
        is_perishable = np.array(
            [
                (r.shelf_life_days is not None) if r.is_perishable is None else bool(r.is_perishable)
                for r in records
            ],
            dtype=bool,
        )
        channel_gating_pct = np.array([float(r.channel_gating_pct) for r in records], dtype=np.float64)
        physical_count_qty, has_cycle_count = _build_float_soa([r.physical_count_qty for r in records])
        ira_rate, has_ira_rate = _build_float_soa([r.ira_rate for r in records])
        book_bias_pct, has_book_bias = _build_float_soa([r.book_bias_pct for r in records])
        s4_unresolved_phantom = np.array(
            [bool(r.s4_unresolved_phantom) for r in records], dtype=bool
        )
        has_s4_audit = np.array([r.s4_unresolved_phantom is not None for r in records], dtype=bool)
        unexplained_shrinkage_rate, has_shrinkage = _build_float_soa(
            [r.unexplained_shrinkage_rate for r in records]
        )
        observed_defect_rate, has_defect_rate = _build_float_soa(
            [r.observed_defect_rate for r in records]
        )
        return cls(
            sku_ids=sku_ids,
            book_on_hand=book_on_hand,
            has_book_on_hand=has_book_on_hand,
            on_order=on_order,
            has_on_order=has_on_order,
            daily_demand=daily_demand,
            has_daily_demand=has_daily_demand,
            demand_std_daily=demand_std_daily,
            has_demand_std_daily=has_demand_std_daily,
            reorder_point=reorder_point,
            has_reorder_point=has_reorder_point,
            days_since_last_sale=days_since_last_sale,
            has_days_since_last_sale=has_days_since_last_sale,
            unit_cost_e6=unit_cost_e6,
            has_unit_cost=has_unit_cost,
            list_price_e6=list_price_e6,
            has_list_price=has_list_price,
            shelf_life_days=shelf_life_days,
            has_shelf_life=has_shelf_life,
            is_perishable=is_perishable,
            channel_gating_pct=channel_gating_pct,
            physical_count_qty=physical_count_qty,
            has_cycle_count=has_cycle_count,
            ira_rate=ira_rate,
            has_ira_rate=has_ira_rate,
            book_bias_pct=book_bias_pct,
            has_book_bias=has_book_bias,
            s4_unresolved_phantom=s4_unresolved_phantom,
            has_s4_audit=has_s4_audit,
            unexplained_shrinkage_rate=unexplained_shrinkage_rate,
            has_shrinkage=has_shrinkage,
            observed_defect_rate=observed_defect_rate,
            has_defect_rate=has_defect_rate,
        )

    def to_records(self) -> tuple[SkuRecord, ...]:
        out: list[SkuRecord] = []
        for i, sku_id in enumerate(self.sku_ids):
            out.append(
                SkuRecord(
                    sku_id=sku_id,
                    book_on_hand=_read_float_dec(self.book_on_hand, self.has_book_on_hand, i),
                    on_order=_read_float_dec(self.on_order, self.has_on_order, i),
                    daily_demand=_read_float_dec(self.daily_demand, self.has_daily_demand, i),
                    demand_std_daily=_read_float_dec(
                        self.demand_std_daily, self.has_demand_std_daily, i
                    ),
                    reorder_point=_read_float_dec(self.reorder_point, self.has_reorder_point, i),
                    days_since_last_sale=_read_float_dec(
                        self.days_since_last_sale, self.has_days_since_last_sale, i
                    ),
                    unit_cost_e6=_read_int(self.unit_cost_e6, self.has_unit_cost, i),
                    list_price_e6=_read_int(self.list_price_e6, self.has_list_price, i),
                    shelf_life_days=_read_float_dec(self.shelf_life_days, self.has_shelf_life, i),
                    is_perishable=bool(self.is_perishable[i]),
                    channel_gating_pct=float(self.channel_gating_pct[i]),
                    physical_count_qty=_read_float_dec(
                        self.physical_count_qty, self.has_cycle_count, i
                    ),
                    ira_rate=_read_float_dec(self.ira_rate, self.has_ira_rate, i),
                    book_bias_pct=_read_float_dec(self.book_bias_pct, self.has_book_bias, i),
                    s4_unresolved_phantom=(
                        bool(self.s4_unresolved_phantom[i]) if bool(self.has_s4_audit[i]) else None
                    ),
                    unexplained_shrinkage_rate=_read_float_dec(
                        self.unexplained_shrinkage_rate, self.has_shrinkage, i
                    ),
                    observed_defect_rate=_read_float_dec(
                        self.observed_defect_rate, self.has_defect_rate, i
                    ),
                )
            )
        return tuple(out)

    def index_of(self, sku_id: str) -> int:
        try:
            return self.sku_ids.index(sku_id)
        except ValueError as exc:
            raise KeyError(f"SKU no encontrado en SkuStateView: {sku_id!r}") from exc

    def effective_on_hand(self, sku_id: str) -> tuple[Decimal | None, EvidenceChip]:
        """Calcula `on_hand_ef = on_hand_libro * (1 - bias_IRA)` sin colapsar ausentes a 0."""
        ctx = decimal_ctx()
        idx = self.index_of(sku_id)
        book = _read_float_dec(self.book_on_hand, self.has_book_on_hand, idx)
        if book is None:
            return None, "no_medido"
        phys = _read_float_dec(self.physical_count_qty, self.has_cycle_count, idx)
        bias = _read_float_dec(self.book_bias_pct, self.has_book_bias, idx)
        s4_open = bool(self.has_s4_audit[idx]) and bool(self.s4_unresolved_phantom[idx])

        if bias is not None:
            factor = max(Decimal("0"), ctx.subtract(Decimal("1"), bias))
            eff = max(Decimal("0"), ctx.multiply(book, factor))
            chip: EvidenceChip = "declarado" if s4_open else "medido"
            return eff, chip
        if phys is not None:
            eff = max(Decimal("0"), phys)
            chip = "declarado" if s4_open else "medido"
            return eff, chip
        return max(Decimal("0"), book), "declarado"

    def days_to_stockout(
        self,
        sku_id: str,
        *,
        include_on_order: bool = True,
        use_effective_stock: bool = True,
    ) -> tuple[Decimal | None, EvidenceChip]:
        """Calcula cobertura en días `(I + I_en_camino) / d` degradando chip si falta dato."""
        ctx = decimal_ctx()
        idx = self.index_of(sku_id)
        demand = _read_float_dec(self.daily_demand, self.has_daily_demand, idx)
        if demand is None or demand <= Decimal("0"):
            return None, "no_medido"
        if use_effective_stock:
            stock, chip = self.effective_on_hand(sku_id)
        else:
            stock = _read_float_dec(self.book_on_hand, self.has_book_on_hand, idx)
            chip = "declarado" if stock is not None else "no_medido"
        if stock is None:
            return None, "no_medido"
        total = stock
        if include_on_order:
            oo = _read_float_dec(self.on_order, self.has_on_order, idx)
            if oo is None:
                return None, "no_medido"
            total = ctx.add(total, max(Decimal("0"), oo))
        return ctx.divide(total, demand), chip

    def to_canonical_dict(self) -> dict[str, object]:
        return {
            "sku_ids": list(self.sku_ids),
            "book_on_hand": _serialize_soa_float(self.book_on_hand, self.has_book_on_hand),
            "on_order": _serialize_soa_float(self.on_order, self.has_on_order),
            "daily_demand": _serialize_soa_float(self.daily_demand, self.has_daily_demand),
            "demand_std_daily": _serialize_soa_float(
                self.demand_std_daily, self.has_demand_std_daily
            ),
            "reorder_point": _serialize_soa_float(self.reorder_point, self.has_reorder_point),
            "days_since_last_sale": _serialize_soa_float(
                self.days_since_last_sale, self.has_days_since_last_sale
            ),
            "unit_cost_e6": _serialize_soa_int(self.unit_cost_e6, self.has_unit_cost),
            "list_price_e6": _serialize_soa_int(self.list_price_e6, self.has_list_price),
            "shelf_life_days": _serialize_soa_float(self.shelf_life_days, self.has_shelf_life),
            "is_perishable": [bool(x) for x in self.is_perishable],
            "channel_gating_pct": [str(to_decimal(float(x)).normalize()) for x in self.channel_gating_pct],
            "physical_count_qty": _serialize_soa_float(
                self.physical_count_qty, self.has_cycle_count
            ),
            "ira_rate": _serialize_soa_float(self.ira_rate, self.has_ira_rate),
            "book_bias_pct": _serialize_soa_float(self.book_bias_pct, self.has_book_bias),
            "s4_unresolved_phantom": [
                (bool(self.s4_unresolved_phantom[i]) if bool(self.has_s4_audit[i]) else None)
                for i in range(len(self.sku_ids))
            ],
            "unexplained_shrinkage_rate": _serialize_soa_float(
                self.unexplained_shrinkage_rate, self.has_shrinkage
            ),
            "observed_defect_rate": _serialize_soa_float(
                self.observed_defect_rate, self.has_defect_rate
            ),
        }


@dataclass(frozen=True)
class SupplierContractView:
    """Vista SoA #2: contratos de proveedor, MOQ, DPO, lead time medido y Kraljic."""

    sku_ids: tuple[str, ...]
    supplier_ids: tuple[str, ...]
    agreed_price_e6: np.ndarray
    has_agreed_price: np.ndarray
    moq: np.ndarray
    has_moq: np.ndarray
    order_multiple: np.ndarray
    has_order_multiple: np.ndarray
    dpo_days: np.ndarray
    has_dpo: np.ndarray
    payment_terms_source: tuple[str | None, ...]
    lead_time_measured_mean: np.ndarray
    has_lead_time_measured: np.ndarray
    lead_time_std: np.ndarray
    has_lead_time_std: np.ndarray
    lead_time_p90: np.ndarray
    has_lead_time_p90: np.ndarray
    lead_time_declared: np.ndarray
    has_lead_time_declared: np.ndarray
    kraljic_quadrant: tuple[str | None, ...]
    has_kraljic: np.ndarray
    capacity_units: np.ndarray
    has_capacity: np.ndarray
    qualified_alternates: np.ndarray
    has_qualified_alternates: np.ndarray
    switching_cost_e6: np.ndarray
    has_switching_cost: np.ndarray

    def __post_init__(self) -> None:
        n = len(self.sku_ids)
        if len(self.supplier_ids) != n or len(self.payment_terms_source) != n or len(self.kraljic_quadrant) != n:
            raise ValueError("SupplierContractView: largos de columnas inconsistentes")
        _validate_soa_pair("SupplierContractView.agreed_price_e6", n, self.agreed_price_e6, self.has_agreed_price, is_float=False)
        _validate_soa_pair("SupplierContractView.moq", n, self.moq, self.has_moq, is_float=True)
        _validate_soa_pair("SupplierContractView.order_multiple", n, self.order_multiple, self.has_order_multiple, is_float=True)
        _validate_soa_pair("SupplierContractView.dpo_days", n, self.dpo_days, self.has_dpo, is_float=False)
        _validate_soa_pair("SupplierContractView.lead_time_measured_mean", n, self.lead_time_measured_mean, self.has_lead_time_measured, is_float=True)
        _validate_soa_pair("SupplierContractView.lead_time_std", n, self.lead_time_std, self.has_lead_time_std, is_float=True)
        _validate_soa_pair("SupplierContractView.lead_time_p90", n, self.lead_time_p90, self.has_lead_time_p90, is_float=True)
        _validate_soa_pair("SupplierContractView.lead_time_declared", n, self.lead_time_declared, self.has_lead_time_declared, is_float=True)
        _validate_soa_pair("SupplierContractView.capacity_units", n, self.capacity_units, self.has_capacity, is_float=True)
        _validate_soa_pair("SupplierContractView.qualified_alternates", n, self.qualified_alternates, self.has_qualified_alternates, is_float=False)
        _validate_soa_pair("SupplierContractView.switching_cost_e6", n, self.switching_cost_e6, self.has_switching_cost, is_float=False)
        if len(self.has_kraljic) != n or self.has_kraljic.dtype != bool:
            raise ValueError("SupplierContractView.has_kraljic debe ser bool de largo len(sku_ids)")

    @classmethod
    def from_records(cls, records: Sequence[SupplierContractRecord]) -> "SupplierContractView":
        sku_ids = tuple(r.sku_id for r in records)
        supplier_ids = tuple(r.supplier_id for r in records)
        agreed_price_e6, has_agreed_price = _build_int_soa([r.agreed_price_e6 for r in records])
        moq, has_moq = _build_float_soa([r.moq for r in records])
        order_multiple, has_order_multiple = _build_float_soa([r.order_multiple for r in records])
        dpo_days, has_dpo = _build_int_soa([r.dpo_days for r in records])
        payment_terms_source = tuple(
            (
                r.payment_terms_source
                if r.payment_terms_source is not None
                else (TERMS_STATED if r.dpo_days is not None else None)
            )
            for r in records
        )
        lead_time_measured_mean, has_lead_time_measured = _build_float_soa(
            [r.lead_time_measured_mean for r in records]
        )
        lead_time_std, has_lead_time_std = _build_float_soa([r.lead_time_std for r in records])
        lead_time_p90, has_lead_time_p90 = _build_float_soa([r.lead_time_p90 for r in records])
        lead_time_declared, has_lead_time_declared = _build_float_soa(
            [r.lead_time_declared for r in records]
        )
        kraljic_quadrant = tuple(r.kraljic_quadrant for r in records)
        has_kraljic = np.array([r.kraljic_quadrant is not None for r in records], dtype=bool)
        capacity_units, has_capacity = _build_float_soa([r.capacity_units for r in records])
        qualified_alternates, has_qualified_alternates = _build_int_soa(
            [r.qualified_alternates for r in records]
        )
        switching_cost_e6, has_switching_cost = _build_int_soa([r.switching_cost_e6 for r in records])
        return cls(
            sku_ids=sku_ids,
            supplier_ids=supplier_ids,
            agreed_price_e6=agreed_price_e6,
            has_agreed_price=has_agreed_price,
            moq=moq,
            has_moq=has_moq,
            order_multiple=order_multiple,
            has_order_multiple=has_order_multiple,
            dpo_days=dpo_days,
            has_dpo=has_dpo,
            payment_terms_source=payment_terms_source,
            lead_time_measured_mean=lead_time_measured_mean,
            has_lead_time_measured=has_lead_time_measured,
            lead_time_std=lead_time_std,
            has_lead_time_std=has_lead_time_std,
            lead_time_p90=lead_time_p90,
            has_lead_time_p90=has_lead_time_p90,
            lead_time_declared=lead_time_declared,
            has_lead_time_declared=has_lead_time_declared,
            kraljic_quadrant=kraljic_quadrant,
            has_kraljic=has_kraljic,
            capacity_units=capacity_units,
            has_capacity=has_capacity,
            qualified_alternates=qualified_alternates,
            has_qualified_alternates=has_qualified_alternates,
            switching_cost_e6=switching_cost_e6,
            has_switching_cost=has_switching_cost,
        )

    def indices_for_sku(self, sku_id: str) -> tuple[int, ...]:
        return tuple(i for i, s in enumerate(self.sku_ids) if s == sku_id)

    def primary_index_for_sku(self, sku_id: str, supplier_id: str | None = None) -> int | None:
        for i, s in enumerate(self.sku_ids):
            if s != sku_id:
                continue
            if supplier_id is None or self.supplier_ids[i] == supplier_id:
                return i
        return None

    def to_records(self) -> tuple[SupplierContractRecord, ...]:
        out: list[SupplierContractRecord] = []
        for i in range(len(self.sku_ids)):
            out.append(
                SupplierContractRecord(
                    sku_id=self.sku_ids[i],
                    supplier_id=self.supplier_ids[i],
                    agreed_price_e6=_read_int(self.agreed_price_e6, self.has_agreed_price, i),
                    moq=_read_float_dec(self.moq, self.has_moq, i),
                    order_multiple=_read_float_dec(self.order_multiple, self.has_order_multiple, i),
                    dpo_days=_read_int(self.dpo_days, self.has_dpo, i),
                    payment_terms_source=self.payment_terms_source[i],
                    lead_time_measured_mean=_read_float_dec(
                        self.lead_time_measured_mean, self.has_lead_time_measured, i
                    ),
                    lead_time_std=_read_float_dec(self.lead_time_std, self.has_lead_time_std, i),
                    lead_time_p90=_read_float_dec(self.lead_time_p90, self.has_lead_time_p90, i),
                    lead_time_declared=_read_float_dec(
                        self.lead_time_declared, self.has_lead_time_declared, i
                    ),
                    kraljic_quadrant=(
                        self.kraljic_quadrant[i] if bool(self.has_kraljic[i]) else None
                    ),
                    capacity_units=_read_float_dec(self.capacity_units, self.has_capacity, i),
                    qualified_alternates=_read_int(
                        self.qualified_alternates, self.has_qualified_alternates, i
                    ),
                    switching_cost_e6=_read_int(
                        self.switching_cost_e6, self.has_switching_cost, i
                    ),
                )
            )
        return tuple(out)

    def to_canonical_dict(self) -> dict[str, object]:
        return {
            "sku_ids": list(self.sku_ids),
            "supplier_ids": list(self.supplier_ids),
            "agreed_price_e6": _serialize_soa_int(self.agreed_price_e6, self.has_agreed_price),
            "moq": _serialize_soa_float(self.moq, self.has_moq),
            "order_multiple": _serialize_soa_float(self.order_multiple, self.has_order_multiple),
            "dpo_days": _serialize_soa_int(self.dpo_days, self.has_dpo),
            "payment_terms_source": list(self.payment_terms_source),
            "lead_time_measured_mean": _serialize_soa_float(
                self.lead_time_measured_mean, self.has_lead_time_measured
            ),
            "lead_time_std": _serialize_soa_float(self.lead_time_std, self.has_lead_time_std),
            "lead_time_p90": _serialize_soa_float(self.lead_time_p90, self.has_lead_time_p90),
            "lead_time_declared": _serialize_soa_float(
                self.lead_time_declared, self.has_lead_time_declared
            ),
            "kraljic_quadrant": [
                (self.kraljic_quadrant[i] if bool(self.has_kraljic[i]) else None)
                for i in range(len(self.sku_ids))
            ],
            "capacity_units": _serialize_soa_float(self.capacity_units, self.has_capacity),
            "qualified_alternates": _serialize_soa_int(
                self.qualified_alternates, self.has_qualified_alternates
            ),
            "switching_cost_e6": _serialize_soa_int(
                self.switching_cost_e6, self.has_switching_cost
            ),
        }


@dataclass(frozen=True)
class WarehouseSpaceView:
    """Vista SoA #3: volumen unitario de SKUs, empaque discreto y zonas no fungibles."""

    sku_ids: tuple[str, ...]
    unit_volume_m3: np.ndarray
    has_unit_volume: np.ndarray
    location_ids: tuple[str, ...]
    used_volume_m3: np.ndarray
    has_used_volume: np.ndarray
    available_volume_m3: np.ndarray
    has_available_volume: np.ndarray
    overflow_3pl_cost_m3_day_e6: np.ndarray
    has_overflow_3pl_cost: np.ndarray
    sku_thermal_class: tuple[str | None, ...] = ()
    sku_hold_status: tuple[str | None, ...] = ()
    sku_hazmat_class: tuple[str | None, ...] = ()
    sku_is_food_grade: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=bool))
    has_sku_zone_profile: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=bool))
    packaging_specs: tuple[PackagingSpec | None, ...] = ()
    has_packaging: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=bool))
    zones: tuple[StorageZone, ...] = ()
    has_zones: bool = False

    def __post_init__(self) -> None:
        ns = len(self.sku_ids)
        nl = len(self.location_ids)
        if len(set(self.sku_ids)) != ns:
            raise ValueError("WarehouseSpaceView.sku_ids contiene duplicados")
        if len(set(self.location_ids)) != nl:
            raise ValueError("WarehouseSpaceView.location_ids contiene duplicados")
        _validate_soa_pair("WarehouseSpaceView.unit_volume_m3", ns, self.unit_volume_m3, self.has_unit_volume, is_float=True)
        _validate_soa_pair("WarehouseSpaceView.used_volume_m3", nl, self.used_volume_m3, self.has_used_volume, is_float=True)
        _validate_soa_pair("WarehouseSpaceView.available_volume_m3", nl, self.available_volume_m3, self.has_available_volume, is_float=True)
        _validate_soa_pair(
            "WarehouseSpaceView.overflow_3pl_cost_m3_day_e6",
            nl,
            self.overflow_3pl_cost_m3_day_e6,
            self.has_overflow_3pl_cost,
            is_float=False,
        )
        if self.has_packaging.size == 0 and ns > 0:
            object.__setattr__(self, "has_packaging", np.zeros(ns, dtype=bool))
        if self.has_sku_zone_profile.size == 0 and ns > 0:
            object.__setattr__(self, "has_sku_zone_profile", np.zeros(ns, dtype=bool))
        if self.sku_is_food_grade.size == 0 and ns > 0:
            object.__setattr__(self, "sku_is_food_grade", np.zeros(ns, dtype=bool))
        if self.packaging_specs and len(self.packaging_specs) != ns:
            raise ValueError("WarehouseSpaceView.packaging_specs largo inconsistente")
        if self.sku_thermal_class and len(self.sku_thermal_class) != ns:
            raise ValueError("WarehouseSpaceView.sku_thermal_class largo inconsistente")

    @classmethod
    def from_records(
        cls,
        *,
        sku_ids: Sequence[str],
        sku_volumes_m3: Mapping[str, float | Decimal | None] | None = None,
        locations: Sequence[WarehouseSpaceRecord] = (),
        packaging_specs: Mapping[str, PackagingSpec] | None = None,
        sku_zone_profiles: Mapping[str, tuple[str, str, str | None]] | None = None,
        storage_zones: Sequence[StorageZone] = (),
    ) -> "WarehouseSpaceView":
        sids = tuple(sku_ids)
        vol_map = sku_volumes_m3 or {}
        pkg_map = packaging_specs or {}
        zone_prof_map = sku_zone_profiles or {}
        unit_volume_m3, has_unit_volume = _build_float_soa([vol_map.get(s) for s in sids])
        lids = tuple(loc.location_id for loc in locations)
        used_volume_m3, has_used_volume = _build_float_soa([loc.used_volume_m3 for loc in locations])
        available_volume_m3, has_available_volume = _build_float_soa(
            [loc.available_volume_m3 for loc in locations]
        )
        overflow_e6, has_overflow = _build_int_soa(
            [loc.overflow_3pl_cost_m3_day_e6 for loc in locations]
        )
        pkgs = tuple(pkg_map.get(s) for s in sids)
        has_pkg = np.array([p is not None for p in pkgs], dtype=bool)
        thermals: list[str | None] = []
        holds: list[str | None] = []
        hazmats: list[str | None] = []
        food_flags: list[bool] = []
        has_zprof: list[bool] = []
        for s in sids:
            prof = zone_prof_map.get(s)
            pkg = pkg_map.get(s)
            if prof is not None:
                thermals.append(prof[0])
                holds.append(prof[1])
                hazmats.append(prof[2])
                food_flags.append(bool(pkg.unit.is_food_grade) if pkg is not None else False)
                has_zprof.append(True)
            else:
                thermals.append(None)
                holds.append(None)
                hazmats.append(pkg.unit.hazmat_class if pkg is not None else None)
                food_flags.append(bool(pkg.unit.is_food_grade) if pkg is not None else False)
                has_zprof.append(False)
        z_tuple = tuple(storage_zones)
        return cls(
            sku_ids=sids,
            unit_volume_m3=unit_volume_m3,
            has_unit_volume=has_unit_volume,
            location_ids=lids,
            used_volume_m3=used_volume_m3,
            has_used_volume=has_used_volume,
            available_volume_m3=available_volume_m3,
            has_available_volume=has_available_volume,
            overflow_3pl_cost_m3_day_e6=overflow_e6,
            has_overflow_3pl_cost=has_overflow,
            sku_thermal_class=tuple(thermals),
            sku_hold_status=tuple(holds),
            sku_hazmat_class=tuple(hazmats),
            sku_is_food_grade=np.array(food_flags, dtype=bool),
            has_sku_zone_profile=np.array(has_zprof, dtype=bool),
            packaging_specs=pkgs,
            has_packaging=has_pkg,
            zones=z_tuple,
            has_zones=len(z_tuple) > 0,
        )

    def sku_unit_volume(self, sku_id: str) -> Decimal | None:
        if sku_id not in self.sku_ids:
            return None
        idx = self.sku_ids.index(sku_id)
        return _read_float_dec(self.unit_volume_m3, self.has_unit_volume, idx)

    def sku_packaging(self, sku_id: str) -> PackagingSpec | None:
        if sku_id not in self.sku_ids or not self.packaging_specs:
            return None
        idx = self.sku_ids.index(sku_id)
        return self.packaging_specs[idx] if bool(self.has_packaging[idx]) else None

    def location_index(self, location_id: str | None = None) -> int | None:
        if not self.location_ids:
            return None
        if location_id is None:
            return 0
        if location_id not in self.location_ids:
            return None
        return self.location_ids.index(location_id)

    def to_canonical_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "sku_ids": list(self.sku_ids),
            "unit_volume_m3": _serialize_soa_float(self.unit_volume_m3, self.has_unit_volume),
            "location_ids": list(self.location_ids),
            "used_volume_m3": _serialize_soa_float(self.used_volume_m3, self.has_used_volume),
            "available_volume_m3": _serialize_soa_float(
                self.available_volume_m3, self.has_available_volume
            ),
            "overflow_3pl_cost_m3_day_e6": _serialize_soa_int(
                self.overflow_3pl_cost_m3_day_e6, self.has_overflow_3pl_cost
            ),
        }
        if self.has_zones or bool(np.any(self.has_packaging)) or bool(np.any(self.has_sku_zone_profile)):
            out["zones"] = [
                {
                    "zone_id": z.zone_id,
                    "location_id": z.location_id,
                    "thermal": z.compatibility.thermal_class.value,
                    "hold": z.compatibility.hold_status,
                    "free_positions": z.free_positions,
                    "total_positions": z.total_positions,
                }
                for z in self.zones
            ]
            out["has_packaging"] = [bool(x) for x in self.has_packaging]
            out["has_sku_zone_profile"] = [bool(x) for x in self.has_sku_zone_profile]
        return out


@dataclass(frozen=True)
class DockFlowView:
    """Vista SoA #4: flujo de recepción, dotación y presión de bypass `B` por muelle."""

    location_ids: tuple[str, ...]
    arrival_rate_lambda: np.ndarray
    has_arrival_rate: np.ndarray
    exception_prob_pe: np.ndarray
    has_exception_prob: np.ndarray
    service_rate_h: np.ndarray
    has_service_rate: np.ndarray
    staff_n: np.ndarray
    has_staff_n: np.ndarray
    bypass_pressure_b: np.ndarray
    has_bypass_pressure: np.ndarray
    queue_wait_wq: np.ndarray
    has_queue_wait: np.ndarray
    cv_arrival: np.ndarray
    has_cv_arrival: np.ndarray
    cv_service: np.ndarray
    has_cv_service: np.ndarray
    max_wait_limit_hours: np.ndarray
    has_max_wait_limit: np.ndarray
    demurrage_cost_per_hour_e6: np.ndarray
    has_demurrage_cost: np.ndarray

    def __post_init__(self) -> None:
        n = len(self.location_ids)
        if len(set(self.location_ids)) != n:
            raise ValueError("DockFlowView.location_ids contiene duplicados")
        float_pairs = (
            ("arrival_rate_lambda", self.arrival_rate_lambda, self.has_arrival_rate),
            ("exception_prob_pe", self.exception_prob_pe, self.has_exception_prob),
            ("service_rate_h", self.service_rate_h, self.has_service_rate),
            ("bypass_pressure_b", self.bypass_pressure_b, self.has_bypass_pressure),
            ("queue_wait_wq", self.queue_wait_wq, self.has_queue_wait),
            ("cv_arrival", self.cv_arrival, self.has_cv_arrival),
            ("cv_service", self.cv_service, self.has_cv_service),
            ("max_wait_limit_hours", self.max_wait_limit_hours, self.has_max_wait_limit),
        )
        for name, data, mask in float_pairs:
            _validate_soa_pair(f"DockFlowView.{name}", n, data, mask, is_float=True)
        _validate_soa_pair("DockFlowView.staff_n", n, self.staff_n, self.has_staff_n, is_float=False)
        _validate_soa_pair(
            "DockFlowView.demurrage_cost_per_hour_e6",
            n,
            self.demurrage_cost_per_hour_e6,
            self.has_demurrage_cost,
            is_float=False,
        )

    @classmethod
    def from_records(cls, records: Sequence[DockFlowRecord]) -> "DockFlowView":
        lids = tuple(r.location_id for r in records)
        arr, has_arr = _build_float_soa([r.arrival_rate_lambda for r in records])
        pe, has_pe = _build_float_soa([r.exception_prob_pe for r in records])
        h, has_h = _build_float_soa([r.service_rate_h for r in records])
        n_staff, has_n = _build_int_soa([r.staff_n for r in records])
        b, has_b = _build_float_soa([r.bypass_pressure_b for r in records])
        wq, has_wq = _build_float_soa([r.queue_wait_wq for r in records])
        cva, has_cva = _build_float_soa([r.cv_arrival for r in records])
        cvs, has_cvs = _build_float_soa([r.cv_service for r in records])
        max_w, has_max_w = _build_float_soa([r.max_wait_limit_hours for r in records])
        dem, has_dem = _build_int_soa([r.demurrage_cost_per_hour_e6 for r in records])
        return cls(
            location_ids=lids,
            arrival_rate_lambda=arr,
            has_arrival_rate=has_arr,
            exception_prob_pe=pe,
            has_exception_prob=has_pe,
            service_rate_h=h,
            has_service_rate=has_h,
            staff_n=n_staff,
            has_staff_n=has_n,
            bypass_pressure_b=b,
            has_bypass_pressure=has_b,
            queue_wait_wq=wq,
            has_queue_wait=has_wq,
            cv_arrival=cva,
            has_cv_arrival=has_cva,
            cv_service=cvs,
            has_cv_service=has_cvs,
            max_wait_limit_hours=max_w,
            has_max_wait_limit=has_max_w,
            demurrage_cost_per_hour_e6=dem,
            has_demurrage_cost=has_dem,
        )

    def location_index(self, location_id: str | None = None) -> int | None:
        if not self.location_ids:
            return None
        if location_id is None:
            return 0
        if location_id not in self.location_ids:
            return None
        return self.location_ids.index(location_id)

    def to_canonical_dict(self) -> dict[str, object]:
        return {
            "location_ids": list(self.location_ids),
            "arrival_rate_lambda": _serialize_soa_float(
                self.arrival_rate_lambda, self.has_arrival_rate
            ),
            "exception_prob_pe": _serialize_soa_float(
                self.exception_prob_pe, self.has_exception_prob
            ),
            "service_rate_h": _serialize_soa_float(self.service_rate_h, self.has_service_rate),
            "staff_n": _serialize_soa_int(self.staff_n, self.has_staff_n),
            "bypass_pressure_b": _serialize_soa_float(
                self.bypass_pressure_b, self.has_bypass_pressure
            ),
            "queue_wait_wq": _serialize_soa_float(self.queue_wait_wq, self.has_queue_wait),
            "cv_arrival": _serialize_soa_float(self.cv_arrival, self.has_cv_arrival),
            "cv_service": _serialize_soa_float(self.cv_service, self.has_cv_service),
            "max_wait_limit_hours": _serialize_soa_float(
                self.max_wait_limit_hours, self.has_max_wait_limit
            ),
            "demurrage_cost_per_hour_e6": _serialize_soa_int(
                self.demurrage_cost_per_hour_e6, self.has_demurrage_cost
            ),
        }


@dataclass(frozen=True)
class CashCalendarView:
    """Vista SoA #5: calendario semanal de desembolsos comprometidos y topes de caja (`*_e6`)."""

    week_indices: tuple[int, ...]
    committed_outflow_week_e6: np.ndarray
    has_committed_outflow: np.ndarray
    cash_cap_week_e6: np.ndarray
    has_cash_cap_week: np.ndarray
    budget_cap_total_e6: int | None = None
    has_budget_cap: bool = False
    wacc_annual: Decimal | None = None
    has_wacc: bool = False

    def __post_init__(self) -> None:
        n = len(self.week_indices)
        if len(set(self.week_indices)) != n:
            raise ValueError("CashCalendarView.week_indices contiene duplicados")
        _validate_soa_pair(
            "CashCalendarView.committed_outflow_week_e6",
            n,
            self.committed_outflow_week_e6,
            self.has_committed_outflow,
            is_float=False,
        )
        _validate_soa_pair(
            "CashCalendarView.cash_cap_week_e6",
            n,
            self.cash_cap_week_e6,
            self.has_cash_cap_week,
            is_float=False,
        )
        if self.has_budget_cap and (
            isinstance(self.budget_cap_total_e6, bool) or not isinstance(self.budget_cap_total_e6, int)
        ):
            raise ValueError("CashCalendarView: has_budget_cap=True requiere budget_cap_total_e6 int")
        if self.has_wacc and (
            not isinstance(self.wacc_annual, Decimal) or not self.wacc_annual.is_finite()
        ):
            raise ValueError("CashCalendarView: has_wacc=True requiere wacc_annual Decimal finito")

    @classmethod
    def from_records(
        cls,
        weeks: Sequence[CashWeekRecord],
        *,
        budget_cap_total_e6: int | None = None,
        wacc_annual: Decimal | float | str | None = None,
    ) -> "CashCalendarView":
        ordered = sorted(weeks, key=lambda w: w.week_index)
        w_idx = tuple(w.week_index for w in ordered)
        comm, has_comm = _build_int_soa([w.committed_outflow_week_e6 for w in ordered])
        cap, has_cap = _build_int_soa([w.cash_cap_week_e6 for w in ordered])
        wacc_dec = None if wacc_annual is None else to_decimal(wacc_annual)
        return cls(
            week_indices=w_idx,
            committed_outflow_week_e6=comm,
            has_committed_outflow=has_comm,
            cash_cap_week_e6=cap,
            has_cash_cap_week=has_cap,
            budget_cap_total_e6=budget_cap_total_e6,
            has_budget_cap=budget_cap_total_e6 is not None,
            wacc_annual=wacc_dec,
            has_wacc=wacc_dec is not None,
        )

    def week_pos(self, week_index: int) -> int | None:
        if week_index not in self.week_indices:
            return None
        return self.week_indices.index(week_index)

    def committed_at(self, week_index: int) -> int | None:
        pos = self.week_pos(week_index)
        if pos is None:
            return None
        return _read_int(self.committed_outflow_week_e6, self.has_committed_outflow, pos)

    def cap_at(self, week_index: int) -> int | None:
        pos = self.week_pos(week_index)
        if pos is None:
            return None
        return _read_int(self.cash_cap_week_e6, self.has_cash_cap_week, pos)

    def to_canonical_dict(self) -> dict[str, object]:
        return {
            "week_indices": list(self.week_indices),
            "committed_outflow_week_e6": _serialize_soa_int(
                self.committed_outflow_week_e6, self.has_committed_outflow
            ),
            "cash_cap_week_e6": _serialize_soa_int(self.cash_cap_week_e6, self.has_cash_cap_week),
            "budget_cap_total_e6": self.budget_cap_total_e6 if self.has_budget_cap else None,
            "wacc_annual": (
                str(self.wacc_annual.normalize())
                if (self.has_wacc and self.wacc_annual is not None)
                else None
            ),
        }


@dataclass(frozen=True)
class TransportLaneRecord:
    """Registro AoS de física de transporte por SKU y carril (``TransportCapacityView``)."""

    sku_id: str
    unit_gross_weight_kg: float | Decimal | None = None
    unit_net_weight_kg: float | Decimal | None = None
    lane_distance_km: float | Decimal | None = None
    default_equipment_id: str | None = None
    packaging: PackagingSpec | None = None
    thermal_class: str | None = None
    hazmat_class: str | None = None
    is_food_grade: bool = False
    equipment_trip_cost_e6: int | None = None


@dataclass(frozen=True)
class TransportCapacityView:
    """Vista SoA #6: física discreta de transporte, peso bruto, carril y catálogo de equipos."""

    sku_ids: tuple[str, ...]
    unit_gross_weight_kg: np.ndarray
    has_unit_gross_weight: np.ndarray
    unit_net_weight_kg: np.ndarray
    has_unit_net_weight: np.ndarray
    lane_distance_km: np.ndarray
    has_lane_distance: np.ndarray
    default_equipment_id: tuple[str | None, ...]
    has_equipment: np.ndarray
    packaging_specs: tuple[PackagingSpec | None, ...]
    has_packaging: np.ndarray
    thermal_class: tuple[str | None, ...]
    has_thermal_class: np.ndarray
    hazmat_class: tuple[str | None, ...]
    has_hazmat_class: np.ndarray
    is_food_grade: np.ndarray
    equipment_trip_cost_e6: np.ndarray
    has_equipment_trip_cost: np.ndarray
    equipments: tuple[TransportEquipment, ...] = ()
    has_equipment_catalog: bool = False
    road_jurisdiction: str | None = None

    def __post_init__(self) -> None:
        n = len(self.sku_ids)
        if len(set(self.sku_ids)) != n:
            raise ValueError("TransportCapacityView.sku_ids contiene duplicados")
        _validate_soa_pair("TransportCapacityView.unit_gross_weight_kg", n, self.unit_gross_weight_kg, self.has_unit_gross_weight, is_float=True)
        _validate_soa_pair("TransportCapacityView.unit_net_weight_kg", n, self.unit_net_weight_kg, self.has_unit_net_weight, is_float=True)
        _validate_soa_pair("TransportCapacityView.lane_distance_km", n, self.lane_distance_km, self.has_lane_distance, is_float=True)
        _validate_soa_pair("TransportCapacityView.equipment_trip_cost_e6", n, self.equipment_trip_cost_e6, self.has_equipment_trip_cost, is_float=False)
        for name, seq in (
            ("default_equipment_id", self.default_equipment_id),
            ("packaging_specs", self.packaging_specs),
            ("thermal_class", self.thermal_class),
            ("hazmat_class", self.hazmat_class),
        ):
            if len(seq) != n:
                raise ValueError(f"TransportCapacityView.{name} largo inconsistente")
        for mname, mask in (
            ("has_equipment", self.has_equipment),
            ("has_packaging", self.has_packaging),
            ("has_thermal_class", self.has_thermal_class),
            ("has_hazmat_class", self.has_hazmat_class),
            ("is_food_grade", self.is_food_grade),
        ):
            if len(mask) != n or mask.dtype != bool:
                raise ValueError(f"TransportCapacityView.{mname} debe ser bool de largo len(sku_ids)")

    @classmethod
    def empty(cls) -> "TransportCapacityView":
        e_f = np.zeros(0, dtype=np.float64)
        e_b = np.zeros(0, dtype=bool)
        e_i = np.empty(0, dtype=object)
        return cls(
            sku_ids=(),
            unit_gross_weight_kg=e_f,
            has_unit_gross_weight=e_b,
            unit_net_weight_kg=e_f,
            has_unit_net_weight=e_b,
            lane_distance_km=e_f,
            has_lane_distance=e_b,
            default_equipment_id=(),
            has_equipment=e_b,
            packaging_specs=(),
            has_packaging=e_b,
            thermal_class=(),
            has_thermal_class=e_b,
            hazmat_class=(),
            has_hazmat_class=e_b,
            is_food_grade=e_b,
            equipment_trip_cost_e6=e_i,
            has_equipment_trip_cost=e_b,
            equipments=(),
            has_equipment_catalog=False,
            road_jurisdiction=None,
        )

    @classmethod
    def from_records(
        cls,
        records: Sequence[TransportLaneRecord] = (),
        *,
        equipments: Sequence[TransportEquipment] = (),
        road_jurisdiction: str | None = None,
    ) -> "TransportCapacityView":
        sids = tuple(r.sku_id for r in records)
        gross, has_gross = _build_float_soa([r.unit_gross_weight_kg for r in records])
        net, has_net = _build_float_soa([r.unit_net_weight_kg for r in records])
        dist, has_dist = _build_float_soa([r.lane_distance_km for r in records])
        eq_ids = tuple(r.default_equipment_id for r in records)
        has_eq = np.array([r.default_equipment_id is not None for r in records], dtype=bool)
        pkgs = tuple(r.packaging for r in records)
        has_pkg = np.array([r.packaging is not None for r in records], dtype=bool)
        therms = tuple(r.thermal_class for r in records)
        has_therm = np.array([r.thermal_class is not None for r in records], dtype=bool)
        hazs = tuple(r.hazmat_class for r in records)
        has_haz = np.array([r.hazmat_class is not None for r in records], dtype=bool)
        food = np.array([bool(r.is_food_grade) for r in records], dtype=bool)
        trip_e6, has_trip = _build_int_soa([r.equipment_trip_cost_e6 for r in records])
        eq_tuple = tuple(equipments)
        return cls(
            sku_ids=sids,
            unit_gross_weight_kg=gross,
            has_unit_gross_weight=has_gross,
            unit_net_weight_kg=net,
            has_unit_net_weight=has_net,
            lane_distance_km=dist,
            has_lane_distance=has_dist,
            default_equipment_id=eq_ids,
            has_equipment=has_eq,
            packaging_specs=pkgs,
            has_packaging=has_pkg,
            thermal_class=therms,
            has_thermal_class=has_therm,
            hazmat_class=hazs,
            has_hazmat_class=has_haz,
            is_food_grade=food,
            equipment_trip_cost_e6=trip_e6,
            has_equipment_trip_cost=has_trip,
            equipments=eq_tuple,
            has_equipment_catalog=len(eq_tuple) > 0,
            road_jurisdiction=road_jurisdiction,
        )

    def index_of(self, sku_id: str) -> int | None:
        if sku_id not in self.sku_ids:
            return None
        return self.sku_ids.index(sku_id)

    def equipment_by_id(self, equipment_id: str) -> TransportEquipment | None:
        if not self.has_equipment_catalog:
            return None
        for eq in self.equipments:
            if eq.equipment_id == equipment_id:
                return eq
        return None

    def equipment_for_sku(self, sku_id: str) -> TransportEquipment | None:
        idx = self.index_of(sku_id)
        if idx is None or not bool(self.has_equipment[idx]):
            return None
        eq_id = self.default_equipment_id[idx]
        if eq_id is None:
            return None
        return self.equipment_by_id(eq_id)

    def to_canonical_dict(self) -> dict[str, object]:
        return {
            "sku_ids": list(self.sku_ids),
            "unit_gross_weight_kg": _serialize_soa_float(self.unit_gross_weight_kg, self.has_unit_gross_weight),
            "unit_net_weight_kg": _serialize_soa_float(self.unit_net_weight_kg, self.has_unit_net_weight),
            "lane_distance_km": _serialize_soa_float(self.lane_distance_km, self.has_lane_distance),
            "default_equipment_id": [
                self.default_equipment_id[i] if bool(self.has_equipment[i]) else None
                for i in range(len(self.sku_ids))
            ],
            "equipment_trip_cost_e6": _serialize_soa_int(self.equipment_trip_cost_e6, self.has_equipment_trip_cost),
            "equipments": [eq.equipment_id for eq in self.equipments] if self.has_equipment_catalog else [],
            "road_jurisdiction": self.road_jurisdiction,
        }


@dataclass(frozen=True)
class ComexShipmentView:
    """Vista #7: embarques internacionales multi-SKU y relojes portuarios."""

    shipments: tuple[ImportShipment, ...] = ()
    has_shipments: bool = False
    customs_clocks: tuple[CustomsClock, ...] = ()
    has_customs_clock: bool = False

    @classmethod
    def empty(cls) -> "ComexShipmentView":
        return cls(shipments=(), has_shipments=False, customs_clocks=(), has_customs_clock=False)

    @classmethod
    def from_records(
        cls,
        shipments: Sequence[ImportShipment] = (),
        customs_clocks: Sequence[CustomsClock] = (),
    ) -> "ComexShipmentView":
        sh = tuple(shipments)
        clks = list(customs_clocks)
        for s in sh:
            if s.customs_clock is not None and s.customs_clock not in clks:
                clks.append(s.customs_clock)
        clks_t = tuple(clks)
        return cls(
            shipments=sh,
            has_shipments=len(sh) > 0,
            customs_clocks=clks_t,
            has_customs_clock=len(clks_t) > 0,
        )

    def to_canonical_dict(self) -> dict[str, object]:
        return {
            "shipment_ids": [s.shipment_id for s in self.shipments] if self.has_shipments else [],
            "clock_ids": [c.clock_id for c in self.customs_clocks] if self.has_customs_clock else [],
        }


# ── Estado Unificado: CanonicalWorldState ────────────────────────────────────


FreshnessStatus = Literal[
    "FRESH",
    "STALE_NOT_EVALUABLE",
    "CLOCK_SKEW_OR_MISSING_OBSERVATION",
]


@dataclass(frozen=True)
class ObservationFreshnessAssessment:
    """Evaluación determinista de frescura Δ_age + ε_sync <= Δ_max."""

    status: FreshnessStatus
    evaluable: bool
    delta_age_hours: float | None
    sync_skew_hours: float
    effective_age_hours: float | None
    max_age_hours: float | None
    reason: str


@dataclass(frozen=True)
class CanonicalWorldState:
    """Ontología operativa unificada del Tronco Canónico (`7` vistas SoA/Comex + gobernanza)."""

    skus: SkuStateView
    suppliers: SupplierContractView
    space: WarehouseSpaceView
    dock: DockFlowView
    cash: CashCalendarView
    governance: GovernanceRecord = GovernanceRecord()
    as_of_date: date | None = None
    source_files: tuple[str, ...] = ()
    transport: TransportCapacityView = field(default_factory=TransportCapacityView.empty)
    comex: ComexShipmentView = field(default_factory=ComexShipmentView.empty)
    observed_at_utc: datetime | None = None
    max_age_hours: float | None = None
    sync_skew_hours: float = 0.0

    @classmethod
    def from_records(
        cls,
        *,
        skus: Sequence[SkuRecord],
        suppliers: Sequence[SupplierContractRecord] = (),
        warehouse_spaces: Sequence[WarehouseSpaceRecord] = (),
        sku_volumes_m3: Mapping[str, float | Decimal | None] | None = None,
        packaging_specs: Mapping[str, PackagingSpec] | None = None,
        sku_zone_profiles: Mapping[str, tuple[str, str, str | None]] | None = None,
        storage_zones: Sequence[StorageZone] = (),
        dock_flows: Sequence[DockFlowRecord] = (),
        cash_weeks: Sequence[CashWeekRecord] = (),
        budget_cap_total_e6: int | None = None,
        wacc_annual: Decimal | float | str | None = None,
        governance: GovernanceRecord | None = None,
        as_of_date: date | None = None,
        source_files: Sequence[str] = (),
        transport_lanes: Sequence[TransportLaneRecord] = (),
        transport_equipments: Sequence[TransportEquipment] = (),
        road_jurisdiction: str | None = None,
        comex_shipments: Sequence[ImportShipment] = (),
        customs_clocks: Sequence[CustomsClock] = (),
        observed_at_utc: datetime | None = None,
        max_age_hours: float | None = None,
        sync_skew_hours: float = 0.0,
    ) -> "CanonicalWorldState":
        sku_view = SkuStateView.from_records(skus)
        supplier_view = SupplierContractView.from_records(suppliers)
        space_view = WarehouseSpaceView.from_records(
            sku_ids=sku_view.sku_ids,
            sku_volumes_m3=sku_volumes_m3,
            locations=warehouse_spaces,
            packaging_specs=packaging_specs,
            sku_zone_profiles=sku_zone_profiles,
            storage_zones=storage_zones,
        )
        dock_view = DockFlowView.from_records(dock_flows)
        cash_view = CashCalendarView.from_records(
            cash_weeks,
            budget_cap_total_e6=budget_cap_total_e6,
            wacc_annual=wacc_annual,
        )
        transport_view = TransportCapacityView.from_records(
            transport_lanes,
            equipments=transport_equipments,
            road_jurisdiction=road_jurisdiction,
        )
        comex_view = ComexShipmentView.from_records(comex_shipments, customs_clocks)
        return cls(
            skus=sku_view,
            suppliers=supplier_view,
            space=space_view,
            dock=dock_view,
            cash=cash_view,
            governance=governance or GovernanceRecord(),
            as_of_date=as_of_date,
            source_files=tuple(source_files),
            transport=transport_view,
            comex=comex_view,
            observed_at_utc=observed_at_utc,
            max_age_hours=max_age_hours,
            sync_skew_hours=sync_skew_hours,
        )

    def assess_freshness(
        self,
        *,
        reference_utc: datetime | None = None,
        max_age_hours: float | None = None,
        sync_skew_hours: float | None = None,
    ) -> ObservationFreshnessAssessment:
        """Evalúa frescura física Δ_age + ε_sync <= Δ_max en modo fail-closed."""
        eff_max = self.max_age_hours if max_age_hours is None else max_age_hours
        eff_skew = self.sync_skew_hours if sync_skew_hours is None else sync_skew_hours
        if isinstance(eff_skew, bool) or not isinstance(eff_skew, (int, float)) or not math.isfinite(float(eff_skew)) or float(eff_skew) < 0.0:
            return ObservationFreshnessAssessment(
                status="CLOCK_SKEW_OR_MISSING_OBSERVATION",
                evaluable=False,
                delta_age_hours=None,
                sync_skew_hours=0.0,
                effective_age_hours=None,
                max_age_hours=None if eff_max is None else float(eff_max),
                reason="invalid_sync_skew_hours",
            )
        skew_val = float(eff_skew)
        if eff_max is None or isinstance(eff_max, bool) or not isinstance(eff_max, (int, float)) or not math.isfinite(float(eff_max)) or float(eff_max) <= 0.0:
            return ObservationFreshnessAssessment(
                status="STALE_NOT_EVALUABLE",
                evaluable=False,
                delta_age_hours=None,
                sync_skew_hours=skew_val,
                effective_age_hours=None,
                max_age_hours=None,
                reason="max_age_hours_missing_or_non_positive",
            )
        max_val = float(eff_max)
        if self.observed_at_utc is None:
            return ObservationFreshnessAssessment(
                status="CLOCK_SKEW_OR_MISSING_OBSERVATION",
                evaluable=False,
                delta_age_hours=None,
                sync_skew_hours=skew_val,
                effective_age_hours=None,
                max_age_hours=max_val,
                reason="observed_at_utc_missing",
            )
        if self.observed_at_utc.tzinfo is None or self.observed_at_utc.utcoffset() is None:
            return ObservationFreshnessAssessment(
                status="CLOCK_SKEW_OR_MISSING_OBSERVATION",
                evaluable=False,
                delta_age_hours=None,
                sync_skew_hours=skew_val,
                effective_age_hours=None,
                max_age_hours=max_val,
                reason="observed_at_utc_missing_timezone",
            )
        ref_dt = datetime.now(timezone.utc) if reference_utc is None else reference_utc
        if ref_dt.tzinfo is None or ref_dt.utcoffset() is None:
            return ObservationFreshnessAssessment(
                status="CLOCK_SKEW_OR_MISSING_OBSERVATION",
                evaluable=False,
                delta_age_hours=None,
                sync_skew_hours=skew_val,
                effective_age_hours=None,
                max_age_hours=max_val,
                reason="reference_utc_missing_timezone",
            )
        delta_hours = (ref_dt.astimezone(timezone.utc) - self.observed_at_utc.astimezone(timezone.utc)).total_seconds() / 3600.0
        if delta_hours + skew_val < 0.0:
            return ObservationFreshnessAssessment(
                status="CLOCK_SKEW_OR_MISSING_OBSERVATION",
                evaluable=False,
                delta_age_hours=delta_hours,
                sync_skew_hours=skew_val,
                effective_age_hours=None,
                max_age_hours=max_val,
                reason="future_observation_beyond_sync_skew",
            )
        effective_age = max(0.0, delta_hours) + skew_val
        if effective_age > max_val:
            return ObservationFreshnessAssessment(
                status="STALE_NOT_EVALUABLE",
                evaluable=False,
                delta_age_hours=delta_hours,
                sync_skew_hours=skew_val,
                effective_age_hours=effective_age,
                max_age_hours=max_val,
                reason="observation_age_plus_skew_exceeds_max_age",
            )
        return ObservationFreshnessAssessment(
            status="FRESH",
            evaluable=True,
            delta_age_hours=delta_hours,
            sync_skew_hours=skew_val,
            effective_age_hours=effective_age,
            max_age_hours=max_val,
            reason="within_freshness_budget",
        )

    def with_mask_disabled(self, view_name: str, mask_name: str) -> "CanonicalWorldState":
        """Devuelve una copia con una máscara `has_*` apagada para pruebas de no-colapso."""
        if view_name == "governance":
            if mask_name == "has_hat_thresholds":
                return replace(self, governance=replace(self.governance, has_hat_thresholds=False))
            if mask_name == "has_incentive_scheme":
                return replace(self, governance=replace(self.governance, has_incentive_scheme=False))
            raise AttributeError(f"máscara desconocida en governance: {mask_name!r}")

        view = getattr(self, view_name)
        current = getattr(view, mask_name)
        if isinstance(current, np.ndarray):
            disabled = np.zeros_like(current, dtype=bool)
        elif isinstance(current, bool):
            disabled = False
        else:
            raise TypeError(f"{view_name}.{mask_name} no es una máscara booleana")
        updated_view = replace(view, **{mask_name: disabled})
        return replace(self, **{view_name: updated_view})

    def canonical_payload(self) -> dict[str, object]:
        """Representación canónica determinista libre de floats sin normalizar."""
        gov = self.governance
        thresholds_sorted = (
            {
                k: (None if v is None else str(to_decimal(v).normalize()))
                for k, v in sorted(gov.hat_thresholds.items())
            }
            if gov.hat_thresholds_present and gov.hat_thresholds is not None
            else None
        )
        return {
            "as_of_date": None if self.as_of_date is None else self.as_of_date.isoformat(),
            "skus": self.skus.to_canonical_dict(),
            "suppliers": self.suppliers.to_canonical_dict(),
            "space": self.space.to_canonical_dict(),
            "dock": self.dock.to_canonical_dict(),
            "cash": self.cash.to_canonical_dict(),
            "transport": self.transport.to_canonical_dict(),
            "comex": self.comex.to_canonical_dict(),
            "governance": {
                "hat_thresholds": thresholds_sorted,
                "incentive_scheme": gov.incentive_scheme if gov.incentive_scheme_present else None,
                "n_control_points": len(gov.control_points),
                "participants_include_horizontal_competitors": bool(
                    gov.participants_include_horizontal_competitors
                ),
                "approval_required_threshold_e6": gov.approval_required_threshold_e6,
            },
        }

    def canonical_fingerprint(self) -> str:
        """Huella SHA-256 determinista del estado completo."""
        blob = json.dumps(self.canonical_payload(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ── Cargadores Nivel 0 (Degradación honesta de 2 CSVs hasta N dominios) ──────


def _pick(row: Mapping[str, object], candidates: Sequence[str]) -> object | None:
    lowered = {str(k).strip().lower(): v for k, v in row.items()}
    for name in candidates:
        val = lowered.get(name)
        if val is not None and str(val).strip() != "":
            return val
    return None


def _opt_float(val: object | None) -> float | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    f = float(s)
    if not math.isfinite(f):
        return None
    return f


def _opt_int(val: object | None) -> int | None:
    f = _opt_float(val)
    if f is None:
        return None
    return int(round(f))


def _opt_e6(val: object | None) -> int | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    return decimal_to_e6(s)


def _opt_bool(val: object | None) -> bool | None:
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("true", "t", "1", "yes", "y", "si", "sí"):
        return True
    if s in ("false", "f", "0", "no", "n"):
        return False
    return None


def _parse_iso_date(val: object | None) -> date | None:
    if val is None:
        return None
    if isinstance(val, date) and not isinstance(val, datetime):
        return val
    s = str(val).strip()
    if not s:
        return None
    return date.fromisoformat(s[:10])


def _read_csv_rows(path: Path | str) -> list[dict[str, str]]:
    p = Path(path)
    with p.open("r", encoding="utf-8-sig", newline="") as fh:
        return [dict(row) for row in csv.DictReader(fh)]


def _parse_sales_rows(
    sales_rows: Sequence[Mapping[str, object]],
) -> tuple[
    dict[str, Decimal],
    dict[str, Decimal],
    dict[str, int],
    dict[str, int],
    dict[str, float],
]:
    qty_by_sku: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    dates_by_sku: dict[str, set[date]] = defaultdict(set)
    period_days_by_sku: dict[str, Decimal] = {}
    explicit_dd: dict[str, Decimal] = {}
    cost_map: dict[str, int] = {}
    price_map: dict[str, int] = {}
    declared_lt: dict[str, float] = {}

    for row in sales_rows:
        sku_raw = _pick(row, ("product_id", "sku", "sku_id", "item_id"))
        if sku_raw is None:
            continue
        sku = str(sku_raw).strip()
        _consume_single_sales_row(
            row, sku, qty_by_sku, dates_by_sku, period_days_by_sku, explicit_dd, cost_map, price_map, declared_lt
        )

    daily_demand: dict[str, Decimal] = dict(explicit_dd)
    ctx = decimal_ctx()
    for sku, total_q in qty_by_sku.items():
        if sku in daily_demand:
            continue
        dts = dates_by_sku.get(sku)
        if dts and len(dts) >= 2:
            span_days = max(1, (max(dts) - min(dts)).days)
            step = span_days / max(1, len(dts) - 1)
            daily_demand[sku] = ctx.divide(total_q, to_decimal(span_days) + to_decimal(step))
        elif sku in period_days_by_sku:
            daily_demand[sku] = ctx.divide(total_q, period_days_by_sku[sku])
    return qty_by_sku, daily_demand, cost_map, price_map, declared_lt


def _consume_single_sales_row(
    row: Mapping[str, object],
    sku: str,
    qty_by_sku: dict[str, Decimal],
    dates_by_sku: dict[str, set[date]],
    period_days_by_sku: dict[str, Decimal],
    explicit_dd: dict[str, Decimal],
    cost_map: dict[str, int],
    price_map: dict[str, int],
    declared_lt: dict[str, float],
) -> None:
    dd_raw = _opt_float(_pick(row, ("daily_demand", "demanda_diaria")))
    if dd_raw is not None:
        explicit_dd[sku] = to_decimal(dd_raw)
    qty_raw = _pick(row, ("quantity", "qty", "units", "sales", "demand"))
    if qty_raw is not None:
        qty_by_sku[sku] += to_decimal(str(qty_raw).strip())
    dt = _parse_iso_date(_pick(row, ("date", "sale_date", "order_date", "fecha")))
    if dt is not None:
        dates_by_sku[sku].add(dt)
    pdays = _opt_float(_pick(row, ("period_days", "window_days")))
    if pdays is not None and pdays > 0:
        period_days_by_sku[sku] = to_decimal(pdays)
    c_e6 = _opt_e6(_pick(row, ("unit_cost", "cost", "costo_unitario")))
    if c_e6 is not None:
        cost_map[sku] = c_e6
    p_e6 = _opt_e6(_pick(row, ("list_price", "unit_price", "price", "precio")))
    if p_e6 is not None:
        price_map[sku] = p_e6
    lt = _opt_float(_pick(row, ("lead_time_days", "declared_lead_time_days")))
    if lt is not None:
        declared_lt[sku] = lt


def _parse_cycle_count_rows(
    cycle_count_rows: Sequence[Mapping[str, object]] | None,
) -> tuple[dict[str, float], dict[str, float], dict[str, bool]]:
    physical_by_sku: dict[str, float] = {}
    bias_by_sku: dict[str, float] = {}
    s4_by_sku: dict[str, bool] = {}
    for row in cycle_count_rows or ():
        sku_raw = _pick(row, ("product_id", "sku", "sku_id"))
        if sku_raw is None:
            continue
        sku = str(sku_raw).strip()
        phys = _opt_float(_pick(row, ("physical_qty", "counted_qty", "physical_count_qty")))
        if phys is not None:
            physical_by_sku[sku] = phys
        bias = _opt_float(_pick(row, ("book_bias_pct", "bias_pct")))
        if bias is not None:
            bias_by_sku[sku] = bias
        s4_flag = _opt_bool(_pick(row, ("s4_unresolved_phantom", "phantom_stock")))
        if s4_flag is not None:
            s4_by_sku[sku] = s4_flag
    return physical_by_sku, bias_by_sku, s4_by_sku


def _build_sku_records_and_volumes(
    stock_rows: Sequence[Mapping[str, object]],
    qty_by_sku: dict[str, Decimal],
    daily_demand_from_sales: dict[str, Decimal],
    cost_from_sales: dict[str, int],
    price_from_sales: dict[str, int],
    physical_by_sku: dict[str, float],
    bias_by_sku: dict[str, float],
    s4_by_sku: dict[str, bool],
) -> tuple[list[SkuRecord], dict[str, float | None]]:
    stock_by_sku: dict[str, Mapping[str, object]] = {}
    ordered_skus: list[str] = []
    for row in stock_rows:
        sku_raw = _pick(row, ("product_id", "sku", "sku_id", "item_id"))
        if sku_raw is None:
            continue
        sku = str(sku_raw).strip()
        if sku not in stock_by_sku:
            ordered_skus.append(sku)
        stock_by_sku[sku] = row
    for sku in sorted(qty_by_sku):
        if sku not in stock_by_sku:
            ordered_skus.append(sku)

    sku_records: list[SkuRecord] = []
    sku_volumes: dict[str, float | None] = {}
    for sku in ordered_skus:
        row = stock_by_sku.get(sku, {})
        dd_stock = _opt_float(_pick(row, ("daily_demand", "demanda_diaria")))
        dd = to_decimal(dd_stock) if dd_stock is not None else daily_demand_from_sales.get(sku)
        unit_cost_e6 = _opt_e6(_pick(row, ("unit_cost", "cost", "costo_unitario"))) or cost_from_sales.get(sku)
        list_price_e6 = _opt_e6(_pick(row, ("list_price", "unit_price", "price", "precio"))) or price_from_sales.get(sku)
        uvol = _opt_float(_pick(row, ("unit_volume_m3", "volume_m3")))
        if uvol is not None:
            sku_volumes[sku] = uvol
        sku_records.append(
            SkuRecord(
                sku_id=sku,
                book_on_hand=_opt_float(_pick(row, ("on_hand", "book_on_hand", "stock", "qty_on_hand"))),
                on_order=_opt_float(_pick(row, ("on_order", "incoming_po", "en_camino"))),
                daily_demand=dd,
                demand_std_daily=_opt_float(_pick(row, ("demand_std_daily", "std_daily"))),
                reorder_point=_opt_float(_pick(row, ("reorder_point", "rop"))),
                days_since_last_sale=_opt_float(_pick(row, ("days_since_last_sale", "dias_sin_venta"))),
                unit_cost_e6=unit_cost_e6,
                list_price_e6=list_price_e6,
                shelf_life_days=_opt_float(_pick(row, ("shelf_life_days", "vida_util_dias"))),
                is_perishable=_opt_bool(_pick(row, ("is_perishable", "perecible"))),
                channel_gating_pct=_opt_float(_pick(row, ("channel_gating_pct",))) or 0.0,
                physical_count_qty=physical_by_sku.get(sku),
                book_bias_pct=bias_by_sku.get(sku),
                s4_unresolved_phantom=s4_by_sku.get(sku),
            )
        )
    return sku_records, sku_volumes


def _parse_receipt_delivery_entry(r: Mapping[str, object], sku: str) -> dict[str, object]:
    d_row: dict[str, object] = {}
    o_dt = _parse_iso_date(_pick(r, ("order_date",)))
    r_dt = _parse_iso_date(_pick(r, ("receipt_date", "delivery_date")))
    if o_dt is not None and r_dt is not None:
        d_row["lead_time_days"] = float((r_dt - o_dt).days)
        d_row["lead_time_source"] = LEAD_TIME_MEASURED
    else:
        act_lt = _opt_float(_pick(r, ("actual_lead_time_days", "lead_time_days")))
        if act_lt is not None:
            d_row["lead_time_days"] = act_lt
            src_raw = _pick(r, ("lead_time_source",))
            if src_raw is not None:
                d_row["lead_time_source"] = str(src_raw).strip().lower()
            elif _pick(r, ("actual_lead_time_days",)) is not None:
                d_row["lead_time_source"] = LEAD_TIME_MEASURED
    decl = _opt_float(_pick(r, ("declared_lead_time_days", "stated_lead_time_days")))
    if decl is not None:
        d_row["declared_lead_time_days"] = decl
    po_id = _pick(r, ("po_id", "order_id"))
    if po_id is not None:
        d_row["po_id"] = str(po_id)
    d_row["product_id"] = sku
    return d_row


def _parse_receipts_suppliers(
    receipts_rows: Sequence[Mapping[str, object]] | None,
    declared_lt_from_sales: dict[str, float],
) -> list[SupplierContractRecord]:
    if not receipts_rows:
        return [
            SupplierContractRecord(sku_id=sku, supplier_id="UNSPECIFIED", lead_time_declared=decl_lt, payment_terms_source=None)
            for sku, decl_lt in sorted(declared_lt_from_sales.items())
        ]

    by_pair: dict[tuple[str, str], list[dict[str, object]]] = defaultdict(list)
    for row in receipts_rows:
        sku_raw = _pick(row, ("product_id", "sku", "sku_id"))
        sup_raw = _pick(row, ("supplier", "supplier_id", "vendor"))
        if sku_raw is not None and sup_raw is not None:
            by_pair[(str(sku_raw).strip(), str(sup_raw).strip())].append(dict(row))

    supplier_records: list[SupplierContractRecord] = []
    for (sku, sup), rows in sorted(by_pair.items()):
        deliveries = [_parse_receipt_delivery_entry(r, sku) for r in rows]
        meta = _extract_supplier_contract_meta(rows)
        sc = score_supplier(sup, deliveries)
        is_measured = sc.lead_time_source == LEAD_TIME_MEASURED
        supplier_records.append(
            SupplierContractRecord(
                sku_id=sku,
                supplier_id=sup,
                agreed_price_e6=meta["agreed_e6"],
                moq=meta["moq"],
                order_multiple=meta["mult"],
                dpo_days=meta["dpo"],
                payment_terms_source=meta["terms_src"],
                lead_time_measured_mean=sc.avg_lead_time if is_measured else None,
                lead_time_std=sc.lead_time_std if is_measured else None,
                lead_time_p90=sc.lead_time_p90 if is_measured else None,
                lead_time_declared=sc.declared_lead_time,
                kraljic_quadrant=meta["kraljic"],
                capacity_units=meta["cap"],
                qualified_alternates=meta["alts"],
                switching_cost_e6=meta["switch_e6"],
            )
        )
    return supplier_records


def _extract_supplier_contract_meta(rows: list[dict[str, object]]) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "agreed_e6": None, "moq": None, "mult": None, "dpo": None,
        "terms_src": None, "kraljic": None, "cap": None, "alts": None, "switch_e6": None,
    }
    for r in rows:
        if meta["agreed_e6"] is None:
            meta["agreed_e6"] = _opt_e6(_pick(r, ("agreed_price", "agreed_price_usd", "contract_price")))
        if meta["moq"] is None:
            meta["moq"] = _opt_float(_pick(r, ("moq", "minimum_order_quantity")))
        if meta["mult"] is None:
            meta["mult"] = _opt_float(_pick(r, ("order_multiple", "case_pack")))
        if meta["dpo"] is None:
            meta["dpo"], meta["terms_src"] = _extract_row_dpo(r)
        if meta["kraljic"] is None:
            k_raw = _pick(r, ("kraljic_quadrant", "kraljic"))
            if k_raw is not None:
                meta["kraljic"] = str(k_raw).strip().lower()
        if meta["cap"] is None:
            meta["cap"] = _opt_float(_pick(r, ("capacity_units", "capacity")))
        if meta["alts"] is None:
            meta["alts"] = _opt_int(_pick(r, ("qualified_alternates",)))
        if meta["switch_e6"] is None:
            meta["switch_e6"] = _opt_e6(_pick(r, ("switching_cost_usd", "switching_cost")))
    return meta


def _extract_row_dpo(r: Mapping[str, object]) -> tuple[int | None, str | None]:
    dpo_raw = _pick(r, ("dpo_days",))
    if dpo_raw is not None:
        return _opt_int(dpo_raw), TERMS_STATED
    terms_raw = _pick(r, ("payment_terms",))
    if terms_raw is not None:
        _, parsed = parse_payment_terms(str(terms_raw))
        return parsed, TERMS_STATED
    return None, None


def _parse_space_records(
    space_rows: Sequence[Mapping[str, object]] | None,
    sku_volumes: dict[str, float | None],
) -> list[WarehouseSpaceRecord]:
    warehouse_records: list[WarehouseSpaceRecord] = []
    seen_locs: set[str] = set()
    for row in space_rows or ():
        sku_raw = _pick(row, ("product_id", "sku", "sku_id"))
        uvol = _opt_float(_pick(row, ("unit_volume_m3", "volume_m3")))
        if sku_raw is not None and uvol is not None:
            sku_volumes[str(sku_raw).strip()] = uvol
        loc_raw = _pick(row, ("location_id", "warehouse_id", "location"))
        used = _opt_float(_pick(row, ("used_volume_m3",)))
        avail = _opt_float(_pick(row, ("available_volume_m3",)))
        ov_e6 = _opt_e6(_pick(row, ("overflow_3pl_cost_m3_day", "overflow_3pl_cost_usd")))
        if loc_raw is not None and str(loc_raw).strip() not in seen_locs and (
            used is not None or avail is not None or ov_e6 is not None
        ):
            loc_id = str(loc_raw).strip()
            seen_locs.add(loc_id)
            warehouse_records.append(
                WarehouseSpaceRecord(
                    location_id=loc_id, used_volume_m3=used, available_volume_m3=avail,
                    overflow_3pl_cost_m3_day_e6=ov_e6,
                )
            )
    return warehouse_records


def _parse_dock_records(dock_rows: Sequence[Mapping[str, object]] | None) -> list[DockFlowRecord]:
    return [
        DockFlowRecord(
            location_id=str(_pick(row, ("location_id", "dock_id", "location")) or "MAIN").strip(),
            arrival_rate_lambda=_opt_float(_pick(row, ("arrival_rate_lambda", "lambda"))),
            exception_prob_pe=_opt_float(_pick(row, ("exception_prob_pe", "pe"))),
            service_rate_h=_opt_float(_pick(row, ("service_rate_h", "h"))),
            staff_n=_opt_int(_pick(row, ("staff_n", "n"))),
            bypass_pressure_b=_opt_float(_pick(row, ("bypass_pressure_b", "b"))),
            queue_wait_wq=_opt_float(_pick(row, ("queue_wait_wq", "wq"))),
            cv_arrival=_opt_float(_pick(row, ("cv_arrival",))),
            cv_service=_opt_float(_pick(row, ("cv_service",))),
            max_wait_limit_hours=_opt_float(_pick(row, ("max_wait_limit_hours",))),
            demurrage_cost_per_hour_e6=_opt_e6(_pick(row, ("demurrage_cost_per_hour",))),
        )
        for row in (dock_rows or ())
    ]


def _parse_cash_records(
    cash_rows: Sequence[Mapping[str, object]] | None,
) -> tuple[list[CashWeekRecord], int | None, Decimal | None]:
    cash_records: list[CashWeekRecord] = []
    budget_cap_e6: int | None = None
    wacc: Decimal | None = None
    for row in cash_rows or ():
        w_idx = _opt_int(_pick(row, ("week_index", "week", "semana")))
        if w_idx is not None:
            cash_records.append(
                CashWeekRecord(
                    week_index=w_idx,
                    committed_outflow_week_e6=_opt_e6(_pick(row, ("committed_outflow_week", "committed_outflow"))),
                    cash_cap_week_e6=_opt_e6(_pick(row, ("cash_cap_week", "cash_cap_per_week"))),
                )
            )
        if budget_cap_e6 is None:
            budget_cap_e6 = _opt_e6(_pick(row, ("budget_cap_total", "budget_cap")))
        if wacc is None:
            w_val = _opt_float(_pick(row, ("wacc_annual", "wacc")))
            if w_val is not None:
                wacc = to_decimal(w_val)
    return cash_records, budget_cap_e6, wacc


def load_level0_from_rows(
    *,
    sales_rows: Sequence[Mapping[str, object]],
    stock_rows: Sequence[Mapping[str, object]],
    receipts_rows: Sequence[Mapping[str, object]] | None = None,
    cycle_count_rows: Sequence[Mapping[str, object]] | None = None,
    space_rows: Sequence[Mapping[str, object]] | None = None,
    dock_rows: Sequence[Mapping[str, object]] | None = None,
    cash_rows: Sequence[Mapping[str, object]] | None = None,
    governance: GovernanceRecord | None = None,
    as_of_date: date | None = None,
    source_files: Sequence[str] = (),
    packaging_specs: Mapping[str, PackagingSpec] | None = None,
    sku_zone_profiles: Mapping[str, tuple[str, str, str | None]] | None = None,
    storage_zones: Sequence[StorageZone] = (),
    transport_lanes: Sequence[TransportLaneRecord] = (),
    transport_equipments: Sequence[TransportEquipment] = (),
    road_jurisdiction: str | None = None,
    comex_shipments: Sequence[ImportShipment] = (),
    customs_clocks: Sequence[CustomsClock] = (),
    observed_at_utc: datetime | None = None,
    max_age_hours: float | None = None,
    sync_skew_hours: float = 0.0,
) -> CanonicalWorldState:
    """Construye `CanonicalWorldState` en Nivel 0 con degradación honesta (2 a N tablas)."""
    qty_by_sku, daily_demand, cost_sales, price_sales, declared_lt = _parse_sales_rows(sales_rows)
    phys, bias, s4 = _parse_cycle_count_rows(cycle_count_rows)
    sku_records, sku_volumes = _build_sku_records_and_volumes(
        stock_rows, qty_by_sku, daily_demand, cost_sales, price_sales, phys, bias, s4
    )
    supplier_records = _parse_receipts_suppliers(receipts_rows, declared_lt)
    warehouse_records = _parse_space_records(space_rows, sku_volumes)
    dock_records = _parse_dock_records(dock_rows)
    cash_records, budget_cap_e6, wacc = _parse_cash_records(cash_rows)

    return CanonicalWorldState.from_records(
        skus=sku_records,
        suppliers=supplier_records,
        warehouse_spaces=warehouse_records,
        sku_volumes_m3=sku_volumes,
        packaging_specs=packaging_specs,
        sku_zone_profiles=sku_zone_profiles,
        storage_zones=storage_zones,
        dock_flows=dock_records,
        cash_weeks=cash_records,
        budget_cap_total_e6=budget_cap_e6,
        wacc_annual=wacc,
        governance=governance,
        as_of_date=as_of_date,
        source_files=source_files,
        transport_lanes=transport_lanes,
        transport_equipments=transport_equipments,
        road_jurisdiction=road_jurisdiction,
        comex_shipments=comex_shipments,
        customs_clocks=customs_clocks,
        observed_at_utc=observed_at_utc,
        max_age_hours=max_age_hours,
        sync_skew_hours=sync_skew_hours,
    )


def load_level0_from_csvs(
    sales_csv: Path | str,
    stock_csv: Path | str,
    *,
    receipts_csv: Path | str | None = None,
    cycle_counts_csv: Path | str | None = None,
    space_csv: Path | str | None = None,
    dock_csv: Path | str | None = None,
    cash_csv: Path | str | None = None,
    governance: GovernanceRecord | None = None,
    as_of_date: date | None = None,
    observed_at_utc: datetime | None = None,
    max_age_hours: float | None = None,
    sync_skew_hours: float = 0.0,
) -> CanonicalWorldState:
    """Cargador Nivel 0 desde archivos CSV en disco (desde 2 CSVs hasta N dominios)."""
    files: list[str] = [str(Path(sales_csv).name), str(Path(stock_csv).name)]
    sales_rows = _read_csv_rows(sales_csv)
    stock_rows = _read_csv_rows(stock_csv)
    receipts_rows = None
    if receipts_csv is not None:
        files.append(str(Path(receipts_csv).name))
        receipts_rows = _read_csv_rows(receipts_csv)
    cycle_count_rows = None
    if cycle_counts_csv is not None:
        files.append(str(Path(cycle_counts_csv).name))
        cycle_count_rows = _read_csv_rows(cycle_counts_csv)
    space_rows = None
    if space_csv is not None:
        files.append(str(Path(space_csv).name))
        space_rows = _read_csv_rows(space_csv)
    dock_rows = None
    if dock_csv is not None:
        files.append(str(Path(dock_csv).name))
        dock_rows = _read_csv_rows(dock_csv)
    cash_rows = None
    if cash_csv is not None:
        files.append(str(Path(cash_csv).name))
        cash_rows = _read_csv_rows(cash_csv)

    return load_level0_from_rows(
        sales_rows=sales_rows,
        stock_rows=stock_rows,
        receipts_rows=receipts_rows,
        cycle_count_rows=cycle_count_rows,
        space_rows=space_rows,
        dock_rows=dock_rows,
        cash_rows=cash_rows,
        governance=governance,
        as_of_date=as_of_date,
        source_files=files,
        observed_at_utc=observed_at_utc,
        max_age_hours=max_age_hours,
        sync_skew_hours=sync_skew_hours,
    )
