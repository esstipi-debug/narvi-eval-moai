"""Implementación determinista (0 LLM) de las 7 Leyes de Conservación del Tronco Canónico.

Cada ley reutiliza los módulos `IMPL` existentes en `Kern` sin duplicar fórmulas,
sin valores fabricados por omisión y sin colapsar insumos ausentes a `0.0`:
  - `L1_MASA_FISICA`: `src.reconciliation` + `src.diag_institucional.monto_en_juego` (S4)
  - `L2_TIEMPO_COBERTURA`: `src.supplier_scorecard` + `src.purchase_proposal` +
    `src.decision_paths.compra_paths` + `src.sop_engine.coherence.check_promo_coverage`
  - `L3_ESPACIO_M3`: `src.space.required_space` + `src.space.warehouse_utilization`
  - `L4_ABSORCION_ENTROPIA`: `src.perishables.bound_order_quantity_by_expiry` +
    `src.excess_obsolete.classify_sku`
  - `L5_COLAS_BYPASS`: `src.queuing.mmc`/`ggc_approx` + `src.capacity_planning` +
    `src.diag_institucional.presion_bypass` (`B < 0.80`)
  - `L6_CAJA_SEMANAL`: `src.sop_engine.cash_plan` + `src.sop_engine.budget_deferral` +
    `src.working_capital` + `src.constraints`
  - `L7_INCENTIVOS_AUTORIDAD`: `src.hats` + `src.cross_impact` + `src.objection` +
    `src.org_friction` + `nosilo_core.writeback` (`TIER_IRREVERSIBLE` / `HMAC <= 120s`)
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_CEILING, ROUND_HALF_EVEN, Decimal
from typing import Any, Mapping, Sequence

from nosilo_core.writeback import (
    MAX_IRREVERSIBLE_TTL_SECONDS,
    TIER_IRREVERSIBLE,
    Approval,
    Changeset,
    _approval_secret,
    unsigned_approvals_allowed,
)
from src.capacity_planning import capacity_cushion
from src.constraints import InventoryItem, allocate_under_budget
from src.cross_impact import measure as measure_cross_impact
from src.decision_paths import compra_paths
from src.diag_institucional.monto_en_juego import (
    DECLARADO,
    MEDIDO,
    NO_MEDIDO,
    UMBRAL_S4,
)
from src.diag_institucional.presion_bypass import (
    B_CRITICO,
    B_SUPERCRITICO,
    CRITICO,
    SUPERCRITICO,
    regimen_de_b,
)
from src.excess_obsolete import DEAD, EXCESS, SkuStock, classify_sku
from src.hats import (
    HAT_KEYS,
    Candidate,
    FreightProfile,
    HatConfig,
    HatInputs,
    PerishableProfile,
    baseline_plan,
    build_inputs,
)
from src.logistics.temperature import normalize_thermal_class
from src.objection import NO_EVALUABLE as OBJ_NO_EVALUABLE
from src.objection import OBJETA
from src.objection import judge as judge_objection
from src.objection import unmeasurable as unmeasurable_objection
from src.org_friction import detect as detect_org_friction
from src.perishables import bound_order_quantity_by_expiry, effective_shelf_life
from src.physical.comex import (
    BrokerHandoff,
    ImportShipmentValuation,
    PortClockEvaluation,
    reconcile_shipment_with_case,
    valuate_shipment,
)
from src.physical.packaging import PackagingProjection, project_units
from src.physical.storage_zone import SkuZoneDemand, evaluate_zone_capacity
from src.physical.transport import CargoLine, EquipmentLoadEvaluation, evaluate_equipment_load
from src.purchase_proposal import ReplenishmentNeed, build_proposal
from src.queuing import ggc_approx, mmc
from src.reconciliation import (
    inventory_record_accuracy,
    reconcile,
    total_variance_value,
)
from src.sop_engine.budget_deferral import defer_by_priority
from src.sop_engine.cash_plan import (
    TERMS_STATED,
    build_cash_commitment_schedule,
    payment_week,
)
from src.sop_engine.coherence import check_promo_coverage
from src.sop_engine.demand_plan import PRICE_OPTIMIZER_SOURCE, DemandPlanLine
from src.sop_engine.purchase_plan import PurchasePlanLine
from src.space import required_space, warehouse_utilization
from src.supplier_scorecard import LEAD_TIME_MEASURED
from src.trunk.types import (
    EvidenceChip,
    LawId,
    LawVerdict,
    PerturbationIntent,
    decimal_ctx,
    decimal_to_e6,
    e6_to_decimal,
    to_decimal,
)
from src.trunk.world_state import (
    CanonicalWorldState,
    _read_float_dec,
    _read_int,
)
from src.working_capital import cash_release_plan

#: Techo máximo legal de vigencia para una firma HMAC en `TIER_IRREVERSIBLE`.
MAX_HMAC_TTL_SECONDS: float = MAX_IRREVERSIBLE_TTL_SECONDS
#: Umbral S4 canónico en Decimal exacto (`0.01` de `monto_en_juego.py`).
S4_BIAS_LIMIT: Decimal = to_decimal(UMBRAL_S4)
#: Umbral crítico de presión de bypass `B` en Decimal exacto (`0.80` de `presion_bypass.py`).
BYPASS_CRITICAL_LIMIT: Decimal = to_decimal(B_CRITICO)
#: Cuadrantes Kraljic con activos específicos (vetan subasta inversa).
SPECIFIC_ASSET_QUADRANTS: frozenset[str] = frozenset({"bottleneck", "strategic"})
#: Cuadrantes Kraljic que permiten evaluar subasta inversa solo con >= 2 alternos y switching_cost medido.
AUCTION_ALLOWED_QUADRANTS: frozenset[str] = frozenset({"leverage", "non_critical"})


# ── Helpers comunes de extracción sobre intent y estado ──────────────────────


def _target_skus(state: CanonicalWorldState, intent: PerturbationIntent) -> tuple[str, ...]:
    if intent.sku_ids:
        return intent.sku_ids
    return state.skus.sku_ids


def _delta_decimal(
    delta: Mapping[str, Decimal | int | str],
    keys: tuple[str, ...],
    default: Decimal | None = None,
) -> Decimal | None:
    for k in keys:
        if k in delta:
            val = delta[k]
            if isinstance(val, str) and not val.strip():
                continue
            return to_decimal(val)
    return default


def _delta_int(
    delta: Mapping[str, Decimal | int | str],
    keys: tuple[str, ...],
    default: int | None = None,
) -> int | None:
    for k in keys:
        if k in delta:
            val = delta[k]
            if isinstance(val, int) and not isinstance(val, bool):
                return val
            return int(to_decimal(val))
    return default


def _delta_flag(delta: Mapping[str, Decimal | int | str], keys: tuple[str, ...]) -> bool:
    for k in keys:
        if k in delta:
            val = delta[k]
            if isinstance(val, int):
                return val != 0
            if isinstance(val, Decimal):
                return val != Decimal("0")
            if isinstance(val, str):
                return val.strip().lower() in ("1", "true", "yes", "si", "sí")
    return False


def _delivery_splits(intent: PerturbationIntent) -> int:
    splits = _delta_int(intent.proposed_delta, ("delivery_splits", "stagger_waves"), default=1)
    return max(1, splits if splits is not None else 1)


def _proposed_total_qty_for_sku(
    state: CanonicalWorldState,
    intent: PerturbationIntent,
    sku_id: str,
) -> Decimal:
    """Cantidad total propuesta para `sku_id` derivada determinísticamente del intent."""
    ctx = decimal_ctx()
    delta = intent.proposed_delta
    per_sku = _delta_decimal(delta, (f"order_qty:{sku_id}", f"qty:{sku_id}", f"delta_qty:{sku_id}"))
    if per_sku is not None:
        return max(Decimal("0"), per_sku)

    explicit = _delta_decimal(delta, ("order_qty", "moq_qty", "proposed_qty", "delta_qty"))
    if explicit is not None:
        return max(Decimal("0"), explicit)

    sup_idx = state.suppliers.primary_index_for_sku(sku_id)
    moq_mult = _delta_decimal(delta, ("moq_multiplier",))
    if moq_mult is not None and sup_idx is not None:
        moq = _read_float_dec(state.suppliers.moq, state.suppliers.has_moq, sup_idx)
        if moq is not None:
            return max(Decimal("0"), ctx.multiply(moq, moq_mult))

    if intent.kind == "lead_time_shock":
        lt_delta = _delta_decimal(delta, ("lead_time_delta_days",), default=Decimal("0"))
        if lt_delta is not None and lt_delta > Decimal("0") and sku_id in state.skus.sku_ids:
            idx = state.skus.index_of(sku_id)
            dd = _read_float_dec(state.skus.daily_demand, state.skus.has_daily_demand, idx)
            if dd is not None and dd > Decimal("0"):
                return max(Decimal("0"), ctx.multiply(dd, lt_delta))

    if intent.kind == "freight_consolidation":
        trucks = _delta_decimal(delta, ("trucks_consolidated", "consolidation_factor"))
        if trucks is not None and trucks > Decimal("1") and sku_id in state.skus.sku_ids:
            idx = state.skus.index_of(sku_id)
            dd = _read_float_dec(state.skus.daily_demand, state.skus.has_daily_demand, idx)
            if dd is not None and dd > Decimal("0"):
                return max(Decimal("0"), ctx.multiply(ctx.multiply(dd, Decimal("7")), trucks))

    return Decimal("0")


def _peak_wave_qty(total_qty: Decimal, splits: int) -> Decimal:
    """Cantidad pico que entra simultáneamente a bodega al escalonar entregas."""
    if splits <= 1 or total_qty <= Decimal("0"):
        return total_qty
    ctx = decimal_ctx()
    return ctx.divide(total_qty, Decimal(splits)).to_integral_value(rounding=ROUND_CEILING)


def _is_irreversible_intent(intent: PerturbationIntent) -> bool:
    """True si la intención exige compuerta humana T15-T19 / TIER_IRREVERSIBLE antes de EXECUTED."""
    risk_tier = str(intent.proposed_delta.get("risk_tier", "")).strip().lower()
    return (
        bool(intent.requires_irreversible_commit)
        or intent.kind == "negotiation"
        or risk_tier == TIER_IRREVERSIBLE
    )


def _attempts_irreversible_commit(intent: PerturbationIntent) -> bool:
    """True si la intención intenta comprometer TIER_IRREVERSIBLE (no solo preparar mesa)."""
    risk_tier = str(intent.proposed_delta.get("risk_tier", "")).strip().lower()
    return (
        bool(intent.requires_irreversible_commit)
        or risk_tier == TIER_IRREVERSIBLE
        or intent.approval is not None
        or intent.changeset is not None
    )


_CHECKED_ECONOMIC_FIELDS = (
    "unit_price_e6",
    "unit_price_discount_pct",
    "discount_pct",
    "dpo_delta_days",
    "delivery_splits",
    "stagger_waves",
    "cash_cap_cut_pct",
    "budget_cut_pct",
    "promo_lift_pct",
    "demand_lift_pct",
    "promo_demand_multiplier",
    "allow_3pl_overflow",
    "negotiation_mode",
    "trucks_consolidated",
    "arrival_rate_delta",
    "arrival_rate_multiplier",
    "lead_time_delta_days",
)


def _check_changeset_sku_quantities(
    state: CanonicalWorldState,
    intent: PerturbationIntent,
    changeset: Changeset,
) -> tuple[bool, str]:
    skus = _target_skus(state, intent)
    change_entities = {c.entity_id for c in changeset.changes}
    for sku in skus:
        if sku not in change_entities:
            return False, f"changeset no cubre el SKU objetivo {sku!r} del intent"
    qty_fields = ("order_qty", "qty", "quantity", "proposed_qty", "moq_qty")
    for sku in skus:
        q = _proposed_total_qty_for_sku(state, intent, sku)
        if q <= Decimal("0"):
            continue
        matching = [c for c in changeset.changes if c.entity_id == sku and c.field in qty_fields]
        if not matching:
            return False, f"changeset no declara cantidad ({qty_fields}) para {sku!r}"
        try:
            cs_qty = to_decimal(matching[-1].after)
        except ValueError:
            return False, f"changeset.after inválido para {sku!r}: {matching[-1].after!r}"
        if cs_qty != q:
            return False, f"descalce intent↔changeset en {sku!r}: intent={q} vs changeset={cs_qty}"
    return True, ""


def _check_changeset_economic_params(
    intent: PerturbationIntent,
    changeset: Changeset,
) -> tuple[bool, str]:
    for key, intent_val in intent.proposed_delta.items():
        if not key.startswith("unit_price_e6:"):
            continue
        target_sku = key.split(":", 1)[1]
        matches = [
            c for c in changeset.changes
            if (c.entity_id == target_sku and c.field in ("unit_price_e6", key)) or c.field == key
        ]
        if not matches:
            return False, f"changeset omite parámetro económico declarado en intent: {key!r}"
        try:
            if to_decimal(matches[-1].after) != to_decimal(intent_val):
                return False, f"descalce intent↔changeset en {key}: intent={intent_val!r} vs changeset={matches[-1].after!r}"
        except ValueError:
            return False, f"valor inválido en changeset para {key}: {matches[-1].after!r}"

    for field_name in _CHECKED_ECONOMIC_FIELDS:
        if field_name not in intent.proposed_delta:
            continue
        intent_val = intent.proposed_delta[field_name]
        field_changes = [c for c in changeset.changes if c.field == field_name]
        if not field_changes:
            return False, f"changeset omite parámetro económico declarado en intent: {field_name!r}"
        try:
            if to_decimal(field_changes[-1].after) != to_decimal(intent_val):
                return False, f"descalce intent↔changeset en {field_name}: intent={intent_val!r} vs changeset={field_changes[-1].after!r}"
        except ValueError:
            if str(field_changes[-1].after) != str(intent_val):
                return False, f"descalce intent↔changeset en {field_name}"
    return True, ""


def _changeset_binds_intent(
    state: CanonicalWorldState,
    intent: PerturbationIntent,
    changeset: Changeset,
) -> tuple[bool, str]:
    """Verifica que el Changeset aprobado sea `TIER_IRREVERSIBLE` y ate exactamente al intent."""
    if changeset.risk_tier != TIER_IRREVERSIBLE:
        return (
            False,
            f"changeset.risk_tier={changeset.risk_tier!r} != {TIER_IRREVERSIBLE!r} (prohibido aprobar tier menor)",
        )
    if not changeset.changes or changeset.is_noop:
        return False, "changeset vacío o noop no puede autorizar un compromiso irreversible"
    ok_qty, msg_qty = _check_changeset_sku_quantities(state, intent, changeset)
    if not ok_qty:
        return False, msg_qty
    ok_econ, msg_econ = _check_changeset_economic_params(intent, changeset)
    if not ok_econ:
        return False, msg_econ
    return True, "changeset vinculado exactamente al intent"


def _verify_hmac_approval(
    state: CanonicalWorldState,
    intent: PerturbationIntent,
    *,
    now: float | None = None,
) -> tuple[bool, str]:
    """Verifica firma HMAC vigente (`<= 120s`) y vinculación estricta `intent <-> changeset`."""
    if intent.approval is None or intent.changeset is None:
        return False, "falta Approval HMAC o Changeset vinculado (T15-T19 / TIER_IRREVERSIBLE)"
    if not isinstance(intent.approval, Approval) or not isinstance(intent.changeset, Changeset):
        return False, "approval/changeset no corresponden a nosilo_core.writeback"
    bound_ok, bound_msg = _changeset_binds_intent(state, intent, intent.changeset)
    if not bound_ok:
        return False, bound_msg
    if not _approval_secret() and not unsigned_approvals_allowed():
        return False, "LINCHPIN_APPROVAL_SECRET no configurado (fail-closed)"
    clock_now = float(now) if now is not None else time.time()
    if not intent.approval.matches(intent.changeset):
        return False, "firma HMAC o content_hash de Approval no coincide con el Changeset"
    if not intent.approval.is_valid_at(clock_now):
        return False, "Approval HMAC expirado"
    remaining = intent.approval.expires_at - clock_now
    if remaining > MAX_HMAC_TTL_SECONDS:
        return False, f"Approval TTL ({remaining:.1f}s) excede el techo de {MAX_HMAC_TTL_SECONDS:.0f}s"
    return True, f"aprobado HMAC por {intent.approval.approved_by} (TTL restante {remaining:.1f}s)"


# ── L1: Masa Física vs. Libro (S4 / reconciliación) ──────────────────────────


class L1MasaFisicaGate:
    """L1: verifica conciliación física vs. libro y detecta stock fantasma S4."""

    law_id: LawId = "L1_MASA_FISICA"

    def _eval_sku(
        self,
        state: CanonicalWorldState,
        sku: str,
        missing: list[str],
        reconcile_rows: list[dict[str, float | str]],
    ) -> tuple[Decimal | None, Decimal, bool, bool, bool]:
        """Retorna ``(eff_qty | None, abs_bias, phantom_hit, measured_count, has_cost)``."""
        ctx = decimal_ctx()
        if sku not in state.skus.sku_ids:
            missing.append(f"sku:{sku}")
            return None, Decimal("0"), False, False, True
        idx = state.skus.index_of(sku)
        book = _read_float_dec(state.skus.book_on_hand, state.skus.has_book_on_hand, idx)
        if book is None:
            missing.append("book_on_hand")
            return None, Decimal("0"), False, False, True

        phys = _read_float_dec(state.skus.physical_count_qty, state.skus.has_cycle_count, idx)
        bias = _read_float_dec(state.skus.book_bias_pct, state.skus.has_book_bias, idx)
        s4_open = bool(state.skus.has_s4_audit[idx]) and bool(state.skus.s4_unresolved_phantom[idx])
        shrink = _read_float_dec(state.skus.unexplained_shrinkage_rate, state.skus.has_shrinkage, idx)
        defect = _read_float_dec(state.skus.observed_defect_rate, state.skus.has_defect_rate, idx)

        if phys is None and bias is None and not s4_open:
            missing.extend(["cycle_counts", "physical_count_qty", "book_bias_pct"])
            return None, Decimal("0"), False, False, True

        has_cost = True
        measured = phys is not None
        if phys is not None:
            cost_e6 = _read_int(state.skus.unit_cost_e6, state.skus.has_unit_cost, idx)
            if cost_e6 is None:
                has_cost = False
            reconcile_rows.append({
                "product_id": sku,
                "system_qty": float(book),
                "physical_qty": float(phys),
                "unit_cost": 0.0 if cost_e6 is None else float(e6_to_decimal(cost_e6)),
            })
            computed_bias = (
                ctx.divide(ctx.subtract(book, phys), book)
                if book > Decimal("0")
                else (Decimal("0") if phys == Decimal("0") else Decimal("-1"))
            )
            eff_bias = computed_bias if bias is None else max(bias, computed_bias)
            eff_qty = max(Decimal("0"), phys)
        elif bias is not None:
            eff_bias = bias
            eff_qty = max(Decimal("0"), ctx.multiply(book, max(Decimal("0"), ctx.subtract(Decimal("1"), bias))))
        else:
            eff_bias, eff_qty = Decimal("1"), Decimal("0")

        if shrink is not None and shrink > Decimal("0"):
            eff_bias = max(eff_bias, shrink)
            eff_qty = max(Decimal("0"), ctx.multiply(eff_qty, max(Decimal("0"), ctx.subtract(Decimal("1"), shrink))))
        if defect is not None and defect > Decimal("0"):
            eff_bias = max(eff_bias, defect)

        abs_bias = abs(eff_bias)
        return eff_qty, abs_bias, (s4_open or abs_bias > S4_BIAS_LIMIT), measured, has_cost

    def evaluate(
        self,
        state: CanonicalWorldState,
        intent: PerturbationIntent,
        *,
        context: dict[str, object] | None = None,
    ) -> LawVerdict:
        skus = _target_skus(state, intent)
        if not skus:
            return LawVerdict(
                law_id=self.law_id, status="NOT_EVALUABLE", evidence_chip=NO_MEDIDO,
                metric_value=None, limit_value=None, missing_columns=("sku_ids",),
                risk_if_skipped="Sin SKUs objetivo; no es posible verificar masa física vs. libro.",
            )

        missing: list[str] = []
        reconcile_rows: list[dict[str, float | str]] = []
        all_have_cost = True
        effective_on_hand: dict[str, Decimal] = {}
        max_bias = Decimal("0")
        any_phantom = False
        any_measured_count = False

        for sku in skus:
            eff_qty, abs_bias, phantom_hit, measured, has_cost = self._eval_sku(
                state, sku, missing, reconcile_rows
            )
            all_have_cost = all_have_cost and has_cost
            if eff_qty is not None:
                effective_on_hand[sku] = eff_qty
                max_bias = max(max_bias, abs_bias)
                any_phantom = any_phantom or phantom_hit
                any_measured_count = any_measured_count or measured

        if missing:
            if context is not None:
                context[self.law_id] = {
                    "phantom_detected": False, "l1_unevaluable": True,
                    "effective_on_hand": effective_on_hand, "runway_chip_degraded": DECLARADO,
                    "variance_value_e6": None,
                }
            return LawVerdict(
                law_id=self.law_id, status="NOT_EVALUABLE", evidence_chip=NO_MEDIDO,
                metric_value=None, limit_value=None, missing_columns=tuple(dict.fromkeys(missing)),
                risk_if_skipped="Calcular runway y BATNA sobre inventario fantasma inexistente (S4).",
                detail="Faltan conteos físicos posteriores o sesgo IRA medido para certificar masa física.",
            )

        ira_val: Decimal | None = None
        var_value_e6: int | None = None
        if reconcile_rows:
            rec_results = reconcile(reconcile_rows, tolerance_pct=float(S4_BIAS_LIMIT))
            ira_val = to_decimal(inventory_record_accuracy(rec_results))
            if all_have_cost:
                var_value_e6 = decimal_to_e6(total_variance_value(rec_results))

        chip: EvidenceChip = MEDIDO if any_measured_count else DECLARADO
        if context is not None:
            context[self.law_id] = {
                "phantom_detected": any_phantom, "l1_unevaluable": False,
                "effective_on_hand": effective_on_hand, "max_bias_pct": max_bias,
                "ira_rate": ira_val, "variance_value_e6": var_value_e6,
                "runway_chip_degraded": DECLARADO if any_phantom else None,
            }
        if any_phantom:
            return LawVerdict(
                law_id=self.law_id, status="VIOLATIONS", evidence_chip=chip,
                metric_value=max_bias, limit_value=S4_BIAS_LIMIT,
                risk_if_skipped="Stock fantasma S4 sin conciliar infla el runway y distorsiona compra y BATNA.",
                detail=(
                    f"Deriva libro vs. físico máxima {max_bias:.4f} supera umbral S4 {S4_BIAS_LIMIT:.4f}; "
                    f"se degrada chip de runway a '{DECLARADO}' y se corrige stock efectivo."
                ),
            )
        return LawVerdict(
            law_id=self.law_id, status="PASSED", evidence_chip=chip,
            metric_value=max_bias, limit_value=S4_BIAS_LIMIT,
            detail=f"Masa física conciliada dentro del umbral S4 ({max_bias:.4f} <= {S4_BIAS_LIMIT:.4f}).",
        )


# ── L2: Tiempo y Cobertura (Runway vs. Lead Time Medido) ─────────────────────


@dataclass
class _L2Accum:
    missing: list[str]
    partial_runway: dict[str, Decimal]
    worst_gap: Decimal
    worst_lt: Decimal
    worst_runway: Decimal
    total_margin_at_risk_e6: int | None
    needs: list[ReplenishmentNeed]
    supplier_by_sku: dict[str, str]
    lt_by_sku_float: dict[str, float]
    demand_lines: list[DemandPlanLine]
    purchase_lines: list[PurchasePlanLine]
    promo_unit_gap_failed: bool
    reference_compra_paths: dict[str, list[object]]
    min_viable_delay: Decimal


def _l2_extract_l1_info(context: dict[str, object] | None) -> tuple[dict[str, Decimal], bool]:
    l1_info = (context or {}).get("L1_MASA_FISICA") if context is not None else None
    if not isinstance(l1_info, dict):
        return {}, False
    l1_eff_map: dict[str, Decimal] = dict(l1_info.get("effective_on_hand", {}))
    l1_degraded = bool(l1_info.get("phantom_detected")) or bool(l1_info.get("l1_unevaluable"))
    return l1_eff_map, l1_degraded


def _l2_parse_intent_params(
    ctx: Any, intent: PerturbationIntent
) -> tuple[Decimal, Decimal, Decimal, bool, Decimal | None]:
    lift_pct = _delta_decimal(
        intent.proposed_delta, ("demand_lift_pct", "promo_lift_pct"), default=Decimal("0")
    ) or Decimal("0")
    promo_mult = _delta_decimal(intent.proposed_delta, ("promo_demand_multiplier",))
    if promo_mult is not None:
        demand_mult = max(Decimal("0"), promo_mult)
    else:
        demand_mult = max(Decimal("0"), ctx.add(Decimal("1"), lift_pct))
    lt_delta = _delta_decimal(
        intent.proposed_delta, ("lead_time_delta_days",), default=Decimal("0")
    ) or Decimal("0")
    lt_mult = _delta_decimal(
        intent.proposed_delta, ("lead_time_multiplier",), default=Decimal("1")
    ) or Decimal("1")
    staggered = _delta_flag(intent.proposed_delta, ("staggered_delivery",)) or _delivery_splits(intent) > 1
    first_wave_lt = _delta_decimal(intent.proposed_delta, ("first_wave_lead_time_days",))
    return demand_mult, lt_delta, lt_mult, staggered, first_wave_lt


def _l2_read_supplier_lt(
    state: CanonicalWorldState, sku: str, missing: list[str]
) -> tuple[int | None, Decimal | None, Decimal | None, Decimal | None]:
    sup_idx = state.suppliers.primary_index_for_sku(sku)
    if sup_idx is None:
        missing.extend(["lead_time_measured", "lead_time_p90", "lead_time_std"])
        return None, None, None, None
    lt_mean = _read_float_dec(
        state.suppliers.lead_time_measured_mean,
        state.suppliers.has_lead_time_measured,
        sup_idx,
    )
    lt_p90 = _read_float_dec(
        state.suppliers.lead_time_p90, state.suppliers.has_lead_time_p90, sup_idx
    )
    lt_std = _read_float_dec(
        state.suppliers.lead_time_std, state.suppliers.has_lead_time_std, sup_idx
    )
    if lt_mean is None:
        missing.append("lead_time_measured")
    if lt_p90 is None:
        missing.append("lead_time_p90")
    if lt_std is None:
        missing.append("lead_time_std")
    return sup_idx, lt_mean, lt_p90, lt_std


def _l2_read_sku_measured(
    ctx: Any,
    state: CanonicalWorldState,
    sku: str,
    acc: _L2Accum,
) -> tuple[int, Decimal, Decimal, Decimal, int, Decimal] | None:
    if sku not in state.skus.sku_ids:
        acc.missing.append(f"sku:{sku}")
        return None
    idx = state.skus.index_of(sku)
    book = _read_float_dec(state.skus.book_on_hand, state.skus.has_book_on_hand, idx)
    dd = _read_float_dec(state.skus.daily_demand, state.skus.has_daily_demand, idx)
    oo = _read_float_dec(state.skus.on_order, state.skus.has_on_order, idx)
    if book is None:
        acc.missing.append("book_on_hand")
    if dd is None:
        acc.missing.append("daily_demand")
    if book is not None and dd is not None and dd > Decimal("0"):
        acc.partial_runway[sku] = ctx.divide(max(Decimal("0"), book), dd)
    if oo is None:
        acc.missing.append("on_order")
    sup_idx, lt_mean, lt_p90, lt_std = _l2_read_supplier_lt(state, sku, acc.missing)
    if (
        sup_idx is None
        or book is None
        or dd is None
        or oo is None
        or lt_mean is None
        or lt_p90 is None
        or lt_std is None
    ):
        return None
    return idx, book, dd, oo, sup_idx, lt_p90


def _l2_update_margin_and_promo(
    ctx: Any,
    intent: PerturbationIntent,
    sku: str,
    acc: _L2Accum,
    eff_stock: Decimal,
    oo: Decimal,
    dd: Decimal,
    eff_dd: Decimal,
    total_pos: Decimal,
    lt_eff: Decimal,
    gap: Decimal,
    demand_mult: Decimal,
    cost_e6: int | None,
) -> None:
    if gap > Decimal("0") and eff_dd > Decimal("0"):
        # Margen en riesgo: SOLO cuando ambos están medidos; lo resuelve el caller según cost_e6/price_e6.
        pass
    if intent.kind == "promo_markdown" or demand_mult > Decimal("1"):
        base_horizon_dem = ctx.multiply(dd, lt_eff)
        shaped_horizon_dem = ctx.multiply(eff_dd, lt_eff)
        if shaped_horizon_dem > total_pos:
            acc.promo_unit_gap_failed = True
        if cost_e6 is not None and cost_e6 > 0:
            shift_pct = float(ctx.multiply(ctx.subtract(demand_mult, Decimal("1")), Decimal("100")))
            acc.demand_lines.append(
                DemandPlanLine(
                    product_id=sku,
                    base_forecast=float(base_horizon_dem),
                    demand_shift_pct=shift_pct,
                    shaped_demand=float(shaped_horizon_dem),
                    source=PRICE_OPTIMIZER_SOURCE,
                    reason=f"promo lift {shift_pct:+.1f}% sobre ventana lead_time_p90={lt_eff}d",
                )
            )
            unit_cost_f = float(e6_to_decimal(cost_e6))
            rec_order = max(0.0, float(shaped_horizon_dem) - float(total_pos))
            acc.purchase_lines.append(
                PurchasePlanLine(
                    product_id=sku,
                    shaped_demand=float(shaped_horizon_dem),
                    on_hand=float(eff_stock),
                    incoming_po=float(oo),
                    unit_cost=unit_cost_f,
                    recommended_order=rec_order,
                    reorder_buffer=0.0,
                    projected_position=float(total_pos) + rec_order - float(shaped_horizon_dem),
                    order_value=rec_order * unit_cost_f,
                )
            )


def _l2_eval_sku(
    ctx: Any,
    state: CanonicalWorldState,
    intent: PerturbationIntent,
    sku: str,
    acc: _L2Accum,
    params: tuple[Decimal, Decimal, Decimal, bool, Decimal | None],
    l1_eff_map: dict[str, Decimal],
) -> None:
    measured = _l2_read_sku_measured(ctx, state, sku, acc)
    if measured is None:
        return
    idx, book, dd, oo, sup_idx, lt_p90 = measured
    demand_mult, lt_delta, lt_mult, staggered, first_wave_lt = params

    eff_stock = l1_eff_map.get(sku, max(Decimal("0"), book))
    eff_dd = ctx.multiply(max(Decimal("0"), dd), demand_mult)
    total_pos = ctx.add(eff_stock, max(Decimal("0"), oo))
    runway = ctx.divide(total_pos, eff_dd) if eff_dd > Decimal("0") else Decimal("999999")
    lt_eff = max(Decimal("0"), ctx.add(ctx.multiply(lt_p90, lt_mult), lt_delta))
    effective_bridge_lt = first_wave_lt if (staggered and first_wave_lt is not None) else lt_eff

    gap = ctx.subtract(effective_bridge_lt, runway)
    if gap > acc.worst_gap:
        acc.worst_gap = gap
        acc.worst_lt = lt_eff
        acc.worst_runway = runway
    if gap > acc.min_viable_delay:
        acc.min_viable_delay = gap

    cost_e6 = _read_int(state.skus.unit_cost_e6, state.skus.has_unit_cost, idx)
    price_e6 = _read_int(state.skus.list_price_e6, state.skus.has_list_price, idx)
    if gap > Decimal("0") and eff_dd > Decimal("0"):
        if cost_e6 is not None and price_e6 is not None:
            unit_margin_e6 = max(0, price_e6 - cost_e6)
            if acc.total_margin_at_risk_e6 is not None:
                units_exposed = ctx.multiply(gap, eff_dd)
                acc.total_margin_at_risk_e6 += decimal_to_e6(
                    ctx.multiply(units_exposed, e6_to_decimal(unit_margin_e6))
                )
        else:
            acc.total_margin_at_risk_e6 = None

    q_prop = _proposed_total_qty_for_sku(state, intent, sku)
    acc.needs.append(
        ReplenishmentNeed(
            sku=sku,
            order_qty=float(q_prop) if q_prop > Decimal("0") else float(max(Decimal("1"), eff_dd * lt_eff)),
            reason=f"trunk:{intent.kind}",
            days_to_stockout=float(min(runway, Decimal("999999"))),
        )
    )
    acc.supplier_by_sku[sku] = state.suppliers.supplier_ids[sup_idx]
    acc.lt_by_sku_float[sku] = float(lt_eff)

    _l2_update_margin_and_promo(
        ctx, intent, sku, acc, eff_stock, oo, dd, eff_dd, total_pos, lt_eff, gap, demand_mult, cost_e6
    )
    if (
        q_prop > Decimal("0")
        and cost_e6 is not None
        and cost_e6 > 0
        and price_e6 is not None
        and price_e6 > 0
        and eff_dd > Decimal("0")
    ):
        cogs_anual = float(ctx.multiply(ctx.multiply(eff_dd, Decimal("365")), e6_to_decimal(cost_e6)))
        ventas_anual = float(ctx.multiply(ctx.multiply(eff_dd, Decimal("365")), e6_to_decimal(price_e6)))
        inv_val = float(ctx.multiply(eff_stock, e6_to_decimal(cost_e6)))
        monto = float(ctx.multiply(q_prop, e6_to_decimal(cost_e6)))
        if cogs_anual > 0 and ventas_anual > 0:
            acc.reference_compra_paths[sku] = compra_paths(
                monto_compra=monto,
                inventario_actual_valor=inv_val,
                cogs_anual=cogs_anual,
                ventas_anual=ventas_anual,
                dio_objetivo_max=60.0,
                lead_time_dias=float(lt_eff),
            )


def _l2_finalize(
    law_id: LawId,
    state: CanonicalWorldState,
    acc: _L2Accum,
    l1_degraded: bool,
    context: dict[str, object] | None,
) -> LawVerdict:
    if acc.missing:
        unique_missing = tuple(dict.fromkeys(acc.missing))
        if context is not None:
            context[law_id] = {
                "l2_unevaluable": True,
                "partial_runway_days": acc.partial_runway,
                "margin_at_risk_e6": None,
                "staggered_delivery_recommended": False,
            }
        return LawVerdict(
            law_id=law_id,
            status="NOT_EVALUABLE",
            evidence_chip=NO_MEDIDO,
            metric_value=None,
            limit_value=None,
            missing_columns=unique_missing,
            risk_if_skipped="Quiebre asegurado durante el plazo de reposición o cambio de proveedor sin lead time medido ni on_order.",
            detail="Faltan insumos medidos de cobertura (lead_time_measured/p90/std u on_order); prohibido sustituir por LEAD_TIME_DECLARED.",
        )

    proposal = build_proposal(
        acc.needs,
        supplier_by_sku=acc.supplier_by_sku,
        lead_time_days=acc.lt_by_sku_float,
        today=state.as_of_date or date(2026, 11, 23),
    )
    promo_checks = (
        check_promo_coverage(tuple(acc.demand_lines), tuple(acc.purchase_lines))
        if acc.demand_lines
        else ()
    )
    promo_failed = acc.promo_unit_gap_failed or any(not c.passed for c in promo_checks)
    has_gap = acc.worst_gap > Decimal("0") or promo_failed
    chip: EvidenceChip = DECLARADO if l1_degraded else MEDIDO

    if context is not None:
        context[law_id] = {
            "l2_unevaluable": False,
            "lead_time_source": LEAD_TIME_MEASURED,
            "worst_lead_time_p90": acc.worst_lt,
            "worst_runway_days": acc.worst_runway,
            "min_viable_delay_days": max(Decimal("0"), acc.min_viable_delay),
            "margin_at_risk_e6": acc.total_margin_at_risk_e6,
            "staggered_delivery_recommended": has_gap,
            "promo_checks": promo_checks,
            "proposal_orders": len(proposal.orders),
            "compra_paths": acc.reference_compra_paths,
        }

    if has_gap:
        margin_txt = (
            f"margen en riesgo ${e6_to_decimal(acc.total_margin_at_risk_e6):,.2f}"
            if acc.total_margin_at_risk_e6 is not None
            else "margen en riesgo no medido (falta list_price_e6 o unit_cost_e6)"
        )
        return LawVerdict(
            law_id=law_id,
            status="VIOLATIONS",
            evidence_chip=chip,
            metric_value=acc.worst_lt,
            limit_value=acc.worst_runway,
            risk_if_skipped=(
                f"Quiebre asegurado en hueco de {max(Decimal('0'), acc.worst_gap):.2f} días "
                f"({margin_txt}); activar entrega escalonada o postergar campaña."
            ),
            detail=(
                f"lead_time_p90 medido ({acc.worst_lt:.2f}d) excede runway efectivo ({acc.worst_runway:.2f}d)"
                + ("; check_promo_coverage=FAILED" if promo_failed else "")
                + (f"; chip degradado a '{DECLARADO}' por L1" if l1_degraded else "")
            ),
        )

    return LawVerdict(
        law_id=law_id,
        status="PASSED",
        evidence_chip=chip,
        metric_value=acc.worst_lt,
        limit_value=acc.worst_runway,
        detail=(
            f"Cobertura suficiente: lead_time_p90 medido ({acc.worst_lt:.2f}d) <= runway ({acc.worst_runway:.2f}d)."
        ),
    )


class L2TiempoCoberturaGate:
    """L2: verifica `lead_time_p90` medido vs. `runway`, cobertura promo y margen en riesgo."""

    law_id: LawId = "L2_TIEMPO_COBERTURA"

    def evaluate(
        self,
        state: CanonicalWorldState,
        intent: PerturbationIntent,
        *,
        context: dict[str, object] | None = None,
    ) -> LawVerdict:
        ctx = decimal_ctx()
        skus = _target_skus(state, intent)
        if not skus:
            return LawVerdict(
                law_id=self.law_id,
                status="NOT_EVALUABLE",
                evidence_chip=NO_MEDIDO,
                metric_value=None,
                limit_value=None,
                missing_columns=("sku_ids",),
                risk_if_skipped="Sin SKUs objetivo; no es posible verificar cobertura contra lead time.",
            )

        l1_eff_map, l1_degraded = _l2_extract_l1_info(context)
        params = _l2_parse_intent_params(ctx, intent)
        acc = _L2Accum(
            missing=[],
            partial_runway={},
            worst_gap=Decimal("-999999"),
            worst_lt=Decimal("0"),
            worst_runway=Decimal("0"),
            total_margin_at_risk_e6=0,
            needs=[],
            supplier_by_sku={},
            lt_by_sku_float={},
            demand_lines=[],
            purchase_lines=[],
            promo_unit_gap_failed=False,
            reference_compra_paths={},
            min_viable_delay=Decimal("0"),
        )
        for sku in skus:
            _l2_eval_sku(ctx, state, intent, sku, acc, params, l1_eff_map)
        return _l2_finalize(self.law_id, state, acc, l1_degraded, context)


# ── L3: Espacio Físico (m3) ──────────────────────────────────────────────────


def _l3_parse_lot_qtys(intent: PerturbationIntent, sku: str, q_peak: Decimal) -> list[Decimal] | None:
    raw = intent.proposed_delta.get(f"lot_qtys:{sku}")
    if raw is None or not isinstance(raw, str) or not raw.strip():
        return None
    parts = [to_decimal(p.strip()) for p in raw.split(",") if p.strip()]
    if not parts or sum(parts, Decimal("0")) != q_peak:
        return None
    return parts


def _l3_collect_zone_demands(
    state: CanonicalWorldState,
    intent: PerturbationIntent,
    skus: tuple[str, ...],
    loc_id: str | None,
) -> tuple[list[SkuZoneDemand], list[str], list[str], Decimal]:
    splits = _delivery_splits(intent)
    demands: list[SkuZoneDemand] = []
    missing: list[str] = []
    fault_msgs: list[str] = []
    total_mass_check = Decimal("0")
    zones = [z for z in state.space.zones if loc_id is None or z.location_id == loc_id]
    if not zones:
        missing.append("storage_zones")
        return demands, missing, fault_msgs, total_mass_check

    for sku in skus:
        if sku not in state.space.sku_ids:
            missing.extend(["master_case_dims_mm", "sku_thermal_class"])
            continue
        idx = state.space.sku_ids.index(sku)
        pkg = state.space.packaging_specs[idx] if (state.space.has_packaging.size > idx and bool(state.space.has_packaging[idx])) else None
        if pkg is None:
            missing.append("master_case_dims_mm")
            continue
        if pkg.pallet is None:
            missing.append("pallet_pattern_ti_hi")
            continue
        has_zp = state.space.has_sku_zone_profile.size > idx and bool(state.space.has_sku_zone_profile[idx])
        if not has_zp:
            missing.extend(["sku_thermal_class", "sku_hold_status"])
            continue

        q_peak = _peak_wave_qty(_proposed_total_qty_for_sku(state, intent, sku), splits)
        lots = _l3_parse_lot_qtys(intent, sku, q_peak)
        proj: PackagingProjection = project_units(pkg, q_peak, lot_qtys=lots)
        if proj.faults:
            fault_msgs.extend(f"{sku}:{f.code}:{f.message}" for f in proj.faults)
        total_mass_check = decimal_ctx().add(total_mass_check, proj.gross_mass_kg)
        t_raw = state.space.sku_thermal_class[idx] or "DRY"
        h_raw = state.space.sku_hold_status[idx] or "RELEASED"
        hm_raw = state.space.sku_hazmat_class[idx] if state.space.sku_hazmat_class else None
        food_flag = bool(state.space.sku_is_food_grade[idx]) if state.space.sku_is_food_grade.size > idx else False
        demands.append(
            SkuZoneDemand(
                sku_id=sku,
                thermal_class=t_raw,  # type: ignore[arg-type]
                hold_status=h_raw,  # type: ignore[arg-type]
                hazmat_class=hm_raw,
                is_food_grade=food_flag,
                pallets_required=proj.pallets_required or 0,
                max_single_pallet_gross_kg=proj.max_single_pallet_gross_kg,
                pallet_height_mm=proj.pallet_height_mm,
                occupied_volume_m3=proj.discrete_pallet_envelope_m3 or proj.discrete_cases_volume_m3,
                honeycombing_wasted_m3=proj.honeycombing_wasted_m3,
                gross_mass_kg=proj.gross_mass_kg,
                requires_ground_containment=(hm_raw is not None),
            )
        )
    return demands, missing, fault_msgs, total_mass_check


def _l3_evaluate_zones(
    law_id: LawId,
    state: CanonicalWorldState,
    intent: PerturbationIntent,
    skus: tuple[str, ...],
    loc_id: str | None,
    context: dict[str, object] | None,
) -> LawVerdict:
    demands, missing, fault_msgs, _ = _l3_collect_zone_demands(state, intent, skus, loc_id)
    if missing or not skus:
        unique_missing = tuple(dict.fromkeys(missing or ["sku_ids"]))
        if context is not None:
            context[law_id] = {"l3_unevaluable": True, "volume_conservation_delta_e6": 0}
        return LawVerdict(
            law_id=law_id,
            status="NOT_EVALUABLE",
            evidence_chip=NO_MEDIDO,
            metric_value=None,
            limit_value=None,
            missing_columns=unique_missing,
            risk_if_skipped="Asignar pallets incompatibles por temperatura, cuarentena, HazMat o peso de rack.",
            detail="Faltan especificaciones discretas de empaque (Ti x Hi) o perfil ortogonal de zona por SKU.",
        )

    zones = tuple(z for z in state.space.zones if loc_id is None or z.location_id == loc_id)
    allow_3pl = _delta_flag(intent.proposed_delta, ("allow_3pl_overflow",))
    overflow_days = _delta_decimal(intent.proposed_delta, ("overflow_days",), default=Decimal("30")) or Decimal("30")
    ev = evaluate_zone_capacity(zones, demands, allow_3pl_overflow=allow_3pl, overflow_days=overflow_days)
    total_free_pos = sum(z.free_positions for z in zones)
    ov_pallets_total = sum(ev.overflow_pallets_by_zone.values())

    if context is not None:
        context[law_id] = {
            "l3_unevaluable": False,
            "zone_mode": "orthogonal_discrete",
            "added_pallets": ev.total_added_pallets,
            "added_volume_m3": ev.total_occupied_m3,
            "honeycombing_wasted_m3": ev.total_honeycombing_m3,
            "overflow_pallets": ov_pallets_total,
            "overflow_m3": Decimal(ov_pallets_total),
            "overflow_3pl_fee_e6": ev.overflow_3pl_fee_e6,
            "missing_zone_3pl_rate": ev.missing_zone_3pl_rate,
            "structural_weight_checked": ev.structural_weight_checked,
            "zone_breaches": tuple(f"{b.zone_id}:{b.code}:{b.sku_id}" for b in ev.breaches),
            "master_faults": tuple(fault_msgs),
            "volume_conservation_delta_e6": ev.volume_conservation_delta_e6,
            "pallet_conservation_delta": ev.pallet_conservation_delta,
            "mass_conservation_delta_e6": ev.mass_conservation_delta_e6,
        }

    chip: EvidenceChip = MEDIDO if ev.structural_weight_checked else DECLARADO
    if fault_msgs or not ev.is_feasible:
        all_reasons = list(fault_msgs) + [f"{b.zone_id}:{b.code}: {b.detail}" for b in ev.breaches]
        return LawVerdict(
            law_id=law_id,
            status="VIOLATIONS",
            evidence_chip=chip,
            metric_value=Decimal(ev.total_added_pallets),
            limit_value=Decimal(total_free_pos),
            risk_if_skipped="Desborde de zona no fungible, sobrecarga estructural de rack o mezcla prohibida HazMat/cuarentena.",
            detail="; ".join(all_reasons),
        )
    if ev.overflow_covered_by_3pl and ev.overflow_3pl_fee_e6 is not None:
        return LawVerdict(
            law_id=law_id,
            status="PASSED",
            evidence_chip=DECLARADO,
            metric_value=Decimal(ev.total_added_pallets),
            limit_value=Decimal(total_free_pos),
            detail=f"Overflow de {ov_pallets_total} pallet(s) cubierto por tarifa 3PL de zona (${e6_to_decimal(ev.overflow_3pl_fee_e6):,.2f}).",
        )
    return LawVerdict(
        law_id=law_id,
        status="PASSED",
        evidence_chip=chip,
        metric_value=Decimal(ev.total_added_pallets),
        limit_value=Decimal(total_free_pos),
        detail=f"{ev.total_added_pallets} pallet(s) asignados dentro de zonas compatibles (honeycombing {ev.total_honeycombing_m3:.2f} m3).",
    )


def _l3_evaluate_packaging_scalar(
    law_id: LawId,
    state: CanonicalWorldState,
    intent: PerturbationIntent,
    skus: tuple[str, ...],
    loc_idx: int,
    context: dict[str, object] | None,
) -> LawVerdict:
    ctx = decimal_ctx()
    used_m3 = _read_float_dec(state.space.used_volume_m3, state.space.has_used_volume, loc_idx)
    avail_m3 = _read_float_dec(state.space.available_volume_m3, state.space.has_available_volume, loc_idx)
    if used_m3 is None or avail_m3 is None:
        if context is not None:
            context[law_id] = {"l3_unevaluable": True, "volume_conservation_delta_e6": 0}
        return LawVerdict(
            law_id=law_id,
            status="NOT_EVALUABLE",
            evidence_chip=NO_MEDIDO,
            metric_value=None,
            limit_value=None,
            missing_columns=("used_volume_m3", "available_volume_m3"),
            risk_if_skipped="Desborde de bodega o arriendo 3PL no presupuestado.",
            detail="Faltan datos físicos de capacidad cúbica de bodega.",
        )

    splits = _delivery_splits(intent)
    used_e6 = decimal_to_e6(used_m3)
    added_m3 = Decimal("0")
    per_sku_e6: list[int] = []
    missing_pallet_pattern = False
    fault_msgs: list[str] = []
    honey_total = Decimal("0")
    for sku in skus:
        pkg = state.space.sku_packaging(sku)
        q_peak = _peak_wave_qty(_proposed_total_qty_for_sku(state, intent, sku), splits)
        if pkg is not None:
            proj = project_units(pkg, q_peak, lot_qtys=_l3_parse_lot_qtys(intent, sku, q_peak))
            if proj.faults:
                fault_msgs.extend(f"{sku}:{f.code}:{f.message}" for f in proj.faults)
            if proj.discrete_pallet_envelope_m3 is None:
                missing_pallet_pattern = True
            vol_dec = proj.discrete_pallet_envelope_m3 or proj.discrete_cases_volume_m3
            honey_total = ctx.add(honey_total, proj.honeycombing_wasted_m3)
        else:
            uv = state.space.sku_unit_volume(sku)
            if uv is None:
                if context is not None:
                    context[law_id] = {"l3_unevaluable": True, "volume_conservation_delta_e6": 0}
                return LawVerdict(
                    law_id=law_id,
                    status="NOT_EVALUABLE",
                    evidence_chip=NO_MEDIDO,
                    metric_value=None,
                    limit_value=None,
                    missing_columns=("master_case_dims_mm", "unit_volume_m3"),
                    risk_if_skipped="Desborde de bodega sin dimensiones físicas de empaque.",
                    detail="Falta PackagingSpec o unit_volume_m3 para el SKU objetivo.",
                )
            vol_dec = ctx.multiply(e6_to_decimal(decimal_to_e6(uv)), q_peak)
        added_m3 = ctx.add(added_m3, vol_dec)
        per_sku_e6.append(decimal_to_e6(vol_dec))

    projected_m3 = ctx.add(e6_to_decimal(used_e6), added_m3)
    vol_delta_e6 = (decimal_to_e6(projected_m3) - used_e6) - sum(per_sku_e6)
    chip: EvidenceChip = DECLARADO if missing_pallet_pattern else MEDIDO
    if context is not None:
        context[law_id] = {
            "l3_unevaluable": False,
            "zone_mode": "packaging_scalar",
            "added_volume_m3": added_m3,
            "projected_volume_m3": projected_m3,
            "available_volume_m3": avail_m3,
            "honeycombing_wasted_m3": honey_total,
            "missing_pallet_pattern": missing_pallet_pattern,
            "overflow_m3": max(Decimal("0"), ctx.subtract(projected_m3, avail_m3)),
            "volume_conservation_delta_e6": vol_delta_e6,
        }
    if fault_msgs or projected_m3 > avail_m3:
        return LawVerdict(
            law_id=law_id,
            status="VIOLATIONS",
            evidence_chip=chip,
            metric_value=projected_m3,
            limit_value=avail_m3,
            risk_if_skipped="Desborde físico de bodega considerando cubo discreto y honeycombing.",
            detail="; ".join(fault_msgs) if fault_msgs else f"Cubo discreto proyectado {projected_m3:.2f} m3 > {avail_m3:.2f} m3.",
        )
    return LawVerdict(
        law_id=law_id,
        status="PASSED",
        evidence_chip=chip,
        metric_value=projected_m3,
        limit_value=avail_m3,
        detail=f"Cubo discreto proyectado {projected_m3:.2f} m3 <= {avail_m3:.2f} m3.",
    )


class L3EspacioM3Gate:
    """L3: verifica capacidad física (zonas ortogonales discretas o cubo m3 legado)."""

    law_id: LawId = "L3_ESPACIO_M3"

    def evaluate(
        self,
        state: CanonicalWorldState,
        intent: PerturbationIntent,
        *,
        context: dict[str, object] | None = None,
    ) -> LawVerdict:
        ctx = decimal_ctx()
        skus = _target_skus(state, intent)
        loc_id = str(intent.proposed_delta.get("location_id", "")).strip() or None
        if state.space.has_zones:
            return _l3_evaluate_zones(self.law_id, state, intent, skus, loc_id, context)

        loc_idx = state.space.location_index(loc_id)
        if loc_idx is not None and bool(state.space.has_packaging.size > 0 and state.space.has_packaging.any()):
            return _l3_evaluate_packaging_scalar(self.law_id, state, intent, skus, loc_idx, context)

        missing: list[str] = []
        if loc_idx is None:
            missing.extend(["used_volume_m3", "available_volume_m3"])
        else:
            used_m3 = _read_float_dec(state.space.used_volume_m3, state.space.has_used_volume, loc_idx)
            avail_m3 = _read_float_dec(
                state.space.available_volume_m3, state.space.has_available_volume, loc_idx
            )
            if used_m3 is None:
                missing.append("used_volume_m3")
            if avail_m3 is None:
                missing.append("available_volume_m3")

        sku_vols: dict[str, Decimal] = {}
        for sku in skus:
            uv = state.space.sku_unit_volume(sku)
            if uv is None:
                missing.append("unit_volume_m3")
            else:
                sku_vols[sku] = uv

        if missing or not skus:
            unique_missing = tuple(dict.fromkeys(missing or ["sku_ids"]))
            if context is not None:
                context[self.law_id] = {"l3_unevaluable": True, "volume_conservation_delta_e6": 0}
            return LawVerdict(
                law_id=self.law_id,
                status="NOT_EVALUABLE",
                evidence_chip=NO_MEDIDO,
                metric_value=None,
                limit_value=None,
                missing_columns=unique_missing,
                risk_if_skipped="Desborde de bodega, pasillos bloqueados o arriendo 3PL de emergencia no presupuestado.",
                detail="Faltan datos físicos de volumen unitario o capacidad cúbica (m3) de bodega.",
            )

        assert loc_idx is not None
        used_m3 = _read_float_dec(state.space.used_volume_m3, state.space.has_used_volume, loc_idx)
        avail_m3 = _read_float_dec(
            state.space.available_volume_m3, state.space.has_available_volume, loc_idx
        )
        assert used_m3 is not None and avail_m3 is not None

        splits = _delivery_splits(intent)
        used_m3_e6 = decimal_to_e6(used_m3)
        added_m3_exact = Decimal("0")
        per_sku_added_e6: list[int] = []
        for sku in skus:
            q_total = _proposed_total_qty_for_sku(state, intent, sku)
            q_peak = _peak_wave_qty(q_total, splits)
            uv_e6 = decimal_to_e6(sku_vols[sku])
            uv_quant = e6_to_decimal(uv_e6)
            _ = required_space(float(uv_quant), float(q_peak))
            sku_vol_dec = ctx.multiply(uv_quant, q_peak)
            added_m3_exact = ctx.add(added_m3_exact, sku_vol_dec)
            per_sku_added_e6.append(decimal_to_e6(sku_vol_dec))

        # Verificación independiente (no tautológica): delta de proyección total en bodega vs. suma por SKU.
        projected_m3 = ctx.add(e6_to_decimal(used_m3_e6), added_m3_exact)
        projected_m3_e6 = decimal_to_e6(projected_m3)
        volume_conservation_delta_e6 = (projected_m3_e6 - used_m3_e6) - sum(per_sku_added_e6)
        util_ratio = warehouse_utilization(float(projected_m3), float(avail_m3))

        overflow_m3 = max(Decimal("0"), ctx.subtract(projected_m3, avail_m3))
        allow_3pl = _delta_flag(intent.proposed_delta, ("allow_3pl_overflow",))
        overflow_rate_e6 = _read_int(
            state.space.overflow_3pl_cost_m3_day_e6, state.space.has_overflow_3pl_cost, loc_idx
        )
        overflow_days = _delta_decimal(
            intent.proposed_delta, ("overflow_days",), default=Decimal("30")
        ) or Decimal("30")
        overflow_fee_e6: int | None = None
        if overflow_m3 > Decimal("0") and overflow_rate_e6 is not None:
            overflow_fee_e6 = decimal_to_e6(
                ctx.multiply(ctx.multiply(overflow_m3, overflow_days), e6_to_decimal(overflow_rate_e6))
            )

        if context is not None:
            context[self.law_id] = {
                "l3_unevaluable": False,
                "added_volume_m3": added_m3_exact,
                "projected_volume_m3": projected_m3,
                "available_volume_m3": avail_m3,
                "utilization": to_decimal(util_ratio) if math.isfinite(util_ratio) else None,
                "overflow_m3": overflow_m3,
                "overflow_3pl_fee_e6": overflow_fee_e6,
                "volume_conservation_delta_e6": volume_conservation_delta_e6,
            }

        if projected_m3 > avail_m3:
            if allow_3pl and overflow_fee_e6 is not None:
                return LawVerdict(
                    law_id=self.law_id,
                    status="PASSED",
                    evidence_chip=DECLARADO,
                    metric_value=projected_m3,
                    limit_value=avail_m3,
                    detail=(
                        f"Overflow de {overflow_m3:.2f} m3 cubierto con tarifa explícita 3PL "
                        f"(${e6_to_decimal(overflow_fee_e6):,.2f})."
                    ),
                )
            return LawVerdict(
                law_id=self.law_id,
                status="VIOLATIONS",
                evidence_chip=MEDIDO,
                metric_value=projected_m3,
                limit_value=avail_m3,
                risk_if_skipped=(
                    f"Desborde físico de {overflow_m3:.2f} m3 sobre techo {avail_m3:.2f} m3 "
                    "sin tarifa 3PL autorizada ni entregas escalonadas."
                ),
                detail=(
                    f"Cubo proyectado {projected_m3:.2f} m3 > disponible {avail_m3:.2f} m3 "
                    f"(utilización {util_ratio:.1%})."
                ),
            )

        return LawVerdict(
            law_id=self.law_id,
            status="PASSED",
            evidence_chip=MEDIDO,
            metric_value=projected_m3,
            limit_value=avail_m3,
            detail=(
                f"Cubo proyectado {projected_m3:.2f} m3 <= disponible {avail_m3:.2f} m3 "
                f"(utilización {util_ratio:.1%})."
            ),
        )


# ── L4: Absorción y Entropía (Vida útil perecible + E&O) ─────────────────────


@dataclass
class _L4Accum:
    missing: list[str]
    eo_blocked_skus: list[str]
    excess_or_dead_skus: list[str]
    spoilage_violations: list[str]
    total_forced_moq_penalty_e6: int | None
    total_spoilage_units: Decimal
    worst_metric: Decimal
    worst_limit: Decimal
    worst_excess_ratio: Decimal


def _l4_resolve_moq_and_mult(
    state: CanonicalWorldState,
    intent: PerturbationIntent,
    sku: str,
    splits: int,
) -> tuple[float | None, float | None]:
    sup_idx = state.suppliers.primary_index_for_sku(sku)
    moq_f: float | None = None
    mult_f: float | None = None
    if sup_idx is not None:
        moq_d = _read_float_dec(state.suppliers.moq, state.suppliers.has_moq, sup_idx)
        if moq_d is not None and splits <= 1:
            moq_f = float(moq_d)
        mult_d = _read_float_dec(
            state.suppliers.order_multiple, state.suppliers.has_order_multiple, sup_idx
        )
        if mult_d is not None:
            mult_f = float(mult_d)
    moq_override = _delta_decimal(intent.proposed_delta, ("moq_qty",))
    if moq_override is not None and splits <= 1:
        moq_f = float(moq_override)
    return moq_f, mult_f


def _l4_eval_perishable(
    ctx: Any,
    state: CanonicalWorldState,
    intent: PerturbationIntent,
    sku: str,
    idx: int,
    eff_stock: Decimal,
    dd: Decimal,
    sl: Decimal,
    unit_cost_f: float,
    cost_e6: int | None,
    q_total: Decimal,
    q_wave: Decimal,
    splits: int,
    buying_intent: bool,
    acc: _L4Accum,
) -> None:
    gating = float(state.skus.channel_gating_pct[idx])
    moq_f, mult_f = _l4_resolve_moq_and_mult(state, intent, sku, splits)
    eff_sl = effective_shelf_life(
        float(sl),
        channel_gating_pct=gating,
        transit_lead_time_days=0.0,
    )
    rop = _read_float_dec(state.skus.reorder_point, state.skus.has_reorder_point, idx)
    s_val = rop if rop is not None else eff_stock
    apply_moq = buying_intent and q_total > Decimal("0")

    plimit = bound_order_quantity_by_expiry(
        unconstrained_q=float(q_wave),
        reorder_point=float(s_val),
        daily_demand=float(dd),
        shelf_life_days=eff_sl,
        unit_cost=unit_cost_f,
        moq=moq_f if apply_moq else None,
        order_multiple=mult_f,
    )
    absorption_cap = ctx.multiply(dd, to_decimal(eff_sl))
    effective_batch = max(
        q_wave,
        to_decimal(moq_f) if (moq_f and apply_moq) else Decimal("0"),
    )
    system_load = ctx.add(s_val, effective_batch)

    violated_perish = (
        plimit.verdict in ("moq_forces_spoilage", "unviable_turnover_too_slow")
        or (q_wave > Decimal("0") and system_load > absorption_cap)
    )
    if violated_perish:
        acc.spoilage_violations.append(f"{sku}({plimit.verdict})")
        # Jamás reportar $0 de penalización monetaria si falta unit_cost_e6.
        if cost_e6 is None:
            acc.total_forced_moq_penalty_e6 = None
        elif acc.total_forced_moq_penalty_e6 is not None:
            acc.total_forced_moq_penalty_e6 += decimal_to_e6(plimit.forced_moq_penalty_usd)
        acc.total_spoilage_units = ctx.add(
            acc.total_spoilage_units, to_decimal(plimit.spoilage_risk_units)
        )
        ratio = (
            ctx.divide(system_load, absorption_cap)
            if absorption_cap > Decimal("0")
            else Decimal("999999")
        )
        if ratio > acc.worst_excess_ratio:
            acc.worst_excess_ratio = ratio
            acc.worst_metric = system_load
            acc.worst_limit = absorption_cap
    elif acc.worst_excess_ratio < Decimal("0"):
        acc.worst_metric = system_load
        acc.worst_limit = absorption_cap


def _l4_eval_sku(
    ctx: Any,
    state: CanonicalWorldState,
    intent: PerturbationIntent,
    sku: str,
    l1_eff_map: dict[str, Decimal],
    splits: int,
    buying_intent: bool,
    acc: _L4Accum,
) -> None:
    if sku not in state.skus.sku_ids:
        acc.missing.append(f"sku:{sku}")
        return
    idx = state.skus.index_of(sku)
    book = _read_float_dec(state.skus.book_on_hand, state.skus.has_book_on_hand, idx)
    dd = _read_float_dec(state.skus.daily_demand, state.skus.has_daily_demand, idx)
    if book is None:
        acc.missing.append("book_on_hand")
    if dd is None:
        acc.missing.append("daily_demand")

    is_perish = bool(state.skus.is_perishable[idx])
    sl = _read_float_dec(state.skus.shelf_life_days, state.skus.has_shelf_life, idx)
    if is_perish and sl is None:
        acc.missing.append("shelf_life_days")
    if book is None or dd is None or (is_perish and sl is None):
        return

    eff_stock = l1_eff_map.get(sku, max(Decimal("0"), book))
    cost_e6 = _read_int(state.skus.unit_cost_e6, state.skus.has_unit_cost, idx)
    unit_cost_f = float(e6_to_decimal(cost_e6)) if cost_e6 is not None else 0.0
    idle = _read_float_dec(
        state.skus.days_since_last_sale, state.skus.has_days_since_last_sale, idx
    )

    eo = classify_sku(
        SkuStock(
            product_id=sku,
            on_hand=float(eff_stock),
            daily_demand=float(dd),
            unit_cost=unit_cost_f,
            days_since_last_sale=None if idle is None else float(idle),
        )
    )
    if eo.classification in (EXCESS, DEAD):
        acc.excess_or_dead_skus.append(sku)

    q_total = _proposed_total_qty_for_sku(state, intent, sku)
    q_wave = _peak_wave_qty(q_total, splits)
    if eo.classification in (EXCESS, DEAD) and buying_intent and q_total > Decimal("0"):
        acc.eo_blocked_skus.append(f"{sku}({eo.classification})")
        cover_dec = to_decimal(eo.days_of_cover) if math.isfinite(eo.days_of_cover) else Decimal("999999")
        ratio = ctx.divide(cover_dec, Decimal("90"))
        if ratio > acc.worst_excess_ratio:
            acc.worst_excess_ratio = ratio
            acc.worst_metric = cover_dec
            acc.worst_limit = Decimal("90")

    if sl is not None:
        _l4_eval_perishable(
            ctx, state, intent, sku, idx, eff_stock, dd, sl, unit_cost_f, cost_e6, q_total, q_wave, splits, buying_intent, acc
        )
    elif acc.worst_excess_ratio < Decimal("0"):
        cover_dec = to_decimal(eo.days_of_cover) if math.isfinite(eo.days_of_cover) else Decimal("999999")
        acc.worst_metric = cover_dec
        acc.worst_limit = Decimal("90")


def _l4_finalize(
    law_id: LawId,
    acc: _L4Accum,
    context: dict[str, object] | None,
) -> LawVerdict:
    if acc.missing:
        unique_missing = tuple(dict.fromkeys(acc.missing))
        if context is not None:
            context[law_id] = {"l4_unevaluable": True}
        return LawVerdict(
            law_id=law_id,
            status="NOT_EVALUABLE",
            evidence_chip=NO_MEDIDO,
            metric_value=None,
            limit_value=None,
            missing_columns=unique_missing,
            risk_if_skipped="Merma garantizada por vencimiento o acumulación de capital muerto E&O.",
            detail="Falta shelf_life_days en categoría perecible o demanda/stock medidos.",
        )

    if context is not None:
        context[law_id] = {
            "l4_unevaluable": False,
            "eo_blocked_skus": tuple(acc.eo_blocked_skus),
            "excess_or_dead_skus": tuple(acc.excess_or_dead_skus),
            "spoilage_violations": tuple(acc.spoilage_violations),
            "forced_moq_penalty_e6": acc.total_forced_moq_penalty_e6,
            "spoilage_risk_units": acc.total_spoilage_units,
        }

    if acc.eo_blocked_skus or acc.spoilage_violations:
        reasons: list[str] = []
        if acc.spoilage_violations:
            pen_txt = (
                f"penalización MOQ ${e6_to_decimal(acc.total_forced_moq_penalty_e6):,.2f}"
                if acc.total_forced_moq_penalty_e6 is not None
                else "penalización monetaria no medida (falta unit_cost_e6)"
            )
            reasons.append(
                f"caducidad/MOQ excede absorción en {', '.join(acc.spoilage_violations)} ({pen_txt})"
            )
        if acc.eo_blocked_skus:
            reasons.append(
                f"compra de volumen bloqueada en SKUs EXCESS/DEAD: {', '.join(acc.eo_blocked_skus)}"
            )
        return LawVerdict(
            law_id=law_id,
            status="VIOLATIONS",
            evidence_chip=MEDIDO,
            metric_value=acc.worst_metric,
            limit_value=acc.worst_limit,
            risk_if_skipped="Merma garantizada por vencimiento o acumulación de capital muerto sin absorción.",
            detail="; ".join(reasons),
        )

    return LawVerdict(
        law_id=law_id,
        status="PASSED",
        evidence_chip=MEDIDO,
        metric_value=acc.worst_metric,
        limit_value=acc.worst_limit,
        detail="Absorción física y clasificación E&O compatibles con el lote propuesto.",
    )


def _l4_resolve_l1_eff_map(
    state: CanonicalWorldState,
    intent: PerturbationIntent,
    context: dict[str, object] | None,
) -> dict[str, Decimal]:
    """Read L1 physical-mass adjustment, or probe L1 if DAG ordered L4 ahead of L1."""
    l1_info = (context or {}).get("L1_MASA_FISICA") if context is not None else None
    if not isinstance(l1_info, dict):
        probe_ctx: dict[str, object] = {}
        L1MasaFisicaGate().evaluate(state, intent, context=probe_ctx)
        l1_info = probe_ctx.get("L1_MASA_FISICA")
    if not isinstance(l1_info, dict):
        return {}
    return dict(l1_info.get("effective_on_hand", {}))


class L4AbsorcionEntropiaGate:
    """L4: evalúa `perishables.bound_order_quantity_by_expiry` y `excess_obsolete.classify_sku`."""

    law_id: LawId = "L4_ABSORCION_ENTROPIA"

    def evaluate(
        self,
        state: CanonicalWorldState,
        intent: PerturbationIntent,
        *,
        context: dict[str, object] | None = None,
    ) -> LawVerdict:
        ctx = decimal_ctx()
        skus = _target_skus(state, intent)
        if not skus:
            return LawVerdict(
                law_id=self.law_id,
                status="NOT_EVALUABLE",
                evidence_chip=NO_MEDIDO,
                metric_value=None,
                limit_value=None,
                missing_columns=("sku_ids",),
                risk_if_skipped="Sin SKUs objetivo; no es posible verificar absorción ni caducidad.",
            )

        l1_eff_map = _l4_resolve_l1_eff_map(state, intent, context)
        acc = _L4Accum(
            missing=[],
            eo_blocked_skus=[],
            excess_or_dead_skus=[],
            spoilage_violations=[],
            total_forced_moq_penalty_e6=0,
            total_spoilage_units=Decimal("0"),
            worst_metric=Decimal("0"),
            worst_limit=Decimal("90"),
            worst_excess_ratio=Decimal("-1"),
        )
        splits = _delivery_splits(intent)
        buying_intent = intent.kind in ("negotiation", "replenishment", "freight_consolidation")
        for sku in skus:
            _l4_eval_sku(ctx, state, intent, sku, l1_eff_map, splits, buying_intent, acc)
        return _l4_finalize(self.law_id, acc, context)


# ── L5: Flujo de Recepción / Colas / Presión de Bypass B ─────────────────────


def _l5_missing_cols(
    missing_primitives: list[str],
    any_primitive_present: bool,
    direct_b_cannot_apply_delta: bool,
) -> tuple[str, ...]:
    if any_primitive_present or direct_b_cannot_apply_delta:
        return tuple(missing_primitives)
    return (
        "arrival_rate_lambda",
        "exception_prob_pe",
        "service_rate_h",
        "staff_n",
        "bypass_pressure_b",
    )


def _l5_from_primitives(
    ctx: Any,
    state: CanonicalWorldState,
    loc_idx: int,
    lam: Decimal,
    pe: Decimal,
    h: Decimal,
    n_staff: int,
    arr_delta: Decimal | None,
    arr_mult: Decimal | None,
    trucks: Decimal | None,
    splits: int,
) -> tuple[Decimal, Decimal | None, Decimal | None]:
    if h <= Decimal("0") or n_staff <= 0:
        return Decimal("999"), None, None
    lam_eff = lam
    if arr_delta is not None:
        lam_eff = max(Decimal("0"), ctx.add(lam_eff, arr_delta))
    elif arr_mult is not None:
        lam_eff = max(Decimal("0"), ctx.multiply(lam_eff, arr_mult))
    elif trucks is not None and trucks > Decimal("1"):
        lam_eff = max(Decimal("0"), ctx.multiply(lam_eff, trucks))
    if splits > 1:
        lam_eff = ctx.divide(lam_eff, Decimal(splits))

    exc_rate = ctx.multiply(lam_eff, pe)
    cap_rate = ctx.multiply(h, Decimal(n_staff))
    b_val = ctx.divide(exc_rate, cap_rate)
    cushion_val = to_decimal(capacity_cushion(float(cap_rate), float(exc_rate)))
    wq_hours: Decimal | None = None
    if b_val < Decimal("1") and exc_rate > Decimal("0"):
        cva = _read_float_dec(state.dock.cv_arrival, state.dock.has_cv_arrival, loc_idx)
        cvs = _read_float_dec(state.dock.cv_service, state.dock.has_cv_service, loc_idx)
        if cva is not None and cvs is not None:
            qm = ggc_approx(float(exc_rate), float(h), int(n_staff), float(cva), float(cvs))
        else:
            qm = mmc(float(exc_rate), float(h), int(n_staff))
        wq_hours = to_decimal(qm.wq)
    return b_val, wq_hours, cushion_val


def _l5_from_direct_b(
    ctx: Any,
    state: CanonicalWorldState,
    loc_idx: int,
    direct_b: Decimal,
    arr_mult: Decimal | None,
    trucks: Decimal | None,
    splits: int,
) -> tuple[Decimal, Decimal | None]:
    b_val = direct_b
    if arr_mult is not None:
        b_val = max(Decimal("0"), ctx.multiply(b_val, arr_mult))
    elif trucks is not None and trucks > Decimal("1"):
        b_val = max(Decimal("0"), ctx.multiply(b_val, trucks))
    if splits > 1:
        b_val = ctx.divide(b_val, Decimal(splits))
    wq_hours = _read_float_dec(state.dock.queue_wait_wq, state.dock.has_queue_wait, loc_idx)
    return b_val, wq_hours


def _l5_finalize(
    law_id: LawId,
    ctx: Any,
    state: CanonicalWorldState,
    loc_idx: int,
    b_val: Decimal,
    wq_hours: Decimal | None,
    cushion_val: Decimal | None,
    context: dict[str, object] | None,
) -> LawVerdict:
    regimen = regimen_de_b(float(b_val))
    max_wait = _read_float_dec(
        state.dock.max_wait_limit_hours, state.dock.has_max_wait_limit, loc_idx
    )
    wait_breach = max_wait is not None and (
        b_val >= to_decimal(B_SUPERCRITICO) or (wq_hours is not None and wq_hours > max_wait)
    )
    dem_rate_e6 = _read_int(
        state.dock.demurrage_cost_per_hour_e6, state.dock.has_demurrage_cost, loc_idx
    )
    demurrage_e6: int | None = None
    # Jamás fabricar 8h de espera en cola divergente (B >= 1): si wq_hours is None, demurrage queda None.
    if dem_rate_e6 is not None and wq_hours is not None:
        demurrage_e6 = decimal_to_e6(ctx.multiply(wq_hours, e6_to_decimal(dem_rate_e6)))

    if context is not None:
        context[law_id] = {
            "l5_unevaluable": False,
            "bypass_pressure_b": b_val,
            "regimen": regimen,
            "queue_wait_wq": wq_hours,
            "capacity_cushion": cushion_val,
            "demurrage_cost_e6": demurrage_e6,
        }

    if regimen in (CRITICO, SUPERCRITICO) or wait_breach:
        return LawVerdict(
            law_id=law_id,
            status="VIOLATIONS",
            evidence_chip=MEDIDO,
            metric_value=b_val,
            limit_value=BYPASS_CRITICAL_LIMIT,
            risk_if_skipped=(
                f"Zona {regimen} en muelle (B={b_val:.3f} >= {BYPASS_CRITICAL_LIMIT:.2f}): "
                "estadía, colas divergentes y reactivación de atajos que corrompen L1."
            ),
            detail=(
                f"Presión de bypass B={b_val:.3f} ({regimen}); "
                + (f"Wq={wq_hours:.3f}h" if wq_hours is not None else "cola divergente (B>=1, Wq no acotada)")
            ),
        )

    return LawVerdict(
        law_id=law_id,
        status="PASSED",
        evidence_chip=MEDIDO,
        metric_value=b_val,
        limit_value=BYPASS_CRITICAL_LIMIT,
        detail=(
            f"Muelle en régimen {regimen}: B={b_val:.3f} < {BYPASS_CRITICAL_LIMIT:.2f}"
            + (f", Wq={wq_hours:.3f}h." if wq_hours is not None else ".")
        ),
    )


def _l5_evaluate_transport(
    state: CanonicalWorldState,
    intent: PerturbationIntent,
) -> tuple[list[str], EquipmentLoadEvaluation | None]:
    if not state.transport.has_equipment_catalog:
        return [], None
    skus = _target_skus(state, intent)
    if not skus:
        return [], None

    splits = _delivery_splits(intent)
    lines: list[CargoLine] = []
    missing: list[str] = []
    chosen_eq = None
    for sku in skus:
        t_idx = state.transport.index_of(sku)
        if t_idx is None:
            continue
        eq = state.transport.equipment_for_sku(sku)
        if eq is None:
            continue
        chosen_eq = chosen_eq or eq
        w_unit = _read_float_dec(state.transport.unit_gross_weight_kg, state.transport.has_unit_gross_weight, t_idx)
        if w_unit is None:
            missing.append("unit_gross_weight_kg")
            continue
        q_wave = _peak_wave_qty(_proposed_total_qty_for_sku(state, intent, sku), splits)
        pkg = (
            state.transport.packaging_specs[t_idx]
            if bool(state.transport.has_packaging[t_idx])
            else state.space.sku_packaging(sku)
        )
        t_raw = state.transport.thermal_class[t_idx] if bool(state.transport.has_thermal_class[t_idx]) else "DRY"
        t_cls = normalize_thermal_class(t_raw or "DRY")
        hm = state.transport.hazmat_class[t_idx] if bool(state.transport.has_hazmat_class[t_idx]) else None
        is_food = bool(state.transport.is_food_grade[t_idx])
        if pkg is not None:
            proj = project_units(pkg, q_wave)
            lines.append(
                CargoLine(
                    sku_id=sku,
                    qty=q_wave,
                    gross_weight_kg=proj.gross_mass_kg,
                    effective_volume_m3=proj.discrete_pallet_envelope_m3 or proj.discrete_cases_volume_m3,
                    pallets_required=proj.pallets_required,
                    piece_count=max(1, proj.cases_required),
                    piece_dims_mm=pkg.master_case.dims_mm,
                    pallet_height_mm=proj.pallet_height_mm,
                    pallet_footprint_mm=(
                        (pkg.pallet.pallet_base_dims_mm.length_mm, pkg.pallet.pallet_base_dims_mm.width_mm)
                        if pkg.pallet is not None
                        else None
                    ),
                    thermal_class=t_cls,
                    hazmat_class=hm,
                    is_food_grade=is_food,
                )
            )
        else:
            uvol = state.space.sku_unit_volume(sku)
            if uvol is None:
                missing.append("unit_volume_m3")
                continue
            lines.append(
                CargoLine(
                    sku_id=sku,
                    qty=q_wave,
                    gross_weight_kg=decimal_ctx().multiply(q_wave, w_unit),
                    effective_volume_m3=decimal_ctx().multiply(q_wave, uvol),
                    thermal_class=t_cls,
                    hazmat_class=hm,
                    is_food_grade=is_food,
                )
            )
    if missing:
        return missing, None
    if chosen_eq is None or not lines:
        return [], None
    ev = evaluate_equipment_load(
        chosen_eq,
        lines,
        road_jurisdiction=state.transport.road_jurisdiction,
    )
    return [], ev


def _l5_parse_iso(delta: Mapping[str, Decimal | int | str], key: str) -> date | None:
    raw = delta.get(key)
    if raw is None or not isinstance(raw, str) or not raw.strip():
        return None
    return date.fromisoformat(raw.strip()[:10])


def _l5_evaluate_port_clock(
    state: CanonicalWorldState,
    intent: PerturbationIntent,
    equipment_count: int,
) -> tuple[list[str], PortClockEvaluation | None]:
    gate_out = _l5_parse_iso(intent.proposed_delta, "gate_out_date")
    if gate_out is None:
        return [], None
    if not state.comex.has_customs_clock:
        return ["customs_clock"], None
    clock_id = str(intent.proposed_delta.get("clock_id", "")).strip()
    clock = next(
        (c for c in state.comex.customs_clocks if not clock_id or c.clock_id == clock_id),
        None,
    )
    if clock is None:
        return ["customs_clock"], None

    empty_ret = _l5_parse_iso(intent.proposed_delta, "empty_return_date")
    eq_override = _delta_int(intent.proposed_delta, ("equipment_count",))
    eq_n = max(1, eq_override if eq_override is not None else equipment_count)
    aforo_days = 0
    for sh in state.comex.shipments:
        if sh.customs_clock == clock and reconcile_shipment_with_case(sh):
            aforo_days = max(aforo_days, sh.aforo_delay_days_on_conflict)

    ev = clock.evaluate(gate_out, empty_ret, equipment_count=eq_n, aforo_delay_days=aforo_days)
    if ev.status == "NOT_EVALUABLE":
        return list(ev.missing_columns), ev
    return [], ev


def _l5_merge_physical_results(
    law_id: LawId,
    verdict: LawVerdict,
    tr_ev: EquipmentLoadEvaluation | None,
    port_ev: PortClockEvaluation | None,
    context: dict[str, object] | None,
) -> LawVerdict:
    if context is not None and isinstance(context.get(law_id), dict):
        if tr_ev is not None:
            context[law_id]["transport_evaluation"] = tr_ev
        if port_ev is not None:
            context[law_id]["port_clock_evaluation"] = port_ev
            context[law_id]["port_demurrage_e6"] = port_ev.total_e6

    if tr_ev is not None and not tr_ev.is_feasible and verdict.status == "PASSED":
        return LawVerdict(
            law_id=law_id,
            status="VIOLATIONS",
            evidence_chip=MEDIDO,
            metric_value=Decimal(tr_ev.units_required),
            limit_value=Decimal("1"),
            risk_if_skipped="Violación física/normativa de equipo de transporte (cliff vial, puerta o segregación).",
            detail=f"Equipo {tr_ev.equipment_id} bloqueado ({tr_ev.binding_constraint}): " + "; ".join(tr_ev.dimensional_breaches + tr_ev.segregation_breaches),
        )
    if port_ev is not None and port_ev.status == "VIOLATIONS" and verdict.status == "PASSED":
        return LawVerdict(
            law_id=law_id,
            status="VIOLATIONS",
            evidence_chip=MEDIDO,
            metric_value=e6_to_decimal(port_ev.total_e6 or 0),
            limit_value=Decimal("0"),
            risk_if_skipped="Cargos no lineales de demurrage/detention/conexión Reefer por cruce de LFD.",
            detail=f"{port_ev.detail} Total ${e6_to_decimal(port_ev.total_e6 or 0):,.2f} {port_ev.currency}.",
        )
    return verdict


class L5ColasBypassGate:
    """L5: evalúa `B = lambda * pe / (h * n) < 0.80` y cola M/M/c / G/G/c Kingman."""

    law_id: LawId = "L5_COLAS_BYPASS"

    def evaluate(
        self,
        state: CanonicalWorldState,
        intent: PerturbationIntent,
        *,
        context: dict[str, object] | None = None,
    ) -> LawVerdict:
        ctx = decimal_ctx()
        tr_missing, tr_ev = _l5_evaluate_transport(state, intent)
        port_eq_n = 1
        if tr_ev is not None:
            if tr_ev.intermodal_cliff_hit and tr_ev.csc_payload_kg > Decimal("0"):
                port_eq_n = max(1, int(ctx.divide(tr_ev.total_gross_kg, tr_ev.csc_payload_kg).to_integral_value(rounding=ROUND_CEILING)))
            else:
                port_eq_n = max(1, tr_ev.units_required)
        port_missing, port_ev = _l5_evaluate_port_clock(state, intent, port_eq_n)
        if tr_missing or port_missing:
            if context is not None:
                context[self.law_id] = {"l5_unevaluable": True}
            return LawVerdict(
                law_id=self.law_id,
                status="NOT_EVALUABLE",
                evidence_chip=NO_MEDIDO,
                metric_value=None,
                limit_value=None,
                missing_columns=tuple(dict.fromkeys(tr_missing + port_missing)),
                risk_if_skipped="Sobrecarga vial/intermodal, segregación HazMat o estadía portuaria vencida sin medir.",
                detail="Faltan datos físicos de transporte o reloj portuario (discharge_date / tarifario).",
            )

        loc_id = str(intent.proposed_delta.get("location_id", "")).strip() or None
        loc_idx = state.dock.location_index(loc_id)
        if loc_idx is None:
            if tr_ev is not None and not tr_ev.is_feasible:
                if context is not None:
                    context[self.law_id] = {"l5_unevaluable": False, "transport_evaluation": tr_ev}
                return LawVerdict(
                    law_id=self.law_id,
                    status="VIOLATIONS",
                    evidence_chip=MEDIDO,
                    metric_value=Decimal(tr_ev.units_required),
                    limit_value=Decimal("1"),
                    risk_if_skipped="Exceso de carga vial/puerta o segregación prohibida HazMat/térmica en equipo.",
                    detail=f"Restricción de equipo ({tr_ev.binding_constraint}): " + "; ".join(tr_ev.dimensional_breaches + tr_ev.segregation_breaches),
                )
            if context is not None:
                context[self.law_id] = {"l5_unevaluable": True}
            return LawVerdict(
                law_id=self.law_id,
                status="NOT_EVALUABLE",
                evidence_chip=NO_MEDIDO,
                metric_value=None,
                limit_value=None,
                missing_columns=("arrival_rate_lambda", "exception_prob_pe", "service_rate_h", "staff_n"),
                risk_if_skipped="Estadía (demurrage), saturación de muelle y reactivación de atajos que corrompen L1.",
                detail="Sin vista de muelle/flujo de recepción cargada.",
            )

        lam = _read_float_dec(state.dock.arrival_rate_lambda, state.dock.has_arrival_rate, loc_idx)
        pe = _read_float_dec(state.dock.exception_prob_pe, state.dock.has_exception_prob, loc_idx)
        h = _read_float_dec(state.dock.service_rate_h, state.dock.has_service_rate, loc_idx)
        n_staff = _read_int(state.dock.staff_n, state.dock.has_staff_n, loc_idx)
        direct_b = _read_float_dec(
            state.dock.bypass_pressure_b, state.dock.has_bypass_pressure, loc_idx
        )
        primitives = (
            ("arrival_rate_lambda", lam),
            ("exception_prob_pe", pe),
            ("service_rate_h", h),
            ("staff_n", n_staff),
        )
        missing_primitives = [name for name, val in primitives if val is None]
        any_primitive_present = len(missing_primitives) < len(primitives)
        arr_delta = _delta_decimal(intent.proposed_delta, ("arrival_rate_delta", "extra_arrivals_per_shift"))
        arr_mult = _delta_decimal(intent.proposed_delta, ("arrival_rate_multiplier",))
        trucks = _delta_decimal(intent.proposed_delta, ("trucks_consolidated",))
        if trucks is None and tr_ev is not None and tr_ev.units_required > 1:
            trucks = Decimal(tr_ev.units_required)
        splits = _delivery_splits(intent)

        # Si el intent exige perturbación aditiva de llegadas (`arrival_rate_delta`) pero solo hay B directo,
        # no se puede calcular ΔB sin (lambda, pe, h, n): degradar a NOT_EVALUABLE en lugar de ignorarlo.
        direct_b_cannot_apply_delta = bool(missing_primitives) and arr_delta is not None
        if (missing_primitives and (any_primitive_present or direct_b is None)) or direct_b_cannot_apply_delta:
            cols = _l5_missing_cols(missing_primitives, any_primitive_present, direct_b_cannot_apply_delta)
            if context is not None:
                context[self.law_id] = {"l5_unevaluable": True}
            return LawVerdict(
                law_id=self.law_id,
                status="NOT_EVALUABLE",
                evidence_chip=NO_MEDIDO,
                metric_value=None,
                limit_value=None,
                missing_columns=cols,
                risk_if_skipped="Estadía (demurrage), saturación de muelle y reactivación de atajos que corrompen L1.",
                detail="Faltan parámetros de flujo de recepción/excepciones/dotación para evaluar B y Kingman.",
            )

        if not missing_primitives:
            assert lam is not None and pe is not None and h is not None and n_staff is not None
            b_val, wq_hours, cushion_val = _l5_from_primitives(
                ctx, state, loc_idx, lam, pe, h, n_staff, arr_delta, arr_mult, trucks, splits
            )
        else:
            assert direct_b is not None
            b_val, wq_hours = _l5_from_direct_b(
                ctx, state, loc_idx, direct_b, arr_mult, trucks, splits
            )
            cushion_val = None

        verdict = _l5_finalize(self.law_id, ctx, state, loc_idx, b_val, wq_hours, cushion_val, context)
        return _l5_merge_physical_results(self.law_id, verdict, tr_ev, port_ev, context)


# ── L6: Caja Semanal y Presupuesto ───────────────────────────────────────────


@dataclass
class _L6Accum:
    missing: list[str]
    sku_spends_e6: dict[str, int]
    week_added_e6: dict[int, int]
    plan_lines: list[PurchasePlanLine]
    inventory_items: list[InventoryItem]
    total_annual_cogs_e6: int
    total_annual_rev_e6: int


def _l6_validate_weeks(state: CanonicalWorldState, missing: list[str]) -> list[int]:
    if not state.cash.week_indices:
        missing.extend(["cash_cap_week_e6", "committed_outflow_week_e6"])
    valid_weeks: list[int] = []
    for pos, w in enumerate(state.cash.week_indices):
        c_ok = bool(state.cash.has_committed_outflow[pos])
        cap_ok = bool(state.cash.has_cash_cap_week[pos])
        if not c_ok:
            missing.append("committed_outflow_week_e6")
        if not cap_ok:
            missing.append("cash_cap_week_e6")
        if c_ok and cap_ok:
            valid_weeks.append(w)
    if not valid_weeks and not missing:
        missing.extend(["cash_cap_week_e6", "committed_outflow_week_e6"])
    return valid_weeks


def _l6_record_sku_order(
    ctx: Any,
    state: CanonicalWorldState,
    intent: PerturbationIntent,
    sku: str,
    idx: int,
    q_total: Decimal,
    sup_idx: int | None,
    cost_e6: int | None,
    agreed_e6: int | None,
    acc: _L6Accum,
    dpo_delta: int,
    discount_pct: Decimal,
    splits: int,
    split_interval_weeks: int,
) -> None:
    unit_p_override = _delta_int(intent.proposed_delta, (f"unit_price_e6:{sku}", "unit_price_e6"))
    base_p_e6 = unit_p_override if unit_p_override is not None else (
        agreed_e6 if agreed_e6 is not None else cost_e6
    )
    if base_p_e6 is None:
        acc.missing.append("unit_cost_e6")
        return
    if sup_idx is None:
        acc.missing.append("payment_terms_dpo")
        return
    dpo = _read_int(state.suppliers.dpo_days, state.suppliers.has_dpo, sup_idx)
    terms_src = state.suppliers.payment_terms_source[sup_idx]
    if dpo is None or terms_src != TERMS_STATED:
        acc.missing.append("payment_terms_stated")
        return

    eff_p_dec = ctx.multiply(
        e6_to_decimal(base_p_e6),
        max(Decimal("0"), ctx.subtract(Decimal("1"), discount_pct)),
    )
    spend_e6 = decimal_to_e6(ctx.multiply(q_total, eff_p_dec))
    acc.sku_spends_e6[sku] = spend_e6

    due_week = payment_week(max(0, dpo + dpo_delta))
    base_wave = spend_e6 // splits
    rem = spend_e6 - base_wave * splits
    for wave_idx in range(splits):
        w_target = due_week + wave_idx * split_interval_weeks
        wave_amt = base_wave + (rem if wave_idx == 0 else 0)
        if state.cash.cap_at(w_target) is None or state.cash.committed_at(w_target) is None:
            acc.missing.append(f"cash_cap_week_{w_target}")
            continue
        acc.week_added_e6[w_target] = acc.week_added_e6.get(w_target, 0) + wave_amt

    book_d = _read_float_dec(state.skus.book_on_hand, state.skus.has_book_on_hand, idx)
    oo_d = _read_float_dec(state.skus.on_order, state.skus.has_on_order, idx)
    rop_d = _read_float_dec(state.skus.reorder_point, state.skus.has_reorder_point, idx)

    # Jamás sustituir book/oo/rop ausentes por 0.0: solo construir líneas completas con datos reales.
    if state.cash.has_budget_cap and rop_d is None:
        acc.missing.append("reorder_point")
        return
    if book_d is not None and oo_d is not None and rop_d is not None and eff_p_dec > Decimal("0"):
        eff_p_f = float(eff_p_dec)
        acc.plan_lines.append(
            PurchasePlanLine(
                product_id=sku,
                shaped_demand=float(q_total),
                on_hand=float(book_d),
                incoming_po=float(oo_d),
                unit_cost=eff_p_f,
                recommended_order=float(q_total),
                reorder_buffer=float(rop_d),
                projected_position=float(book_d + oo_d),
                order_value=float(e6_to_decimal(spend_e6)),
                payment_terms=f"net_{max(0, dpo + dpo_delta)}",
                payment_terms_source=TERMS_STATED,
                payment_due_days=max(0, dpo + dpo_delta),
                payment_due_week=due_week,
                reorder_buffer_requested=float(rop_d),
            )
        )
        acc.inventory_items.append(
            InventoryItem(
                product_id=sku,
                order_quantity=float(q_total),
                safety_stock=float(rop_d),
                unit_cost=eff_p_f,
            )
        )


def _l6_eval_sku(
    ctx: Any,
    state: CanonicalWorldState,
    intent: PerturbationIntent,
    sku: str,
    acc: _L6Accum,
    dpo_delta: int,
    discount_pct: Decimal,
    splits: int,
    split_interval_weeks: int,
) -> None:
    if sku not in state.skus.sku_ids:
        acc.missing.append(f"sku:{sku}")
        return
    idx = state.skus.index_of(sku)
    q_total = _proposed_total_qty_for_sku(state, intent, sku)
    sup_idx = state.suppliers.primary_index_for_sku(sku)
    cost_e6 = _read_int(state.skus.unit_cost_e6, state.skus.has_unit_cost, idx)
    price_e6 = _read_int(state.skus.list_price_e6, state.skus.has_list_price, idx)
    agreed_e6 = (
        _read_int(state.suppliers.agreed_price_e6, state.suppliers.has_agreed_price, sup_idx)
        if sup_idx is not None
        else None
    )
    dd = _read_float_dec(state.skus.daily_demand, state.skus.has_daily_demand, idx)
    if dd is not None and cost_e6 is not None:
        acc.total_annual_cogs_e6 += decimal_to_e6(
            ctx.multiply(ctx.multiply(dd, Decimal("365")), e6_to_decimal(cost_e6))
        )
    if dd is not None and price_e6 is not None:
        acc.total_annual_rev_e6 += decimal_to_e6(
            ctx.multiply(ctx.multiply(dd, Decimal("365")), e6_to_decimal(price_e6))
        )
    if q_total > Decimal("0"):
        _l6_record_sku_order(
            ctx,
            state,
            intent,
            sku,
            idx,
            q_total,
            sup_idx,
            cost_e6,
            agreed_e6,
            acc,
            dpo_delta,
            discount_pct,
            splits,
            split_interval_weeks,
        )


def _l6_eval_weekly_caps(
    ctx: Any,
    state: CanonicalWorldState,
    valid_weeks: list[int],
    week_added_e6: dict[int, int],
    cut_pct: Decimal,
) -> tuple[int, int, list[int], dict[int, int], dict[int, int], dict[int, int]]:
    worst_over_e6: int | None = None
    worst_projected_e6 = 0
    worst_cap_e6 = 0
    breached_weeks: list[int] = []
    committed_by_week_e6: dict[int, int] = {}
    projected_by_week_e6: dict[int, int] = {}
    effective_cap_by_week_e6: dict[int, int] = {}

    for w in valid_weeks:
        committed = state.cash.committed_at(w)
        cap = state.cash.cap_at(w)
        assert committed is not None and cap is not None
        eff_cap = int(
            ctx.multiply(
                Decimal(cap),
                max(Decimal("0"), ctx.subtract(Decimal("1"), cut_pct)),
            ).to_integral_value(rounding=ROUND_HALF_EVEN)
        )
        proj = committed + week_added_e6.get(w, 0)
        committed_by_week_e6[w] = committed
        projected_by_week_e6[w] = proj
        effective_cap_by_week_e6[w] = eff_cap
        over = proj - eff_cap
        if over > 0:
            breached_weeks.append(w)
        if worst_over_e6 is None or over > worst_over_e6:
            worst_over_e6 = over
            worst_projected_e6 = proj
            worst_cap_e6 = eff_cap

    return (
        worst_projected_e6,
        worst_cap_e6,
        breached_weeks,
        committed_by_week_e6,
        projected_by_week_e6,
        effective_cap_by_week_e6,
    )


def _l6_evaluate_comex_cash(
    state: CanonicalWorldState,
    intent: PerturbationIntent,
    acc: _L6Accum,
) -> dict[str, object]:
    sh_id = str(intent.proposed_delta.get("shipment_id", "")).strip()
    if sh_id and not state.comex.has_shipments:
        acc.missing.append("comex_shipments")
        return {}
    if not state.comex.has_shipments:
        return {}

    gate_out = _l5_parse_iso(intent.proposed_delta, "gate_out_date")
    empty_ret = _l5_parse_iso(intent.proposed_delta, "empty_return_date")
    eq_n = max(1, _delta_int(intent.proposed_delta, ("equipment_count",), default=1) or 1)
    rep_curr = str(intent.proposed_delta.get("reporting_currency", "")).strip() or None

    valuations: list[ImportShipmentValuation] = []
    handoffs: list[BrokerHandoff] = []
    total_proration_delta = 0
    total_vat_e6 = 0
    total_inv_e6 = 0

    for sh in state.comex.shipments:
        if sh_id and sh.shipment_id != sh_id:
            continue
        val = valuate_shipment(
            sh,
            gate_out_date=gate_out,
            empty_return_date=empty_ret,
            equipment_count=eq_n,
            reporting_currency=rep_curr,
        )
        if val.status == "NOT_EVALUABLE":
            acc.missing.extend(val.missing_columns)
            continue
        if sh.clearance_week is None:
            acc.missing.append("clearance_week")
            continue
        if state.cash.cap_at(sh.clearance_week) is None or state.cash.committed_at(sh.clearance_week) is None:
            acc.missing.append(f"cash_cap_week_{sh.clearance_week}")
            continue

        assert val.total_cash_outflow_e6 is not None and val.fob_total_e6 is not None
        assert val.customs_vat_cash_outflow_e6 is not None and val.inventory_landed_cost_e6 is not None
        already_booked = any(line.sku_id in acc.sku_spends_e6 for line in sh.lines)
        if already_booked:
            fob_rep = sum(
                (lv.inventory_landed_cost_e6 - lv.ad_valorem_cash_outflow_e6 - lv.local_charges_e6 - lv.port_charges_e6 - lv.broker_fee_e6)
                for lv in val.lines
            )
            # Mantener en Comex únicamente los costos incrementales fuera del FOB ya registrado por SKU
            add_cash_e6 = max(0, val.total_cash_outflow_e6 - fob_rep)
        else:
            add_cash_e6 = val.total_cash_outflow_e6

        acc.week_added_e6[sh.clearance_week] = acc.week_added_e6.get(sh.clearance_week, 0) + add_cash_e6
        acc.sku_spends_e6[f"COMEX:{sh.shipment_id}"] = add_cash_e6
        valuations.append(val)
        if val.broker_handoff is not None:
            handoffs.append(val.broker_handoff)
        total_proration_delta += val.proration_conservation_delta_e6
        total_vat_e6 += val.customs_vat_cash_outflow_e6
        total_inv_e6 += val.inventory_landed_cost_e6

    active_handoff = next((h for h in handoffs if h.required), handoffs[0] if handoffs else None)
    return {
        "comex_valuations": tuple(valuations),
        "comex_broker_handoff": active_handoff,
        "proration_conservation_delta_e6": total_proration_delta,
        "customs_vat_cash_outflow_e6": total_vat_e6,
        "inventory_landed_cost_e6": total_inv_e6,
    }


def _l6_finalize(
    law_id: LawId,
    ctx: Any,
    state: CanonicalWorldState,
    valid_weeks: list[int],
    acc: _L6Accum,
    cut_pct: Decimal,
    context: dict[str, object] | None,
    comex_meta: Mapping[str, object] | None = None,
) -> LawVerdict:
    if acc.missing:
        unique_missing = tuple(dict.fromkeys(acc.missing))
        if context is not None:
            context[law_id] = {
                "l6_unevaluable": True,
                "cash_conservation_delta_e6": 0,
            }
        return LawVerdict(
            law_id=law_id,
            status="NOT_EVALUABLE",
            evidence_chip=NO_MEDIDO,
            metric_value=None,
            limit_value=None,
            missing_columns=unique_missing,
            risk_if_skipped="Crisis de liquidez semanal aun con un plan rentable en promedio anual.",
            detail="Falta cash_cap_per_week, desembolsos comprometidos, reorder_point o condiciones de pago declaradas (TERMS_STATED).",
        )

    (
        worst_projected_e6,
        worst_cap_e6,
        breached_weeks,
        committed_by_week_e6,
        projected_by_week_e6,
        effective_cap_by_week_e6,
    ) = _l6_eval_weekly_caps(ctx, state, valid_weeks, acc.week_added_e6, cut_pct)

    # Conservación independiente (no tautológica): suma de gasto por SKU vs. delta proyectado sobre calendario semanal.
    total_sku_spend_e6 = sum(acc.sku_spends_e6.values())
    total_calendar_delta_e6 = sum(
        projected_by_week_e6[w] - committed_by_week_e6[w] for w in valid_weeks
    )
    cash_conservation_delta_e6 = total_sku_spend_e6 - total_calendar_delta_e6

    schedule = (
        build_cash_commitment_schedule(
            acc.plan_lines,
            cap_per_week=float(e6_to_decimal(worst_cap_e6)) if worst_cap_e6 > 0 else None,
            as_of=state.as_of_date,
        )
        if acc.plan_lines
        else None
    )
    budget_infeasible = False
    deferred_priority: tuple[str, ...] = ()
    if state.cash.has_budget_cap and state.cash.budget_cap_total_e6 is not None and acc.inventory_items:
        eff_budget = float(
            ctx.multiply(
                e6_to_decimal(state.cash.budget_cap_total_e6),
                max(Decimal("0"), ctx.subtract(Decimal("1"), cut_pct)),
            )
        )
        alloc = allocate_under_budget(acc.inventory_items, eff_budget)
        prioritized = defer_by_priority(alloc, acc.inventory_items)
        budget_infeasible = not prioritized.feasible
        deferred_priority = tuple(
            it.product_id
            for it, req in zip(prioritized.items, acc.inventory_items)
            if it.safety_stock < req.safety_stock
        )

    dpo_release_per_day_e6: int | None = None
    if acc.total_annual_cogs_e6 > 0 and acc.total_annual_rev_e6 > 0:
        crp = cash_release_plan(
            revenue=float(e6_to_decimal(acc.total_annual_rev_e6)),
            cogs=float(e6_to_decimal(acc.total_annual_cogs_e6)),
            dpo_days=1.0,
        )
        dpo_release_per_day_e6 = decimal_to_e6(crp.total_cash_released)

    if context is not None:
        l6_payload: dict[str, object] = {
            "l6_unevaluable": False,
            "total_new_outflow_e6": total_sku_spend_e6,
            "projected_by_week_e6": projected_by_week_e6,
            "effective_cap_by_week_e6": effective_cap_by_week_e6,
            "breached_weeks": tuple(breached_weeks),
            "cash_conservation_delta_e6": cash_conservation_delta_e6,
            "budget_infeasible": budget_infeasible,
            "deferred_priority_skus": deferred_priority,
            "dpo_release_per_day_e6": dpo_release_per_day_e6,
            "schedule_weeks": len(schedule.weeks) if schedule is not None else 0,
        }
        if comex_meta:
            l6_payload.update(comex_meta)
        context[law_id] = l6_payload

    if breached_weeks or budget_infeasible:
        dpo_txt = (
            f"+1 día DPO libera ${e6_to_decimal(dpo_release_per_day_e6):,.2f}."
            if dpo_release_per_day_e6 is not None
            else "liberación DPO no medida (falta list_price_e6 o daily_demand)."
        )
        return LawVerdict(
            law_id=law_id,
            status="VIOLATIONS",
            evidence_chip=MEDIDO,
            metric_value=e6_to_decimal(worst_projected_e6),
            limit_value=e6_to_decimal(worst_cap_e6),
            risk_if_skipped=(
                f"Desembolso semanal (${e6_to_decimal(worst_projected_e6):,.2f}) excede tope "
                f"(${e6_to_decimal(worst_cap_e6):,.2f}) en semana(s) {breached_weeks}; riesgo de liquidez."
            ),
            detail=f"Brecha semanal en semana(s) {breached_weeks}; {dpo_txt}",
        )

    return LawVerdict(
        law_id=law_id,
        status="PASSED",
        evidence_chip=MEDIDO,
        metric_value=e6_to_decimal(worst_projected_e6),
        limit_value=e6_to_decimal(worst_cap_e6),
        detail=(
            f"Caja semanal dentro de tope (${e6_to_decimal(worst_projected_e6):,.2f} <= "
            f"${e6_to_decimal(worst_cap_e6):,.2f})."
        ),
    )


class L6CajaSemanalGate:
    """L6: verifica desembolsos semanales `outflow(w) + nuevo(w) <= cash_cap(w)` en `*_e6` exactos."""

    law_id: LawId = "L6_CAJA_SEMANAL"

    def evaluate(
        self,
        state: CanonicalWorldState,
        intent: PerturbationIntent,
        *,
        context: dict[str, object] | None = None,
    ) -> LawVerdict:
        ctx = decimal_ctx()
        skus = _target_skus(state, intent)
        missing: list[str] = []
        valid_weeks = _l6_validate_weeks(state, missing)

        cut_pct = _delta_decimal(
            intent.proposed_delta, ("cash_cap_cut_pct", "budget_cut_pct"), default=Decimal("0")
        ) or Decimal("0")
        dpo_delta = _delta_int(intent.proposed_delta, ("dpo_delta_days",), default=0) or 0
        discount_pct = _delta_decimal(
            intent.proposed_delta, ("unit_price_discount_pct", "discount_pct"), default=Decimal("0")
        ) or Decimal("0")
        splits = _delivery_splits(intent)
        split_interval_weeks = _delta_int(
            intent.proposed_delta, ("split_interval_weeks",), default=2
        ) or 2

        acc = _L6Accum(
            missing=missing,
            sku_spends_e6={},
            week_added_e6={w: 0 for w in state.cash.week_indices},
            plan_lines=[],
            inventory_items=[],
            total_annual_cogs_e6=0,
            total_annual_rev_e6=0,
        )
        for sku in skus:
            _l6_eval_sku(
                ctx, state, intent, sku, acc, dpo_delta, discount_pct, splits, split_interval_weeks
            )
        comex_meta = _l6_evaluate_comex_cash(state, intent, acc)
        return _l6_finalize(self.law_id, ctx, state, valid_weeks, acc, cut_pct, context, comex_meta)


# ── L7: Incentivos, Sombreros y Autoridad (T15-T19 / TIER_IRREVERSIBLE) ──────


@dataclass
class _L7HardGates:
    is_irreversible: bool
    hmac_ok: bool
    hmac_msg: str
    authority_violation: bool
    antitrust_flag: bool
    auction_vetoes: list[str]
    hard_violations: int


def _l7_collect_auction_vetoes(
    state: CanonicalWorldState,
    intent: PerturbationIntent,
    skus: tuple[str, ...],
) -> list[str]:
    vetoes: list[str] = []
    if str(intent.proposed_delta.get("negotiation_mode", "")).strip().lower() != "reverse_auction":
        return vetoes
    if not skus:
        vetoes.append("PORTFOLIO:VETO_AUCTION_ON_SPECIFIC_ASSETS(sin SKUs)")
    for sku in skus:
        sup_idx = state.suppliers.primary_index_for_sku(sku)
        if sup_idx is None:
            vetoes.append(f"{sku}:VETO_AUCTION_ON_SPECIFIC_ASSETS(sin_proveedor)")
            continue
        quad = (
            state.suppliers.kraljic_quadrant[sup_idx]
            if bool(state.suppliers.has_kraljic[sup_idx])
            else None
        )
        alts = _read_int(
            state.suppliers.qualified_alternates,
            state.suppliers.has_qualified_alternates,
            sup_idx,
        )
        switch_e6 = _read_int(
            state.suppliers.switching_cost_e6,
            state.suppliers.has_switching_cost,
            sup_idx,
        )
        if (
            quad is None
            or quad in SPECIFIC_ASSET_QUADRANTS
            or quad not in AUCTION_ALLOWED_QUADRANTS
            or alts is None
            or alts < 2
            or switch_e6 is None
        ):
            vetoes.append(f"{sku}:VETO_AUCTION_ON_SPECIFIC_ASSETS")
    return vetoes


def _l7_evaluate_hard_gates(
    state: CanonicalWorldState,
    intent: PerturbationIntent,
    skus: tuple[str, ...],
    now: float | None,
) -> _L7HardGates:
    gov = state.governance
    is_irreversible = _is_irreversible_intent(intent)
    attempts_commit = _attempts_irreversible_commit(intent)
    hmac_ok, hmac_msg = (
        _verify_hmac_approval(state, intent, now=now)
        if is_irreversible
        else (True, "no irreversible")
    )
    authority_violation = attempts_commit and not hmac_ok
    antitrust_flag = bool(gov.participants_include_horizontal_competitors) or _delta_flag(
        intent.proposed_delta, ("participants_include_horizontal_competitors", "horizontal_competitors")
    )
    auction_vetoes = _l7_collect_auction_vetoes(state, intent, skus)
    hard_violations = (
        len(auction_vetoes)
        + (1 if antitrust_flag else 0)
        + (1 if authority_violation else 0)
    )
    return _L7HardGates(
        is_irreversible=is_irreversible,
        hmac_ok=hmac_ok,
        hmac_msg=hmac_msg,
        authority_violation=authority_violation,
        antitrust_flag=antitrust_flag,
        auction_vetoes=auction_vetoes,
        hard_violations=hard_violations,
    )


def _l7_missing_governance_verdict(
    law_id: LawId,
    missing: list[str],
    hard: _L7HardGates,
    context: dict[str, object] | None,
) -> LawVerdict:
    # Si hay violación dura (antitrust / veto Kraljic / autoridad HMAC), SIEMPRE emitir VIOLATIONS.
    if hard.hard_violations > 0:
        reasons: list[str] = []
        if hard.auction_vetoes:
            reasons.append(", ".join(hard.auction_vetoes))
        if hard.antitrust_flag:
            reasons.append("ANTITRUST_HORIZONTAL_GATE requiere escalamiento LEGAL")
        if hard.authority_violation:
            reasons.append(f"TIER_IRREVERSIBLE/T15-T19 bloqueado: {hard.hmac_msg}")
        reasons.append(f"insumos gobernanza faltantes: {', '.join(missing)}")
        if context is not None:
            context[law_id] = {
                "l7_unevaluable": False,
                "is_irreversible": hard.is_irreversible,
                "irreversible_authorized": hard.hmac_ok,
                "hmac_reason": hard.hmac_msg,
                "antitrust_escalation": hard.antitrust_flag,
                "auction_vetoes": tuple(hard.auction_vetoes),
                "hat_objections": (),
                "missing_governance_columns": tuple(missing),
            }
        return LawVerdict(
            law_id=law_id,
            status="VIOLATIONS",
            evidence_chip=DECLARADO,
            metric_value=Decimal(hard.hard_violations),
            limit_value=Decimal("0"),
            risk_if_skipped="Compromiso irreversible sin firma HMAC, veto Kraljic o exposición antitrust.",
            detail="; ".join(reasons),
        )

    if context is not None:
        context[law_id] = {
            "l7_unevaluable": True,
            "is_irreversible": hard.is_irreversible,
            "irreversible_authorized": hard.hmac_ok,
            "hmac_reason": hard.hmac_msg,
            "antitrust_escalation": hard.antitrust_flag,
            "auction_vetoes": tuple(hard.auction_vetoes),
            "hat_objections": (),
        }
    return LawVerdict(
        law_id=law_id,
        status="NOT_EVALUABLE",
        evidence_chip=NO_MEDIDO,
        metric_value=None,
        limit_value=None,
        missing_columns=tuple(missing),
        risk_if_skipped="Sabotaje racional en turno (Holmström-Milgrom), split-PO o Moral Crumple Zone.",
        detail="Faltan umbrales de objeción declarados o esquema de incentivos en el perfil de gobernanza.",
    )


def _l7_build_hat_inputs_for_sku(
    state: CanonicalWorldState,
    sku: str,
    hat_cfg: HatConfig,
    hat_missing_inputs: list[str],
) -> HatInputs | None:
    if sku not in state.skus.sku_ids:
        hat_missing_inputs.append(f"sku:{sku}")
        return None
    idx = state.skus.index_of(sku)
    dd = _read_float_dec(state.skus.daily_demand, state.skus.has_daily_demand, idx)
    std_daily = _read_float_dec(
        state.skus.demand_std_daily, state.skus.has_demand_std_daily, idx
    )
    cost_e6 = _read_int(state.skus.unit_cost_e6, state.skus.has_unit_cost, idx)
    sup_idx = state.suppliers.primary_index_for_sku(sku)
    lt_m = (
        _read_float_dec(
            state.suppliers.lead_time_measured_mean,
            state.suppliers.has_lead_time_measured,
            sup_idx,
        )
        if sup_idx is not None
        else None
    )

    # Jamás fabricar LT=14d ni std=20% de la media cuando faltan insumos reales.
    sku_missing: list[str] = []
    if dd is None or dd <= Decimal("0"):
        sku_missing.append("daily_demand")
    if std_daily is None:
        sku_missing.append("demand_std_daily")
    if cost_e6 is None or cost_e6 <= 0:
        sku_missing.append("unit_cost_e6")
    if lt_m is None or lt_m <= Decimal("0"):
        sku_missing.append("lead_time_measured")
    if sku_missing:
        hat_missing_inputs.extend(sku_missing)
        for hkey in HAT_KEYS:
            _ = unmeasurable_objection(hkey, f"{sku}: faltan {', '.join(sku_missing)}")
        return None

    assert dd is not None and std_daily is not None and cost_e6 is not None and lt_m is not None
    moq_f = 0.0
    mult_f = 0.0
    if sup_idx is not None:
        moq_d = _read_float_dec(state.suppliers.moq, state.suppliers.has_moq, sup_idx)
        if moq_d is not None:
            moq_f = float(moq_d)
        mult_d = _read_float_dec(
            state.suppliers.order_multiple, state.suppliers.has_order_multiple, sup_idx
        )
        if mult_d is not None:
            mult_f = float(mult_d)

    sl_days = _read_float_dec(state.skus.shelf_life_days, state.skus.has_shelf_life, idx)
    perish_profile = (
        PerishableProfile(
            shelf_life_days=float(sl_days),
            channel_gating_pct=float(state.skus.channel_gating_pct[idx]),
        )
        if sl_days is not None and sl_days > Decimal("0")
        else None
    )
    freight_profile = _l7_build_freight_profile(state, sku)
    return build_inputs(
        sku=sku,
        annual_demand=float(dd * Decimal("365")),
        mean_weekly=float(dd * Decimal("7")),
        std_weekly=float(std_daily) * math.sqrt(7.0),
        lead_time_weeks=max(1.0 / 7.0, float(lt_m) / 7.0),
        unit_cost=float(e6_to_decimal(cost_e6)),
        config=hat_cfg,
        freight=freight_profile,
        minimum_order_quantity=moq_f,
        order_multiple=mult_f,
        perishable=perish_profile,
    )


def _l7_build_freight_profile(state: CanonicalWorldState, sku: str) -> FreightProfile | None:
    t_idx = state.transport.index_of(sku)
    if t_idx is None:
        return None
    w_gross = _read_float_dec(
        state.transport.unit_gross_weight_kg, state.transport.has_unit_gross_weight, t_idx
    )
    dist = _read_float_dec(state.transport.lane_distance_km, state.transport.has_lane_distance, t_idx)
    if w_gross is None or dist is None or w_gross <= Decimal("0") or dist <= Decimal("0"):
        return None
    eq = state.transport.equipment_for_sku(sku)
    pkg = (
        state.transport.packaging_specs[t_idx]
        if bool(state.transport.has_packaging[t_idx])
        else state.space.sku_packaging(sku)
    )
    trip_e6 = _read_int(
        state.transport.equipment_trip_cost_e6, state.transport.has_equipment_trip_cost, t_idx
    )
    return FreightProfile(
        weight_kg_per_unit=float(w_gross),
        distance_km=float(dist),
        equipment=eq,
        packaging=pkg,
        equipment_trip_cost_usd=float(e6_to_decimal(trip_e6)) if trip_e6 is not None else None,
        road_jurisdiction=state.transport.road_jurisdiction,
    )


def _l7_eval_sku_hats(
    state: CanonicalWorldState,
    intent: PerturbationIntent,
    sku: str,
    hat_cfg: HatConfig,
    hat_thresholds: Mapping[str, float | None],
    hat_missing_inputs: list[str],
    hat_objections: list[str],
) -> int:
    h_inputs = _l7_build_hat_inputs_for_sku(state, sku, hat_cfg, hat_missing_inputs)
    if h_inputs is None:
        return 0
    current = baseline_plan(h_inputs)
    q_prop = _proposed_total_qty_for_sku(state, intent, sku)
    q_wave = _peak_wave_qty(q_prop, _delivery_splits(intent))
    proposed_q = float(q_wave) if q_wave > Decimal("0") else current.order_quantity
    sl_prop = float(
        _delta_decimal(
            intent.proposed_delta, ("proposed_service_level",), default=to_decimal(current.service_level)
        )
        or to_decimal(current.service_level)
    )
    sl_prop = min(0.999, max(0.50, sl_prop))
    proposed = Candidate(order_quantity=proposed_q, service_level=sl_prop)
    ci = measure_cross_impact(h_inputs, current, proposed, proposed_by="comprador")
    row_by_hat = {r.hat_key: r for r in ci.rows}

    evaluated = 0
    for hkey in HAT_KEYS:
        if hkey in ci.excluded_hats or hkey not in row_by_hat:
            _ = unmeasurable_objection(hkey, f"{sku}: perfil {hkey} no disponible")
            continue
        row = row_by_hat[hkey]
        threshold = hat_thresholds.get(hkey)
        verdict = judge_objection(
            hkey,
            row.value_current,
            row.value_proposed,
            threshold,
            breaches_sl_target=(sl_prop < hat_cfg.sl_target),
        )
        if verdict.status != OBJ_NO_EVALUABLE:
            evaluated += 1
        if verdict.status == OBJETA:
            hat_objections.append(f"{sku}:{hkey}")
    return evaluated


def _l7_upstream_physical_breach(context: dict[str, object] | None) -> bool:
    if context is None:
        return False
    l3_info = context.get("L3_ESPACIO_M3")
    if isinstance(l3_info, dict) and l3_info.get("overflow_m3", Decimal("0")) > Decimal("0"):
        return True
    l4_info = context.get("L4_ABSORCION_ENTROPIA")
    if isinstance(l4_info, dict) and (l4_info.get("spoilage_violations") or l4_info.get("eo_blocked_skus")):
        return True
    l6_info = context.get("L6_CAJA_SEMANAL")
    if isinstance(l6_info, dict) and (l6_info.get("breached_weeks") or l6_info.get("budget_infeasible")):
        return True
    return False


def _l7_finalize_verdict(
    law_id: LawId,
    hard: _L7HardGates,
    hat_objections: list[str],
    ppv_silo_conflict: bool,
    severe_friction: Sequence[object],
    evaluated_hats: int,
    hat_missing_inputs: list[str],
) -> LawVerdict:
    total_violations = (
        len(hat_objections)
        + len(severe_friction)
        + hard.hard_violations
        + (1 if ppv_silo_conflict else 0)
    )
    if total_violations > 0:
        reasons = []
        if hat_objections:
            reasons.append(f"sombreros objetan: {', '.join(hat_objections)}")
        if ppv_silo_conflict:
            reasons.append("incentivo ppv_only colisiona con restricciones físicas L3/L4/L6 (Holmström-Milgrom)")
        if hard.auction_vetoes:
            reasons.append(", ".join(hard.auction_vetoes))
        if hard.antitrust_flag:
            reasons.append("ANTITRUST_HORIZONTAL_GATE requiere escalamiento LEGAL")
        if hard.authority_violation:
            reasons.append(f"TIER_IRREVERSIBLE/T15-T19 bloqueado: {hard.hmac_msg}")
        if severe_friction:
            reasons.append(f"{len(severe_friction)} hallazgo(s) severo(s) de fricción organizacional")
        return LawVerdict(
            law_id=law_id,
            status="VIOLATIONS",
            evidence_chip=DECLARADO,
            metric_value=Decimal(total_violations),
            limit_value=Decimal("0"),
            risk_if_skipped="Sabotaje racional en turno, compromiso irreversible sin firma HMAC o exposición legal.",
            detail="; ".join(reasons),
        )

    if evaluated_hats == 0:
        cols = tuple(dict.fromkeys(hat_missing_inputs or ["hat_thresholds"]))
        return LawVerdict(
            law_id=law_id,
            status="NOT_EVALUABLE",
            evidence_chip=NO_MEDIDO,
            metric_value=None,
            limit_value=None,
            missing_columns=cols,
            risk_if_skipped="Sin insumos medidos o umbrales de objeción para evaluar choque de sombreros.",
            detail="No fue posible puntuar ningún sombrero sin fabricar parámetros por omisión.",
        )

    return LawVerdict(
        law_id=law_id,
        status="PASSED",
        evidence_chip=MEDIDO,
        metric_value=Decimal("0"),
        limit_value=Decimal("0"),
        detail="Sombreros alineados, incentivos sin choque físico y frontera de autoridad T15-T19 respetada.",
    )


class L7IncentivosAutoridadGate:
    """L7: evalúa choque de los 6 sombreros, fricción organizacional, veto Kraljic y autoridad HMAC."""

    law_id: LawId = "L7_INCENTIVOS_AUTORIDAD"

    def evaluate(
        self,
        state: CanonicalWorldState,
        intent: PerturbationIntent,
        *,
        context: dict[str, object] | None = None,
        now: float | None = None,
    ) -> LawVerdict:
        gov = state.governance
        skus = _target_skus(state, intent)

        # 1. Compuertas duras de autoridad, antitrust y Kraljic: SIEMPRE fallan cerrado (jamás ocultas tras NOT_EVALUABLE).
        hard = _l7_evaluate_hard_gates(state, intent, skus, now)

        # 2. Verificar máscaras de gobernanza (umbrales e incentivos).
        missing: list[str] = []
        if not gov.hat_thresholds_present:
            missing.append("hat_thresholds")
        if not gov.incentive_scheme_present:
            missing.append("incentive_scheme")
        if missing:
            return _l7_missing_governance_verdict(self.law_id, missing, hard, context)

        assert gov.hat_thresholds is not None
        hat_cfg = gov.hat_config or HatConfig()
        hat_objections: list[str] = []
        hat_missing_inputs: list[str] = []
        evaluated_hats = sum(
            _l7_eval_sku_hats(
                state, intent, sku, hat_cfg, gov.hat_thresholds, hat_missing_inputs, hat_objections
            )
            for sku in skus
        )

        friction_findings = (
            detect_org_friction(list(gov.control_points)) if gov.control_points else ()
        )
        severe_friction = [f for f in friction_findings if f.severity in ("high", "critical")]
        ppv_silo_conflict = gov.incentive_scheme == "ppv_only" and _l7_upstream_physical_breach(context)

        if context is not None:
            context[self.law_id] = {
                "l7_unevaluable": False,
                "is_irreversible": hard.is_irreversible,
                "irreversible_authorized": hard.hmac_ok,
                "hmac_reason": hard.hmac_msg,
                "antitrust_escalation": hard.antitrust_flag,
                "auction_vetoes": tuple(hard.auction_vetoes),
                "hat_objections": tuple(hat_objections),
                "ppv_silo_conflict": ppv_silo_conflict,
                "friction_findings": len(friction_findings),
            }

        return _l7_finalize_verdict(
            self.law_id,
            hard,
            hat_objections,
            ppv_silo_conflict,
            severe_friction,
            evaluated_hats,
            hat_missing_inputs,
        )


def build_default_law_gates() -> dict[LawId, object]:
    """Construye el registro determinista completo de las 7 Leyes de Conservación."""
    gates: list[object] = [
        L1MasaFisicaGate(),
        L2TiempoCoberturaGate(),
        L3EspacioM3Gate(),
        L4AbsorcionEntropiaGate(),
        L5ColasBypassGate(),
        L6CajaSemanalGate(),
        L7IncentivosAutoridadGate(),
    ]
    return {g.law_id: g for g in gates}
