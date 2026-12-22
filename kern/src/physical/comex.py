"""Objeto 4 — ``ImportShipment`` & ``CustomsClock``: valoración OMC/CNA, doble FX y e-Comex.

Implementa:
  - Agrupación multi-SKU (``FCL``, ``LCL``, ``AIR``, ``COURIER``) conectada a ``src.import_case.ImportCase``.
  - Prorrateo exacto Hamilton (`|Δ| == 0` en ``*_e6``) en dos libros separados:
      1) **Libro Costo Inventario**: CIF aduanero real invariante al Incoterm comercial
         (OMC Art. 1/8, adiciones EXW/FCA y deducciones DAP/DDP, distinción explícita entre
         ``uninsured=True`` -> 2% teórico legal CNA Chile vs. póliza ausente -> ``NOT_EVALUABLE``)
         + Ad Valorem / TLC 0%. **El IVA aduanero jamás entra al costo de inventario.**
      2) **Libro Caja Semanal (L6)**: IVA aduanero sobre ``CIF + Ad Valorem`` + TGR + cargos
         portuarios con ``FxSnapshot`` dual (TC Aduanero mensual vs. Spot financiero).
  - Reloj portuario causal ``CustomsClock`` anclado en ``discharge_date`` (Combined vs. Split D&D,
    tramos diarios escalonados, conexión Reefer día 1, retiro directo HazMat 0 días libres,
    demora por *aforo* derivada de conflictos ``ImportCase``).
  - Umbrales e-Comex Chile post-**Ley N° 21.713** y ``BrokerHandoff`` obligatorio.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Literal

from src.import_case import Conflict, ImportCase, _parse_decimal
from src.physical.packaging import PackagingSpec, project_units
from src.physical.units import (
    FxSnapshot,
    MoneyE6,
    decimal_ctx,
    decimal_to_e6,
    e6_to_decimal,
    prorate_hamilton_e6,
    to_decimal,
)

FreightMode = Literal["FCL", "LCL", "AIR", "COURIER"]
CustomsRegimeKind = Literal[
    "SIMPLIFIED_LOW_VALUE_LE_500",
    "SIMPLIFIED_COURIER_DIPS",
    "FORMAL_DIN",
    "FORMAL_DIN_RESTRICTED",
]
_ZERO = Decimal("0")
_THOUSAND = Decimal("1000")
_GOODS_ORIGIN_INCOTERMS = frozenset({"EXW", "FCA"})
_FOB_INCOTERMS = frozenset({"FOB", "FAS"})
_CFR_INCOTERMS = frozenset({"CFR", "CPT"})
_CIF_INCOTERMS = frozenset({"CIF", "CIP"})
_DAP_INCOTERMS = frozenset({"DAP", "DPU"})
_DDP_INCOTERMS = frozenset({"DDP"})
_ALL_KNOWN_INCOTERMS = (
    _GOODS_ORIGIN_INCOTERMS
    | _FOB_INCOTERMS
    | _CFR_INCOTERMS
    | _CIF_INCOTERMS
    | _DAP_INCOTERMS
    | _DDP_INCOTERMS
)


def _nonneg_int(val: int, label: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ValueError(f"{label} debe ser entero >= 0, recibido {val!r}")
    return int(val)


def _pos_int(val: int, label: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 1:
        raise ValueError(f"{label} debe ser entero >= 1, recibido {val!r}")
    return int(val)


def _nonneg_dec(val: Decimal | int | float | str, label: str) -> Decimal:
    d = to_decimal(val)
    if d < _ZERO:
        raise ValueError(f"{label} debe ser >= 0, recibido {val!r}")
    return d


def _round_e6(dec: Decimal) -> int:
    return int(dec.to_integral_value(rounding=ROUND_HALF_EVEN))


@dataclass(frozen=True)
class PortFeeBracket:
    """Tramo diario escalonado de estadía / almacenaje / detención en micro-unidades ``*_e6``."""

    from_day: int
    to_day: int | None
    daily_rate_e6: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "from_day", _pos_int(self.from_day, "from_day"))
        if self.to_day is not None:
            object.__setattr__(self, "to_day", _pos_int(self.to_day, "to_day"))
            if self.to_day < self.from_day:
                raise ValueError(f"to_day ({self.to_day}) < from_day ({self.from_day})")
        object.__setattr__(self, "daily_rate_e6", _nonneg_int(self.daily_rate_e6, "daily_rate_e6"))


def _validate_brackets(brackets: Sequence[PortFeeBracket], label: str) -> None:
    ordered = sorted(brackets, key=lambda b: b.from_day)
    for i in range(len(ordered) - 1):
        cur, nxt = ordered[i], ordered[i + 1]
        if cur.to_day is None or cur.to_day >= nxt.from_day:
            raise ValueError(f"{label}: tramos solapados o abiertos antes del fin ({cur} vs {nxt})")


def _eval_bracket_days(
    chargeable_days: int,
    brackets: Sequence[PortFeeBracket],
    equipment_count: int,
) -> int | None:
    if chargeable_days <= 0:
        return 0
    if not brackets:
        return None
    ordered = sorted(brackets, key=lambda b: b.from_day)
    daily_sum = 0
    for day in range(1, chargeable_days + 1):
        rate: int | None = None
        for b in ordered:
            if b.from_day <= day and (b.to_day is None or day <= b.to_day):
                rate = b.daily_rate_e6
                break
        if rate is None:
            return None
        daily_sum += rate
    return daily_sum * equipment_count


@dataclass(frozen=True)
class PortClockEvaluation:
    """Resultado determinista del reloj portuario ``CustomsClock``."""

    clock_id: str
    status: Literal["PASSED", "VIOLATIONS", "NOT_EVALUABLE"]
    currency: str
    demurrage_days: int
    detention_days: int
    storage_days: int
    reefer_plugin_days: int
    demurrage_e6: int | None
    detention_e6: int | None
    storage_e6: int | None
    reefer_plugin_e6: int | None
    total_e6: int | None
    missing_columns: tuple[str, ...] = ()
    detail: str = ""


@dataclass(frozen=True)
class CustomsClock:
    """Reloj portuario no lineal anclado en ``discharge_date`` (no en ``ETA``)."""

    clock_id: str
    eta_date: date
    discharge_date: date | None
    free_days_demurrage: int = 0
    combined_dd: bool = False
    free_days_detention: int | None = None
    free_days_storage: int | None = None
    demurrage_brackets: tuple[PortFeeBracket, ...] = ()
    detention_brackets: tuple[PortFeeBracket, ...] = ()
    storage_brackets: tuple[PortFeeBracket, ...] = ()
    is_reefer: bool = False
    reefer_plugin_free_days: int = 0
    reefer_plugin_daily_rate_e6: int | None = None
    is_hazmat_direct_discharge: bool = False
    currency: str = "USD"
    inclusive_calendar_days: bool = False
    reefer_fixed_connect_fee_e6: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "free_days_demurrage", _nonneg_int(self.free_days_demurrage, "free_days_demurrage"))
        object.__setattr__(self, "reefer_plugin_free_days", _nonneg_int(self.reefer_plugin_free_days, "reefer_plugin_free_days"))
        object.__setattr__(
            self,
            "reefer_fixed_connect_fee_e6",
            _nonneg_int(self.reefer_fixed_connect_fee_e6, "reefer_fixed_connect_fee_e6"),
        )
        _validate_brackets(self.demurrage_brackets, "demurrage_brackets")
        _validate_brackets(self.detention_brackets, "detention_brackets")
        _validate_brackets(self.storage_brackets, "storage_brackets")

    def _span_days(self, start: date, end: date) -> int:
        if end < start:
            return 0
        diff = (end - start).days
        return diff + 1 if self.inclusive_calendar_days else diff

    def evaluate(
        self,
        gate_out_date: date | None,
        empty_return_date: date | None = None,
        *,
        equipment_count: int = 1,
        aforo_delay_days: int = 0,
    ) -> PortClockEvaluation:
        eq_count = _pos_int(equipment_count, "equipment_count")
        missing: list[str] = []
        if self.discharge_date is None:
            missing.append("discharge_date")
        if gate_out_date is None:
            missing.append("gate_out_date")
        if missing:
            return PortClockEvaluation(
                self.clock_id, "NOT_EVALUABLE", self.currency, 0, 0, 0, 0, None, None, None, None, None,
                tuple(missing), "Falta fecha efectiva de descarga o retiro para evaluar reloj portuario.",
            )
        assert self.discharge_date is not None and gate_out_date is not None
        eff_gate_out = gate_out_date + timedelta(days=max(0, aforo_delay_days))
        elapsed_port = self._span_days(self.discharge_date, eff_gate_out)
        eff_free_dem = 0 if self.is_hazmat_direct_discharge else self.free_days_demurrage

        if self.combined_dd and empty_return_date is not None:
            eff_end = max(eff_gate_out, empty_return_date + timedelta(days=max(0, aforo_delay_days)))
            dd_span = self._span_days(self.discharge_date, eff_end)
            dem_days = max(0, dd_span - eff_free_dem)
            det_days = 0
        else:
            dem_days = max(0, elapsed_port - eff_free_dem)
            det_span = max(0, (empty_return_date - eff_gate_out).days) if empty_return_date is not None else 0
            det_free = 0 if self.is_hazmat_direct_discharge else (self.free_days_detention or 0)
            det_days = max(0, det_span - det_free)

        st_free = (
            0
            if self.is_hazmat_direct_discharge
            else (eff_free_dem if self.free_days_storage is None else max(0, self.free_days_storage))
        )
        st_days = max(0, elapsed_port - st_free) if self.storage_brackets else 0
        plugin_days = max(0, elapsed_port - self.reefer_plugin_free_days) if self.is_reefer else 0

        dem_e6 = _eval_bracket_days(dem_days, self.demurrage_brackets, eq_count)
        det_e6 = _eval_bracket_days(det_days, self.detention_brackets, eq_count)
        st_e6 = _eval_bracket_days(st_days, self.storage_brackets, eq_count) if self.storage_brackets else 0
        plugin_e6 = self._eval_plugin(plugin_days, elapsed_port, eq_count)

        missing_rates: list[str] = []
        if dem_days > 0 and dem_e6 is None:
            missing_rates.append("demurrage_brackets")
        if det_days > 0 and det_e6 is None:
            missing_rates.append("detention_brackets")
        if st_days > 0 and st_e6 is None:
            missing_rates.append("storage_brackets")
        if plugin_days > 0 and plugin_e6 is None:
            missing_rates.append("reefer_plugin_daily_rate_e6")
        if missing_rates:
            return PortClockEvaluation(
                self.clock_id, "NOT_EVALUABLE", self.currency, dem_days, det_days, st_days, plugin_days,
                dem_e6, det_e6, st_e6, plugin_e6, None, tuple(missing_rates),
                "Días portuarios sobre LFD sin tarifario por tramo declarado.",
            )

        assert dem_e6 is not None and det_e6 is not None and st_e6 is not None and plugin_e6 is not None
        total_e6 = dem_e6 + det_e6 + st_e6 + plugin_e6
        status: Literal["PASSED", "VIOLATIONS"] = "VIOLATIONS" if total_e6 > 0 else "PASSED"
        return PortClockEvaluation(
            self.clock_id, status, self.currency, dem_days, det_days, st_days, plugin_days,
            dem_e6, det_e6, st_e6, plugin_e6, total_e6, (),
            f"Reloj {self.clock_id}: {dem_days}d demurrage, {det_days}d detention, {plugin_days}d reefer plug-in.",
        )

    def _eval_plugin(self, plugin_days: int, elapsed_port: int, eq_count: int) -> int | None:
        if not self.is_reefer or elapsed_port <= 0:
            return 0
        fixed_e6 = self.reefer_fixed_connect_fee_e6 * eq_count
        if plugin_days <= 0:
            return fixed_e6
        if self.reefer_plugin_daily_rate_e6 is None:
            return None
        return fixed_e6 + (plugin_days * self.reefer_plugin_daily_rate_e6 * eq_count)


@dataclass(frozen=True)
class CustomsThresholdRule:
    """Reglas tributarias e-Comex / aduaneras (preset Ley N° 21.713 + CNA Chile)."""

    jurisdiction_code: str = "cl"
    low_value_simplified_cap_fob_e6: int = 500_000_000
    formal_din_threshold_fob_e6: int = 3_000_000_000
    low_value_ad_valorem_exempt: bool = True
    low_value_vat_applies: bool = True
    default_ad_valorem_rate: Decimal = Decimal("0.06")
    customs_vat_rate: Decimal = Decimal("0.19")
    theoretical_insurance_rate: Decimal = Decimal("0.02")
    statutory_citation: str = "Ley N° 21.713 / Compendio de Normas Aduaneras Chile Cap. II"

    def __post_init__(self) -> None:
        object.__setattr__(self, "default_ad_valorem_rate", _nonneg_dec(self.default_ad_valorem_rate, "default_ad_valorem_rate"))
        object.__setattr__(self, "customs_vat_rate", _nonneg_dec(self.customs_vat_rate, "customs_vat_rate"))
        object.__setattr__(self, "theoretical_insurance_rate", _nonneg_dec(self.theoretical_insurance_rate, "theoretical_insurance_rate"))


CL_LEY_21713_RULE = CustomsThresholdRule()


@dataclass(frozen=True)
class ShipmentLine:
    """Línea SKU dentro de un embarque multi-SKU ``ImportShipment``."""

    sku_id: str
    qty: Decimal
    invoice_unit_price_e6: int
    gross_weight_kg: Decimal | None = None
    volume_m3: Decimal | None = None
    chargeable_weight_kg: Decimal | None = None
    packaging: PackagingSpec | None = None
    hs_code: str | None = None
    duty_rate: Decimal | None = None
    tlc_origin_certified: bool = False
    requires_sanitary_clearance: bool = False
    sanitary_authority: str = ""
    is_hazmat: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "qty", _nonneg_dec(self.qty, "qty"))
        object.__setattr__(self, "invoice_unit_price_e6", _nonneg_int(self.invoice_unit_price_e6, "invoice_unit_price_e6"))
        if self.gross_weight_kg is not None:
            object.__setattr__(self, "gross_weight_kg", _nonneg_dec(self.gross_weight_kg, "gross_weight_kg"))
        if self.volume_m3 is not None:
            object.__setattr__(self, "volume_m3", _nonneg_dec(self.volume_m3, "volume_m3"))
        if self.chargeable_weight_kg is not None:
            object.__setattr__(self, "chargeable_weight_kg", _nonneg_dec(self.chargeable_weight_kg, "chargeable_weight_kg"))
        if self.duty_rate is not None:
            object.__setattr__(self, "duty_rate", _nonneg_dec(self.duty_rate, "duty_rate"))


@dataclass(frozen=True)
class BrokerHandoff:
    """Compuerta explícita de derivación a Agente de Aduanas (jamás auto-declara DIN)."""

    required: bool
    regime: CustomsRegimeKind
    reasons: tuple[str, ...]
    missing_hs_skus: tuple[str, ...]
    restricted_skus: tuple[str, ...]
    unresolved_doc_conflicts: tuple[Conflict, ...]


@dataclass(frozen=True)
class LineValuation:
    """Desglose exacto por línea SKU en moneda del embarque y en ``reporting_currency``."""

    sku_id: str
    qty: Decimal
    fob_e6: int
    freight_e6: int
    cif_insurance_e6: int
    actual_insurance_e6: int
    cif_e6: int
    local_charges_e6: int
    port_charges_e6: int
    broker_fee_e6: int
    ad_valorem_e6: int
    customs_vat_e6: int
    inventory_landed_cost_e6: int
    inventory_landed_unit_e6: int | None
    customs_vat_cash_outflow_e6: int
    ad_valorem_cash_outflow_e6: int


@dataclass(frozen=True)
class ImportShipmentValuation:
    """Resultado completo e inmutable de valoración aduanera y caja Comex."""

    shipment_id: str
    status: Literal["PASSED", "NOT_EVALUABLE"]
    reporting_currency: str
    shipment_currency: str
    regime: CustomsRegimeKind
    fob_total_e6: int | None
    freight_total_e6: int | None
    cif_insurance_total_e6: int | None
    actual_insurance_total_e6: int | None
    cif_total_e6: int | None
    ad_valorem_total_e6: int | None
    customs_vat_cash_outflow_e6: int | None
    tgr_total_cash_e6: int | None
    inventory_landed_cost_e6: int | None
    port_charges_e6: int | None
    total_cash_outflow_e6: int | None
    theoretical_insurance_applied: bool
    proration_conservation_delta_e6: int
    lines: tuple[LineValuation, ...]
    broker_handoff: BrokerHandoff | None
    port_clock: PortClockEvaluation | None
    missing_columns: tuple[str, ...] = ()


@dataclass(frozen=True)
class ImportShipment:
    """Embarque internacional multi-SKU conectado a ``ImportCase`` y ``CustomsClock``."""

    shipment_id: str
    mode: FreightMode
    incoterm: str
    currency: str = "USD"
    lines: tuple[ShipmentLine, ...] = ()
    international_freight_e6: int | None = None
    international_insurance_e6: int | None = None
    uninsured: bool = False
    origin_precarriage_e6: int = 0
    post_import_inland_deduction_e6: int = 0
    post_import_duties_included_e6: int = 0
    destination_local_charges: MoneyE6 | None = None
    broker_fee: MoneyE6 | None = None
    fx: FxSnapshot | None = None
    clearance_week: int | None = None
    customs_clock: CustomsClock | None = None
    threshold_rule: CustomsThresholdRule = CL_LEY_21713_RULE
    import_case: ImportCase | None = None
    aforo_delay_days_on_conflict: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.shipment_id, str) or not self.shipment_id.strip():
            raise ValueError(f"shipment_id inválido: {self.shipment_id!r}")
        object.__setattr__(self, "incoterm", self.incoterm.strip().upper())
        object.__setattr__(self, "currency", self.currency.strip().upper())
        object.__setattr__(self, "origin_precarriage_e6", _nonneg_int(self.origin_precarriage_e6, "origin_precarriage_e6"))
        object.__setattr__(
            self, "post_import_inland_deduction_e6", _nonneg_int(self.post_import_inland_deduction_e6, "post_import_inland_deduction_e6")
        )
        object.__setattr__(
            self, "post_import_duties_included_e6", _nonneg_int(self.post_import_duties_included_e6, "post_import_duties_included_e6")
        )


def reconcile_shipment_with_case(shipment: ImportShipment) -> tuple[Conflict, ...]:
    """Combina conflictos de ``ImportCase`` con descalces de cantidad/peso del embarque."""
    if shipment.import_case is None:
        return ()
    conflicts = list(shipment.import_case.conflicts)
    unified = shipment.import_case.unified
    if "total_qty" in unified and shipment.lines:
        try:
            case_qty = to_decimal(unified["total_qty"].replace(",", ""))
            ship_qty = sum((line.qty for line in shipment.lines), _ZERO)
            if case_qty != ship_qty:
                conflicts.append(
                    Conflict("total_qty", (("import_case", str(case_qty)), ("shipment", str(ship_qty))), "shipment total_qty differs from ImportCase")
                )
        except ValueError:
            pass
    return tuple(conflicts)


def _line_phys_weight(line: ShipmentLine, mode: FreightMode) -> tuple[Decimal | None, list[str]]:
    ctx = decimal_ctx()
    gross = line.gross_weight_kg
    vol = line.volume_m3
    if (gross is None or vol is None) and line.packaging is not None:
        proj = project_units(line.packaging, line.qty)
        gross = gross if gross is not None else proj.gross_mass_kg
        vol = vol if vol is not None else (proj.discrete_pallet_envelope_m3 or proj.discrete_cases_volume_m3)

    if mode in ("AIR", "COURIER"):
        if line.chargeable_weight_kg is not None:
            return line.chargeable_weight_kg, []
        if gross is None:
            return None, ["line_gross_weight_kg", "line_volume_m3"]
        if vol is None:
            return gross, []
        divisor = Decimal("6000") if mode == "AIR" else Decimal("5000")
        vol_kg = ctx.divide(ctx.multiply(vol, Decimal("1000000")), divisor)
        return max(gross, vol_kg), []

    if gross is None:
        return None, ["line_gross_weight_kg", "line_volume_m3"]
    if vol is None:
        return ctx.divide(gross, _THOUSAND), []
    return max(ctx.divide(gross, _THOUSAND), vol), []


def _to_rep_spot(money: MoneyE6, rep_curr: str, fx: FxSnapshot | None) -> int:
    if money.currency == rep_curr:
        return money.amount_e6
    assert fx is not None
    return fx.convert_spot_e6(money, rep_curr).amount_e6


def _to_rep_customs(money: MoneyE6, rep_curr: str, fx: FxSnapshot | None) -> int:
    if money.currency == rep_curr:
        return money.amount_e6
    assert fx is not None
    return fx.convert_customs_e6(money, rep_curr).amount_e6


def _normalize_fob_total(
    shipment: ImportShipment, invoice_goods_e6: int
) -> tuple[int | None, list[str]]:
    term = shipment.incoterm
    if term not in _ALL_KNOWN_INCOTERMS:
        return None, ["unknown_incoterm"]
    if term in _GOODS_ORIGIN_INCOTERMS:
        return invoice_goods_e6 + shipment.origin_precarriage_e6, []
    if term in _FOB_INCOTERMS:
        return invoice_goods_e6, []
    if shipment.international_freight_e6 is None:
        return None, ["international_freight_e6"]
    if term in _CFR_INCOTERMS:
        fob_e6 = invoice_goods_e6 - shipment.international_freight_e6
    elif shipment.international_insurance_e6 is None and not shipment.uninsured:
        return None, ["international_insurance_e6"]
    else:
        ins_ded = shipment.international_insurance_e6 or 0
        deduction = shipment.international_freight_e6 + ins_ded
        if term in _DAP_INCOTERMS:
            deduction += shipment.post_import_inland_deduction_e6
        elif term in _DDP_INCOTERMS:
            deduction += shipment.post_import_inland_deduction_e6 + shipment.post_import_duties_included_e6
        fob_e6 = invoice_goods_e6 - deduction
    if fob_e6 < 0:
        return None, ["inconsistent_cif_vs_freight_insurance"]
    return fob_e6, []


def _classify_regime_and_handoff(
    shipment: ImportShipment,
    fob_usd_e6: int,
    conflicts: tuple[Conflict, ...],
) -> BrokerHandoff:
    rule = shipment.threshold_rule
    restricted = tuple(line.sku_id for line in shipment.lines if line.requires_sanitary_clearance or line.is_hazmat)
    missing_hs = tuple(line.sku_id for line in shipment.lines if not (line.hs_code and line.hs_code.strip()))
    reasons: list[str] = []

    if restricted:
        regime: CustomsRegimeKind = "FORMAL_DIN_RESTRICTED"
        reasons.append(f"mercancía regulada/HazMat requiere visto bueno y DIN formal ({', '.join(restricted)})")
    elif fob_usd_e6 > rule.formal_din_threshold_fob_e6:
        regime = "FORMAL_DIN"
        reasons.append(f"FOB USD ${e6_to_decimal(fob_usd_e6):,.2f} supera umbral DIN formal (${e6_to_decimal(rule.formal_din_threshold_fob_e6):,.2f})")
    elif fob_usd_e6 <= rule.low_value_simplified_cap_fob_e6 and shipment.mode == "COURIER":
        regime = "SIMPLIFIED_LOW_VALUE_LE_500"
    elif shipment.mode == "COURIER":
        regime = "SIMPLIFIED_COURIER_DIPS"
    else:
        regime = "FORMAL_DIN"
        reasons.append(f"embarque {shipment.mode} requiere tramitación DIN por agente de aduanas")

    if missing_hs:
        reasons.append(f"clasificación arancelaria HS pendiente para {', '.join(missing_hs)}")
    if conflicts:
        reasons.append(f"{len(conflicts)} conflicto(s) documental(es) en ImportCase")
    untrusted_ai = shipment.import_case is not None and shipment.import_case.taint_status == "UNTRUSTED_AI"
    if untrusted_ai:
        reasons.append("extracción documental AI sin verificación cruzada completa (taint=UNTRUSTED_AI)")

    req = (
        regime in ("FORMAL_DIN", "FORMAL_DIN_RESTRICTED")
        or bool(missing_hs)
        or bool(conflicts)
        or untrusted_ai
    )
    return BrokerHandoff(
        required=req,
        regime=regime,
        reasons=tuple(reasons),
        missing_hs_skus=missing_hs,
        restricted_skus=restricted,
        unresolved_doc_conflicts=conflicts,
    )


def _check_missing_currencies(
    shipment: ImportShipment,
    rep_curr: str,
    port_curr: str | None,
) -> list[str]:
    needed: set[str] = {shipment.currency, rep_curr}
    if shipment.destination_local_charges is not None:
        needed.add(shipment.destination_local_charges.currency)
    if shipment.broker_fee is not None:
        needed.add(shipment.broker_fee.currency)
    if port_curr is not None:
        needed.add(port_curr)
    if len(needed) > 1 and shipment.fx is None:
        return ["fx_customs_rate", "fx_spot_rate"]
    return []


def _unevaluable_valuation(
    shipment: ImportShipment,
    rep_curr: str,
    missing: Sequence[str],
    port_eval: PortClockEvaluation | None,
) -> ImportShipmentValuation:
    return ImportShipmentValuation(
        shipment_id=shipment.shipment_id,
        status="NOT_EVALUABLE",
        reporting_currency=rep_curr,
        shipment_currency=shipment.currency,
        regime="FORMAL_DIN",
        fob_total_e6=None,
        freight_total_e6=None,
        cif_insurance_total_e6=None,
        actual_insurance_total_e6=None,
        cif_total_e6=None,
        ad_valorem_total_e6=None,
        customs_vat_cash_outflow_e6=None,
        tgr_total_cash_e6=None,
        inventory_landed_cost_e6=None,
        port_charges_e6=None,
        total_cash_outflow_e6=None,
        theoretical_insurance_applied=False,
        proration_conservation_delta_e6=0,
        lines=(),
        broker_handoff=None,
        port_clock=port_eval,
        missing_columns=tuple(dict.fromkeys(missing)),
    )


def _has_positive_phys_charges(
    shipment: ImportShipment, port_eval: PortClockEvaluation | None
) -> bool:
    return bool(
        (shipment.international_freight_e6 or 0) > 0
        or (shipment.destination_local_charges is not None and shipment.destination_local_charges.amount_e6 > 0)
        or (shipment.broker_fee is not None and shipment.broker_fee.amount_e6 > 0)
        or (port_eval is not None and (port_eval.total_e6 or 0) > 0)
    )


def _build_line_valuations(
    shipment: ImportShipment,
    rep_curr: str,
    regime: CustomsRegimeKind,
    fob_alloc: dict[str, int],
    freight_alloc: dict[str, int],
    cif_ins_alloc: dict[str, int],
    actual_ins_alloc: dict[str, int],
    local_alloc: dict[str, int],
    port_alloc: dict[str, int],
    broker_alloc: dict[str, int],
) -> tuple[list[LineValuation], int]:
    ctx = decimal_ctx()
    rule = shipment.threshold_rule
    fx = shipment.fx
    out: list[LineValuation] = []
    vat_exempt_zero_av = (regime == "SIMPLIFIED_LOW_VALUE_LE_500") and rule.low_value_ad_valorem_exempt

    cifs: dict[str, int] = {}
    av_weights: list[tuple[str, Decimal]] = []
    exact_av_sum = _ZERO
    line_keys = [f"{idx}:{line.sku_id}" for idx, line in enumerate(shipment.lines)]
    for lkey, line in zip(line_keys, shipment.lines):
        cif_sc = fob_alloc[lkey] + freight_alloc[lkey] + cif_ins_alloc[lkey]
        cifs[lkey] = cif_sc
        duty_rate = (
            _ZERO
            if (vat_exempt_zero_av or line.tlc_origin_certified)
            else (line.duty_rate if line.duty_rate is not None else rule.default_ad_valorem_rate)
        )
        av_exact = ctx.multiply(Decimal(cif_sc), duty_rate)
        exact_av_sum = ctx.add(exact_av_sum, av_exact)
        av_weights.append((lkey, av_exact))

    total_av_sc = _round_e6(exact_av_sum)
    av_alloc = prorate_hamilton_e6(total_av_sc, av_weights) if total_av_sc > 0 else {lkey: 0 for lkey in line_keys}

    vat_applies = regime != "SIMPLIFIED_LOW_VALUE_LE_500" or rule.low_value_vat_applies
    vat_weights = [(lkey, Decimal(cifs[lkey] + av_alloc[lkey])) for lkey in line_keys]
    total_cif_plus_av_sc = sum(w for _, w in vat_weights)
    total_vat_sc = _round_e6(ctx.multiply(total_cif_plus_av_sc, rule.customs_vat_rate)) if vat_applies else 0
    vat_alloc = prorate_hamilton_e6(total_vat_sc, vat_weights) if total_vat_sc > 0 else {lkey: 0 for lkey in line_keys}

    for lkey, line in zip(line_keys, shipment.lines):
        fob_sc = fob_alloc[lkey]
        fr_sc = freight_alloc[lkey]
        c_ins_sc = cif_ins_alloc[lkey]
        a_ins_sc = actual_ins_alloc[lkey]
        cif_sc = cifs[lkey]
        av_sc = av_alloc[lkey]
        vat_sc = vat_alloc[lkey]

        fob_rep = _to_rep_spot(MoneyE6(fob_sc, shipment.currency), rep_curr, fx)
        fr_rep = _to_rep_spot(MoneyE6(fr_sc, shipment.currency), rep_curr, fx)
        a_ins_rep = _to_rep_spot(MoneyE6(a_ins_sc, shipment.currency), rep_curr, fx)
        av_rep = _to_rep_customs(MoneyE6(av_sc, shipment.currency), rep_curr, fx)
        vat_rep = _to_rep_customs(MoneyE6(vat_sc, shipment.currency), rep_curr, fx)
        loc_rep = local_alloc[lkey]
        port_rep = port_alloc[lkey]
        brk_rep = broker_alloc[lkey]

        # Libro Costo Inventario: SIN IVA aduanero ni seguro teórico ficticio
        inv_cost = fob_rep + fr_rep + a_ins_rep + loc_rep + port_rep + brk_rep + av_rep
        inv_unit = _round_e6(ctx.divide(Decimal(inv_cost), line.qty)) if line.qty > _ZERO else None
        out.append(
            LineValuation(
                sku_id=line.sku_id,
                qty=line.qty,
                fob_e6=fob_sc,
                freight_e6=fr_sc,
                cif_insurance_e6=c_ins_sc,
                actual_insurance_e6=a_ins_sc,
                cif_e6=cif_sc,
                local_charges_e6=loc_rep,
                port_charges_e6=port_rep,
                broker_fee_e6=brk_rep,
                ad_valorem_e6=av_sc,
                customs_vat_e6=vat_sc,
                inventory_landed_cost_e6=inv_cost,
                inventory_landed_unit_e6=inv_unit,
                customs_vat_cash_outflow_e6=vat_rep,
                ad_valorem_cash_outflow_e6=av_rep,
            )
        )

    delta = (
        (sum(fob_alloc.values()) - sum(x.fob_e6 for x in out))
        + (sum(freight_alloc.values()) - sum(x.freight_e6 for x in out))
        + (sum(cif_ins_alloc.values()) - sum(x.cif_insurance_e6 for x in out))
        + (sum(local_alloc.values()) - sum(x.local_charges_e6 for x in out))
        + (sum(port_alloc.values()) - sum(x.port_charges_e6 for x in out))
        + (sum(broker_alloc.values()) - sum(x.broker_fee_e6 for x in out))
    )
    return out, abs(delta)


def valuate_shipment(
    shipment: ImportShipment,
    *,
    gate_out_date: date | None = None,
    empty_return_date: date | None = None,
    equipment_count: int = 1,
    reporting_currency: str | None = None,
) -> ImportShipmentValuation:
    """Valúa ``ImportShipment`` en moneda dual, OMC Art. 1/8, dos libros y reloj portuario."""
    rep_curr = (reporting_currency or shipment.currency).strip().upper()
    conflicts = reconcile_shipment_with_case(shipment)
    aforo_days = shipment.aforo_delay_days_on_conflict if conflicts else 0

    port_eval: PortClockEvaluation | None = None
    if shipment.customs_clock is not None and (gate_out_date is not None or shipment.customs_clock.discharge_date is not None):
        port_eval = shipment.customs_clock.evaluate(
            gate_out_date, empty_return_date, equipment_count=equipment_count, aforo_delay_days=aforo_days
        )

    missing: list[str] = []
    if not shipment.lines:
        missing.append("shipment_lines")
    if shipment.international_freight_e6 is None:
        missing.append("international_freight_e6")
    if shipment.international_insurance_e6 is None and not shipment.uninsured:
        missing.append("international_insurance_e6")
    if port_eval is not None and port_eval.status == "NOT_EVALUABLE":
        missing.extend(port_eval.missing_columns)
    missing.extend(
        _check_missing_currencies(shipment, rep_curr, port_eval.currency if port_eval is not None else None)
    )

    phys_weights: list[tuple[str, Decimal]] = []
    inv_weights: list[tuple[str, Decimal]] = []
    invoice_goods_e6 = 0
    for idx, line in enumerate(shipment.lines):
        lkey = f"{idx}:{line.sku_id}"
        pw, p_miss = _line_phys_weight(line, shipment.mode)
        missing.extend(p_miss)
        if pw is not None:
            phys_weights.append((lkey, pw))
        line_inv_e6 = _round_e6(decimal_ctx().multiply(line.qty, Decimal(line.invoice_unit_price_e6)))
        invoice_goods_e6 += line_inv_e6
        inv_weights.append((lkey, Decimal(max(1, line_inv_e6))))

    if (
        not missing
        and phys_weights
        and sum((w for _, w in phys_weights), _ZERO) <= _ZERO
        and _has_positive_phys_charges(shipment, port_eval)
    ):
        missing.append("line_gross_weight_kg")

    fob_total_e6, fob_miss = _normalize_fob_total(shipment, invoice_goods_e6)
    missing.extend(fob_miss)
    if missing or fob_total_e6 is None:
        return _unevaluable_valuation(shipment, rep_curr, missing, port_eval)

    assert shipment.international_freight_e6 is not None
    theoretical_applied = shipment.international_insurance_e6 is None and shipment.uninsured
    if shipment.international_insurance_e6 is not None:
        cif_ins_e6 = shipment.international_insurance_e6
        actual_ins_e6 = shipment.international_insurance_e6
    else:
        cif_ins_e6 = _round_e6(
            decimal_ctx().multiply(Decimal(fob_total_e6), shipment.threshold_rule.theoretical_insurance_rate)
        )
        actual_ins_e6 = 0

    fob_alloc = prorate_hamilton_e6(fob_total_e6, inv_weights)
    fob_weights = [(k, Decimal(max(1, fob_alloc[k]))) for k in fob_alloc]
    freight_alloc = prorate_hamilton_e6(shipment.international_freight_e6, phys_weights)
    cif_ins_alloc = prorate_hamilton_e6(cif_ins_e6, fob_weights)
    actual_ins_alloc = prorate_hamilton_e6(actual_ins_e6, fob_weights)

    local_rep = _to_rep_spot(shipment.destination_local_charges, rep_curr, shipment.fx) if shipment.destination_local_charges else 0
    broker_rep = _to_rep_spot(shipment.broker_fee, rep_curr, shipment.fx) if shipment.broker_fee else 0
    port_rep = _to_rep_spot(MoneyE6(port_eval.total_e6 or 0, port_eval.currency), rep_curr, shipment.fx) if (port_eval is not None and port_eval.total_e6) else 0

    local_alloc = prorate_hamilton_e6(local_rep, phys_weights)
    port_alloc = prorate_hamilton_e6(port_rep, phys_weights)
    broker_alloc = prorate_hamilton_e6(broker_rep, phys_weights)

    fob_usd_e6 = _to_rep_customs(MoneyE6(fob_total_e6, shipment.currency), "USD", shipment.fx) if (shipment.currency == "USD" or (shipment.fx and "USD" in (shipment.fx.base_currency, shipment.fx.quote_currency))) else fob_total_e6
    handoff = _classify_regime_and_handoff(shipment, fob_usd_e6, conflicts)

    line_vals, proration_delta = _build_line_valuations(
        shipment, rep_curr, handoff.regime, fob_alloc, freight_alloc, cif_ins_alloc, actual_ins_alloc, local_alloc, port_alloc, broker_alloc
    )
    av_total_sc = sum(lv.ad_valorem_e6 for lv in line_vals)
    vat_total_rep = sum(lv.customs_vat_cash_outflow_e6 for lv in line_vals)
    av_total_rep = sum(lv.ad_valorem_cash_outflow_e6 for lv in line_vals)
    inv_total_rep = sum(lv.inventory_landed_cost_e6 for lv in line_vals)
    tgr_total_rep = av_total_rep + vat_total_rep
    total_cash_rep = inv_total_rep + vat_total_rep

    return ImportShipmentValuation(
        shipment_id=shipment.shipment_id,
        status="PASSED",
        reporting_currency=rep_curr,
        shipment_currency=shipment.currency,
        regime=handoff.regime,
        fob_total_e6=fob_total_e6,
        freight_total_e6=shipment.international_freight_e6,
        cif_insurance_total_e6=cif_ins_e6,
        actual_insurance_total_e6=actual_ins_e6,
        cif_total_e6=fob_total_e6 + shipment.international_freight_e6 + cif_ins_e6,
        ad_valorem_total_e6=av_total_sc,
        customs_vat_cash_outflow_e6=vat_total_rep,
        tgr_total_cash_e6=tgr_total_rep,
        inventory_landed_cost_e6=inv_total_rep,
        port_charges_e6=port_rep,
        total_cash_outflow_e6=total_cash_rep,
        theoretical_insurance_applied=theoretical_applied,
        proration_conservation_delta_e6=proration_delta,
        lines=tuple(line_vals),
        broker_handoff=handoff,
        port_clock=port_eval,
        missing_columns=(),
    )


def _line_from_case_item(
    row: dict,
    *,
    idx: int,
    fallback_hs: str | None,
    tlc_ok: bool,
    only_one_line: bool,
    case_gross: Decimal | None,
    case_cbm: Decimal | None,
) -> ShipmentLine | None:
    sku_id = str(row.get("sku") or row.get("sku_id") or row.get("description") or f"LINE-{idx + 1}").strip()
    qty = _parse_decimal(row.get("qty", row.get("quantity")))
    if qty is None or qty <= _ZERO:
        return None
    unit_price = _parse_decimal(row.get("unit_price", row.get("price")))
    if unit_price is None:
        lt = _parse_decimal(row.get("line_total", row.get("amount", row.get("total"))))
        if lt is not None:
            unit_price = decimal_ctx().divide(lt, qty)
    if unit_price is None or unit_price < _ZERO:
        return None
    gross_d = _parse_decimal(row.get("gross_weight", row.get("gross_weight_kg")))
    vol_d = _parse_decimal(row.get("cbm", row.get("volume_m3")))
    if only_one_line:
        gross_d = gross_d if gross_d is not None else case_gross
        vol_d = vol_d if vol_d is not None else case_cbm
    hs_raw = row.get("hs_code")
    hs = str(hs_raw).strip() if hs_raw else fallback_hs
    return ShipmentLine(
        sku_id=sku_id,
        qty=qty,
        invoice_unit_price_e6=decimal_to_e6(unit_price),
        gross_weight_kg=gross_d,
        volume_m3=vol_d,
        hs_code=hs,
        tlc_origin_certified=tlc_ok,
    )


def shipment_from_import_case(
    case: ImportCase,
    *,
    shipment_id: str | None = None,
    mode: FreightMode = "FCL",
    uninsured: bool = False,
    fx: FxSnapshot | None = None,
    destination_local_charges: MoneyE6 | None = None,
    broker_fee: MoneyE6 | None = None,
    customs_clock: CustomsClock | None = None,
    threshold_rule: CustomsThresholdRule = CL_LEY_21713_RULE,
    clearance_week: int | None = None,
    aforo_delay_days_on_conflict: int = 0,
) -> ImportShipment:
    """Construye un ``ImportShipment`` desde un ``ImportCase`` preservando ``taint`` y TLC."""
    unified = case.unified
    sid = (shipment_id or unified.get("bl_no") or unified.get("awb_no") or unified.get("invoice_no") or "IMPORT-CASE").strip()
    incoterm = str(unified.get("incoterm") or "FOB").strip().upper()
    currency = str(unified.get("currency") or "USD").strip().upper()
    gross_d = _parse_decimal(unified.get("gross_weight"))
    cbm_d = _parse_decimal(unified.get("total_cbm"))
    hs_fallback = str(unified.get("hs_code") or "").strip() or None
    has_co = any(d.doc_type == "certificate_of_origin" for d in case.documents)
    hs_contested = any(c.field == "hs_code" for c in case.conflicts)
    taint_status = getattr(case, "taint_status", "MANUAL")
    tlc_ok = has_co and not hs_contested and taint_status not in ("UNTRUSTED_AI", "CONTESTED")

    built_lines: list[ShipmentLine] = []
    case_line_items = getattr(case, "line_items", ())
    if case_line_items:
        only_one = len(case_line_items) == 1
        for idx, row in enumerate(case_line_items):
            line = _line_from_case_item(
                row,
                idx=idx,
                fallback_hs=hs_fallback,
                tlc_ok=tlc_ok,
                only_one_line=only_one,
                case_gross=gross_d,
                case_cbm=cbm_d,
            )
            if line is not None:
                built_lines.append(line)
    else:
        qty_d = _parse_decimal(unified.get("total_qty"))
        val_d = _parse_decimal(unified.get("total_value"))
        if qty_d is not None and qty_d > _ZERO and val_d is not None and val_d >= _ZERO:
            unit_price = decimal_ctx().divide(val_d, qty_d)
            built_lines.append(
                ShipmentLine(
                    sku_id=str(unified.get("invoice_no") or sid),
                    qty=qty_d,
                    invoice_unit_price_e6=decimal_to_e6(unit_price),
                    gross_weight_kg=gross_d,
                    volume_m3=cbm_d,
                    hs_code=hs_fallback,
                    tlc_origin_certified=tlc_ok,
                )
            )

    freight_d = _parse_decimal(unified.get("freight"))
    ins_d = _parse_decimal(unified.get("insurance"))
    uninsured_eff = uninsured or any(bool(d.fields.get("uninsured")) for d in case.documents)

    return ImportShipment(
        shipment_id=sid,
        mode=mode,
        incoterm=incoterm,
        currency=currency,
        lines=tuple(built_lines),
        international_freight_e6=decimal_to_e6(freight_d) if freight_d is not None else None,
        international_insurance_e6=decimal_to_e6(ins_d) if ins_d is not None else None,
        uninsured=uninsured_eff,
        destination_local_charges=destination_local_charges,
        broker_fee=broker_fee,
        fx=fx,
        clearance_week=clearance_week,
        customs_clock=customs_clock,
        threshold_rule=threshold_rule,
        import_case=case,
        aforo_delay_days_on_conflict=aforo_delay_days_on_conflict,
    )


__all__ = [
    "CL_LEY_21713_RULE",
    "BrokerHandoff",
    "CustomsClock",
    "CustomsRegimeKind",
    "CustomsThresholdRule",
    "FreightMode",
    "ImportShipment",
    "ImportShipmentValuation",
    "LineValuation",
    "PortClockEvaluation",
    "PortFeeBracket",
    "ShipmentLine",
    "reconcile_shipment_with_case",
    "shipment_from_import_case",
    "valuate_shipment",
]
