"""Contratos tipados deterministas y Data Fencing para ``Mesa de Negociación``."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields, is_dataclass
from decimal import Decimal, ROUND_HALF_UP, Context
from typing import Any, Literal

EXACT_CTX = Context(prec=100)
_E6 = Decimal("1000000")
_CENT = Decimal("0.01")

KraljicQuadrant = Literal["strategic", "bottleneck", "leverage", "non_critical"]
IncentiveScheme = Literal["ppv_only", "tco_aligned", "unknown"]
AdvisoryBand = Literal[
    "VERDE_ABSORBIBLE_INTERNO",
    "AMARILLO_REQUIERE_CAPACIDAD_EXTERNA_CON_COSTO",
    "ROJO_DESTRUYE_VALOR_FUERA_DE_MARGEN",
]

VALID_KRALJIC: frozenset[str] = frozenset({"strategic", "bottleneck", "leverage", "non_critical"})
VALID_INCENTIVES: frozenset[str] = frozenset({"ppv_only", "tco_aligned", "unknown"})
VALID_EO_STATUS: frozenset[str] = frozenset({"healthy", "excess", "dead", "unknown"})


class PrivateVaultLeakError(PermissionError):
    """Se dispara si un artefacto de salida filtra marcadores de la bóveda privada."""


def decimal_to_e6(value: Decimal | int | str) -> int:
    """Convierte un valor monetario Decimal/int/str a micro-unidades enteras (``* 10^6``)."""
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    scaled = EXACT_CTX.multiply(dec, _E6)
    return int(scaled.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def e6_to_decimal(value_e6: int) -> Decimal:
    """Convierte micro-unidades enteras ``*_e6`` a ``Decimal`` exacto."""
    return EXACT_CTX.divide(Decimal(value_e6), _E6)


def fmt_usd_e6(value_e6: int) -> str:
    """Formatea micro-unidades monetarias a texto legible ``USD X,XXX.XX``."""
    dec = e6_to_decimal(value_e6)
    sign = "-" if dec < 0 else ""
    abs_dec = abs(dec).quantize(_CENT, rounding=ROUND_HALF_UP)
    return f"{sign}USD {abs_dec:,.2f}"


def _scan_value(value: Any, forbidden: tuple[str, ...], path: str) -> None:
    if isinstance(value, str):
        lowered = value.casefold()
        for token in forbidden:
            if token and token in lowered:
                raise PrivateVaultLeakError(f"Fuga detectada de marcador privado en {path!r}")
        return
    if is_dataclass(value) and not isinstance(value, type):
        for f in fields(value):
            _scan_value(getattr(value, f.name), forbidden, f"{path}.{f.name}")
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            _scan_value(str(k), forbidden, f"{path}[key:{k}]")
            _scan_value(v, forbidden, f"{path}[{k!r}]")
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        for idx, item in enumerate(value):
            _scan_value(item, forbidden, f"{path}[{idx}]")


def assert_no_private_leak(payload: Any, forbidden_markers: Iterable[str] = ()) -> None:
    """Falla cerrado (fail-closed) si algún marcador prohibido entra en un artefacto visible."""
    cleaned = tuple(m.strip().casefold() for m in forbidden_markers if m and m.strip())
    if cleaned:
        _scan_value(payload, cleaned, "$")


@dataclass(frozen=True)
class ExternalCapacityRates:
    """Tarifas declaradas para absorber volumen o flujo fuera de márgenes internos.

    Cualquier tarifa no cotizada (``None``) degrada honestamente hacia
    ``unmeasured_external_tariffs``; nunca se sustituye en silencio por ``$0``.
    """

    storage_3pl_m3_day_e6: int | None = None
    storage_days: int | None = None
    double_freight_per_m3_e6: int | None = None
    handling_in_out_per_m3_e6: int | None = None
    insurance_and_shrink_pct: Decimal | None = None
    short_term_credit_annual_rate: Decimal | None = None
    financing_bridge_days: int | None = None
    overtime_shift_cost_e6: int | None = None
    staggered_unit_price_e6: int | None = None
    extra_admin_freight_per_wave_e6: int | None = None
    planned_staggered_waves: int = 3

    def __post_init__(self) -> None:
        if self.planned_staggered_waves < 2:
            raise ValueError("planned_staggered_waves debe ser >= 2")
        if self.storage_days is not None and self.storage_days <= 0:
            raise ValueError("storage_days debe ser > 0 cuando se informa")
        if self.financing_bridge_days is not None and self.financing_bridge_days < 0:
            raise ValueError("financing_bridge_days no puede ser negativo")


@dataclass(frozen=True)
class CosturaP2PFinding:
    """Resumen estructurado de un hallazgo Nivel 0 de Costura aplicable a Mesa."""

    code: str
    status: str
    finding_count: int
    reasons: tuple[str, ...] = ()
    references: tuple[str, ...] = ()
    highlights: tuple[str, ...] = ()
    alert_message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "status": self.status,
            "finding_count": self.finding_count,
            "reasons": list(self.reasons),
            "references": list(self.references),
            "highlights": list(self.highlights),
            "alert_message": self.alert_message,
        }


def format_costura_p2p_alerts(findings: Sequence[CosturaP2PFinding]) -> tuple[str, ...]:
    """Extrae alertas concretas y deterministas para hallazgos P2P con violaciones."""
    alerts: list[str] = []
    for item in findings:
        if item.status != "VIOLATIONS":
            continue
        if item.alert_message:
            alerts.append(item.alert_message)
            continue
        reasons_txt = ", ".join(item.reasons) if item.reasons else "VIOLATIONS"
        refs_txt = ", ".join(item.references[:5])
        suffix = f" ({refs_txt})" if refs_txt else ""
        alerts.append(f"ALERTA {item.code} [{reasons_txt}]: {item.finding_count} hallazgo(s){suffix}.")
    return tuple(alerts)


@dataclass(frozen=True)
class AbsorptionEnvelopeInput:
    """Entrada tipada para marco teórico de negociación y evaluación de desborde."""

    sku: str
    kraljic_quadrant: KraljicQuadrant
    qualified_alternates: int
    participants_include_horizontal_competitors: bool = False
    buyer_incentive_scheme: IncentiveScheme = "unknown"
    negotiated_qty: int = 0
    baseline_qty: int = 0
    baseline_unit_price_e6: int = 0
    negotiated_unit_price_e6: int = 0
    unit_volume_m3: Decimal | None = None
    available_volume_m3: Decimal | None = None
    used_volume_m3: Decimal | None = None
    daily_demand_units: Decimal | None = None
    shelf_life_days: Decimal | None = None
    sku_eo_status: str = "unknown"
    runway_days: Decimal | None = None
    measured_lead_time_p90_days: Decimal | None = None
    dock_pressure_b: Decimal | None = None
    weekly_cash_cap_e6: int | None = None
    committed_weekly_outflow_e6: int | None = None
    unit_margin_e6: int | None = None
    dpo_days: int | None = None
    kern_violated_laws: tuple[str, ...] = ()
    cachon_coordinating_contracts: tuple[str, ...] = ()
    costura_p2p_findings: tuple[CosturaP2PFinding, ...] = ()

    def __post_init__(self) -> None:
        if not self.sku.strip():
            raise ValueError("sku no puede estar vacío")
        if self.kraljic_quadrant not in VALID_KRALJIC:
            raise ValueError(f"kraljic_quadrant inválido: {self.kraljic_quadrant!r}")
        if self.buyer_incentive_scheme not in VALID_INCENTIVES:
            raise ValueError(f"buyer_incentive_scheme inválido: {self.buyer_incentive_scheme!r}")
        if self.sku_eo_status not in VALID_EO_STATUS:
            raise ValueError(f"sku_eo_status inválido: {self.sku_eo_status!r}")
        if self.negotiated_qty < 0 or self.baseline_qty < 0 or self.qualified_alternates < 0:
            raise ValueError("cantidades y alternos calificados deben ser >= 0")


@dataclass(frozen=True)
class FrameworkPillar:
    """Bloque ejecutable del marco teórico aplicable a la negociación."""

    pillar_id: str
    school_and_reference: str
    rule_summary: str
    actionable_guidance: str


@dataclass(frozen=True)
class NegotiationFrameworkBrief:
    """Marco teórico estructurado listo para el comprador humano (sin LLMs ni chat libre)."""

    sku: str
    primary_framework: str
    recommended_mechanism: str
    auction_allowed: bool
    auction_veto_reason: str | None
    antitrust_blocked: bool
    ppv_vs_tco_warning: str | None
    pillars: tuple[FrameworkPillar, ...]
    meso_trade_levers: tuple[str, ...]
    prohibited_tactics: tuple[str, ...]
    human_only_rule_t15: str
    costura_p2p_alerts: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class InternalAbsorptionCeiling:
    """Techo interno exacto de absorción antes de requerir capacidad externa."""

    max_units_by_space: int | None
    max_units_by_expiry: int | None
    max_units_by_cash: int | None
    binding_ceiling_units: int | None
    binding_dimension: str
    negotiated_qty: int
    excess_units_over_ceiling: int
    overflow_m3: Decimal | None
    cash_overdraft_e6: int
    spoilage_excess_units: int
    runway_gap_days: Decimal | None
    unmeasured_internal_dimensions: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_units_by_space": self.max_units_by_space,
            "max_units_by_expiry": self.max_units_by_expiry,
            "max_units_by_cash": self.max_units_by_cash,
            "binding_ceiling_units": self.binding_ceiling_units,
            "binding_dimension": self.binding_dimension,
            "negotiated_qty": self.negotiated_qty,
            "excess_units_over_ceiling": self.excess_units_over_ceiling,
            "overflow_m3": str(self.overflow_m3) if self.overflow_m3 is not None else None,
            "cash_overdraft_e6": self.cash_overdraft_e6,
            "spoilage_excess_units": self.spoilage_excess_units,
            "runway_gap_days": str(self.runway_gap_days) if self.runway_gap_days is not None else None,
            "unmeasured_internal_dimensions": list(self.unmeasured_internal_dimensions),
        }


@dataclass(frozen=True)
class ExternalCostLineItem:
    """Partida monetaria explícita al salir de márgenes internos."""

    code: str
    label: str
    driver_law: str
    amount_e6: int
    formula_detail: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CounterfactualOption:
    """Comparativa contrafactual de ejecución para la mesa."""

    option_id: str
    label: str
    qty: int
    gross_purchase_e6: int
    extra_margin_cost_e6: int
    total_effective_cost_e6: int
    feasible: bool
    note: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class OutOfMarginAdvisory:
    """Aviso enfático de absorción interna vs. costos de capacidad externa."""

    sku: str
    band: AdvisoryBand
    requires_external_capacity: bool
    external_solution_viable: bool
    ceiling: InternalAbsorptionCeiling
    gross_discount_savings_e6: int
    total_known_external_costs_e6: int
    conservation_delta_e6: int
    net_benefit_vs_baseline_e6: int
    breakeven_discount_pct: str | None
    offered_discount_pct: str | None
    cost_breakdown: tuple[ExternalCostLineItem, ...]
    unmeasured_external_tariffs: tuple[str, ...]
    counterfactuals: tuple[CounterfactualOption, ...]
    emphatic_warning: str
    recommended_action: str
    costura_p2p_alerts: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku": self.sku,
            "band": self.band,
            "requires_external_capacity": self.requires_external_capacity,
            "external_solution_viable": self.external_solution_viable,
            "ceiling": self.ceiling.to_dict(),
            "gross_discount_savings_e6": self.gross_discount_savings_e6,
            "total_known_external_costs_e6": self.total_known_external_costs_e6,
            "conservation_delta_e6": self.conservation_delta_e6,
            "net_benefit_vs_baseline_e6": self.net_benefit_vs_baseline_e6,
            "breakeven_discount_pct": self.breakeven_discount_pct,
            "offered_discount_pct": self.offered_discount_pct,
            "cost_breakdown": [item.to_dict() for item in self.cost_breakdown],
            "unmeasured_external_tariffs": list(self.unmeasured_external_tariffs),
            "counterfactuals": [opt.to_dict() for opt in self.counterfactuals],
            "emphatic_warning": self.emphatic_warning,
            "recommended_action": self.recommended_action,
            "costura_p2p_alerts": list(self.costura_p2p_alerts),
        }


@dataclass(frozen=True)
class MesaAdvisoryPackage:
    """Artefacto unificado de salida para el comprador humano (Nivel 0/1)."""

    sku: str
    framework: NegotiationFrameworkBrief
    advisory: OutOfMarginAdvisory
    human_boundary_t15: str
    sha256_package: str
    source_mode: str = "standalone"
    costura_findings: tuple[CosturaP2PFinding, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku": self.sku,
            "framework": self.framework.to_dict(),
            "advisory": self.advisory.to_dict(),
            "human_boundary_t15": self.human_boundary_t15,
            "sha256_package": self.sha256_package,
            "source_mode": self.source_mode,
            "costura_findings": [item.to_dict() for item in self.costura_findings],
        }
