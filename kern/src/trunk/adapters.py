"""Adaptadores acoplados de Fase 2 (Nivel 1 Safe-Staging) hacia el Tronco Operativo Canónico.

Enrutan las cuatro familias de decisión existentes en Kern a través de
``OperationalConstraintDAG -> CoupledDecisionDossier`` antes de emitir cualquier
``HandoffPacket`` o ``Changeset(TIER_IRREVERSIBLE)``:

  1. ``evaluate_sop_integrated_plan`` — adapta ``src.sop_engine.engine.IntegratedPlanReport``
     (purchase_plan, cash_schedule, deferrals, coherence checks).
  2. ``evaluate_hat_decision`` — adapta ``src.hat_council.TensionMap`` o
     ``src.cross_impact.CrossImpact``.
  3. ``evaluate_compra_paths_coupled`` — acopla ``src.decision_paths.compra_paths`` (PR-1)
     con el DAG de las 7 Leyes de Conservación.
  4. ``evaluate_negotiation_coupled`` — fachada unificada sobre
     ``src.negotiation.mesa.prepare_negotiation_table`` que garantiza un
     ``CoupledDecisionDossier`` no nulo y verificado en las 7 leyes (incluso bajo
     escalamiento temprano ``ANTITRUST_HORIZONTAL_GATE``).

Puro, determinista, 0 LLM, 0 I/O, sin mutar entradas ni fabricar datos ausentes.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from decimal import Decimal

from nosilo_core.writeback import TIER_IRREVERSIBLE
from src.cross_impact import CrossImpact
from src.decision_paths import compra_paths
from src.hat_council import TensionMap
from src.negotiation.contracts import (
    NegotiationContext,
    PrivateReservationVault,
    TcoBid,
    assert_no_vault_leak,
)
from src.negotiation.mesa import NegotiationTableOutcome, prepare_negotiation_table
from src.sop_engine.engine import IntegratedPlanReport
from src.trunk.dag import OperationalConstraintDAG
from src.trunk.types import (
    ALL_LAWS,
    VALID_INTENT_KINDS,
    CoupledDecisionDossier,
    IntentKind,
    PerturbationIntent,
    decimal_ctx,
    decimal_to_e6,
    e6_to_decimal,
    to_decimal,
)
from src.trunk.world_state import CanonicalWorldState, _read_int

_ZERO = Decimal("0")
_ONE = Decimal("1")
_HUNDRED = Decimal("100")


def _require_world_state(state: object) -> CanonicalWorldState:
    if not isinstance(state, CanonicalWorldState):
        raise TypeError(
            f"state debe ser CanonicalWorldState, recibido {type(state).__name__}"
        )
    return state


def _attach_adapter_context(
    dossier: CoupledDecisionDossier,
    key: str,
    payload: dict[str, object],
) -> CoupledDecisionDossier:
    """Adjunta procedencia del adaptador en una copia nueva de ``law_context``
    sin alterar veredictos, métricas, ``conservation_delta_e6`` ni ``sha256_inputs``."""
    enriched = dict(dossier.law_context)
    enriched[key] = payload
    return replace(dossier, law_context=enriched)


def evaluate_sop_integrated_plan(
    state: CanonicalWorldState,
    integrated_report: IntegratedPlanReport,
    *,
    intent_kind: IntentKind = "replenishment",
    now: float | None = None,
) -> CoupledDecisionDossier:
    """Adapta ``src.sop_engine.engine.IntegratedPlanReport`` al DAG de las 7 Leyes.

    Traduce ``purchase_plan``, ``demand_plan``, ``cash_schedule``, ``deferrals`` y
    ``checks`` en un ``PerturbationIntent`` sin fabricar insumos ausentes en ``state``,
    ejecuta ``OperationalConstraintDAG().evaluate_intent`` y conserva la procedencia
    S&OP en ``law_context["adapter_sop_engine"]``.
    """
    _require_world_state(state)
    if not isinstance(integrated_report, IntegratedPlanReport):
        raise TypeError(
            f"integrated_report debe ser IntegratedPlanReport, recibido {type(integrated_report).__name__}"
        )
    if intent_kind not in VALID_INTENT_KINDS:
        raise ValueError(
            f"intent_kind inválido: {intent_kind!r} (esperado uno de {VALID_INTENT_KINDS})"
        )

    ctx = decimal_ctx()
    seen_skus: list[str] = []
    for line in integrated_report.purchase_plan:
        if line.product_id not in seen_skus:
            seen_skus.append(line.product_id)
    for dline in integrated_report.demand_plan:
        if dline.product_id not in seen_skus:
            seen_skus.append(dline.product_id)
    sku_ids = tuple(seen_skus) if seen_skus else state.skus.sku_ids

    proposed_delta: dict[str, Decimal | int | str] = {}
    for line in integrated_report.purchase_plan:
        qty = max(_ZERO, to_decimal(line.recommended_order))
        proposed_delta[f"order_qty:{line.product_id}"] = qty

    max_shift_pct = _ZERO
    for dline in integrated_report.demand_plan:
        shift = to_decimal(dline.demand_shift_pct)
        if shift > max_shift_pct:
            max_shift_pct = shift
    if max_shift_pct > _ZERO:
        proposed_delta["demand_lift_pct"] = ctx.divide(max_shift_pct, _HUNDRED)

    if (
        intent_kind == "cash_cut"
        and integrated_report.budget is not None
        and integrated_report.allocation is not None
        and integrated_report.allocation.requested_investment > 0.0
    ):
        req_dec = to_decimal(integrated_report.allocation.requested_investment)
        bud_dec = max(_ZERO, to_decimal(integrated_report.budget))
        if bud_dec < req_dec:
            cut_ratio = min(_ONE, max(_ZERO, ctx.subtract(_ONE, ctx.divide(bud_dec, req_dec))))
            proposed_delta["budget_cut_pct"] = cut_ratio

    proposed_delta["sop_n_checks_failed"] = int(integrated_report.n_checks_failed)
    proposed_delta["sop_n_deferrals"] = len(integrated_report.deferrals)
    proposed_delta["sop_weeks_over_cap"] = int(integrated_report.cash_schedule.n_weeks_over_cap)

    intent = PerturbationIntent(
        kind=intent_kind,
        sku_ids=sku_ids,
        proposed_delta=proposed_delta,
        operator_proposal_id=f"sop_engine:{intent_kind}:{len(sku_ids)}skus",
    )
    dossier = OperationalConstraintDAG().evaluate_intent(state, intent, now=now)

    failed_checks = tuple(
        (c.check, c.product_id, c.message)
        for c in integrated_report.checks
        if not c.passed
    )
    deferral_rows = tuple(
        (
            d.product_id,
            to_decimal(d.units_at_risk),
            decimal_to_e6(d.cost_at_risk),
        )
        for d in integrated_report.deferrals
    )
    adapter_meta: dict[str, object] = {
        "source": "src.sop_engine.engine.IntegratedPlanReport",
        "n_skus": integrated_report.n_skus,
        "n_checks": integrated_report.n_checks,
        "n_checks_passed": integrated_report.n_checks_passed,
        "n_checks_failed": integrated_report.n_checks_failed,
        "failed_checks": failed_checks,
        "budget_e6": (
            decimal_to_e6(integrated_report.budget)
            if integrated_report.budget is not None
            else None
        ),
        "cash_schedule_total_committed_e6": decimal_to_e6(
            integrated_report.cash_schedule.total_committed
        ),
        "cash_schedule_n_weeks_over_cap": integrated_report.cash_schedule.n_weeks_over_cap,
        "cash_schedule_first_week_over_cap": integrated_report.cash_schedule.first_week_over_cap,
        "cash_schedule_terms_assumed_for": integrated_report.cash_schedule.terms_assumed_for,
        "deferrals": deferral_rows,
        "total_cost_at_risk_e6": sum(row[2] for row in deferral_rows),
        "summary": integrated_report.summary,
    }
    return _attach_adapter_context(dossier, "adapter_sop_engine", adapter_meta)


def evaluate_hat_decision(
    state: CanonicalWorldState,
    tension_or_impact: TensionMap | CrossImpact,
    *,
    proposed_order_qty: Decimal | float | int | None = None,
    sku: str | None = None,
    now: float | None = None,
) -> CoupledDecisionDossier:
    """Adapta ``src.hat_council.TensionMap`` o ``src.cross_impact.CrossImpact`` al DAG de 7 Leyes."""
    _require_world_state(state)
    if not isinstance(tension_or_impact, (TensionMap, CrossImpact)):
        raise TypeError(
            "tension_or_impact debe ser TensionMap o CrossImpact, "
            f"recibido {type(tension_or_impact).__name__}"
        )

    explicit_qty: Decimal | None = None
    if proposed_order_qty is not None:
        explicit_qty = to_decimal(proposed_order_qty)
        if explicit_qty < _ZERO:
            raise ValueError(f"proposed_order_qty debe ser >= 0, recibido {proposed_order_qty!r}")

    resolved_sku = (sku if sku is not None else tension_or_impact.sku).strip()
    if not resolved_sku:
        raise ValueError("sku no puede estar vacío en evaluate_hat_decision")

    proposed_delta: dict[str, Decimal | int | str] = {}
    adapter_meta: dict[str, object]

    if isinstance(tension_or_impact, CrossImpact):
        resolved_qty = (
            explicit_qty
            if explicit_qty is not None
            else max(_ZERO, to_decimal(tension_or_impact.proposed.order_quantity))
        )
        proposed_sl = to_decimal(tension_or_impact.proposed.service_level)
        proposed_delta[f"order_qty:{resolved_sku}"] = resolved_qty
        proposed_delta["order_qty"] = resolved_qty
        proposed_delta["proposed_service_level"] = proposed_sl
        proposed_delta["proposed_by"] = tension_or_impact.proposed_by
        proposal_id = f"cross_impact:{tension_or_impact.proposed_by}:{resolved_sku}"
        adapter_meta = {
            "source": "src.cross_impact.CrossImpact",
            "sku": resolved_sku,
            "proposed_by": tension_or_impact.proposed_by,
            "current_order_qty": to_decimal(tension_or_impact.current.order_quantity),
            "proposed_order_qty": resolved_qty,
            "proposed_service_level": proposed_sl,
            "judge_cost_current_e6": decimal_to_e6(tension_or_impact.judge_cost_current),
            "judge_cost_proposed_e6": decimal_to_e6(tension_or_impact.judge_cost_proposed),
            "excluded_hats": tuple(tension_or_impact.excluded_hats),
            "impact_rows": tuple(
                (r.hat_key, r.kpi_name, to_decimal(r.delta)) for r in tension_or_impact.rows
            ),
        }
    else:
        # TensionMap: extrae ideal de referencia determinista si el llamador no fijó proposed_order_qty.
        ref_hat: str | None = None
        ref_sl: Decimal | None = None
        if tension_or_impact.ideals:
            ref_hat = (
                "comprador"
                if "comprador" in tension_or_impact.ideals
                else sorted(tension_or_impact.ideals)[0]
            )
            ref_cand = tension_or_impact.ideals[ref_hat].candidate
            ref_qty = max(_ZERO, to_decimal(ref_cand.order_quantity))
            ref_sl = to_decimal(ref_cand.service_level)
        else:
            ref_qty = _ZERO

        resolved_qty = explicit_qty if explicit_qty is not None else ref_qty
        proposed_delta[f"order_qty:{resolved_sku}"] = resolved_qty
        proposed_delta["order_qty"] = resolved_qty
        if ref_sl is not None:
            proposed_delta["proposed_service_level"] = ref_sl
        proposed_delta["n_hat_clashes"] = len(tension_or_impact.clashes)
        proposal_id = f"tension_map:{resolved_sku}"
        adapter_meta = {
            "source": "src.hat_council.TensionMap",
            "sku": resolved_sku,
            "reference_hat": ref_hat,
            "proposed_order_qty": resolved_qty,
            "proposed_service_level": ref_sl,
            "n_clashes": len(tension_or_impact.clashes),
            "max_clash_capital_usd_e6": (
                decimal_to_e6(abs(tension_or_impact.clashes[0].delta_capital_usd))
                if tension_or_impact.clashes
                else 0
            ),
            "excluded_hats": tuple(tension_or_impact.excluded_hats),
            "ideals_qty": {
                k: to_decimal(v.candidate.order_quantity)
                for k, v in sorted(tension_or_impact.ideals.items())
            },
        }

    intent = PerturbationIntent(
        kind="replenishment",
        sku_ids=(resolved_sku,),
        proposed_delta=proposed_delta,
        operator_proposal_id=proposal_id,
    )
    dossier = OperationalConstraintDAG().evaluate_intent(state, intent, now=now)
    return _attach_adapter_context(dossier, "adapter_hat_decision", adapter_meta)


def evaluate_compra_paths_coupled(
    state: CanonicalWorldState,
    *,
    sku: str,
    monto_compra: float | Decimal,
    inventario_actual_valor: float | Decimal,
    cogs_anual: float | Decimal,
    ventas_anual: float | Decimal,
    dio_objetivo_max: float | Decimal,
    lead_time_dias: float | Decimal | None = None,
    now: float | None = None,
) -> CoupledDecisionDossier:
    """Acopla ``src.decision_paths.compra_paths`` (PR-1) con ``OperationalConstraintDAG``.

    Calcula los caminos PR-1 exactos mediante ``compra_paths(...)``, deriva la cantidad
    física únicamente si ``unit_cost_e6`` o ``agreed_price_e6`` está medido en ``state``
    (jamás inventa un costo unitario), y evalúa las 7 Leyes de Conservación.
    """
    _require_world_state(state)
    if not isinstance(sku, str) or not sku.strip():
        raise ValueError(f"sku debe ser un string no vacío, recibido {sku!r}")
    sku_clean = sku.strip()

    monto_dec = to_decimal(monto_compra)
    inv_dec = to_decimal(inventario_actual_valor)
    cogs_dec = to_decimal(cogs_anual)
    ventas_dec = to_decimal(ventas_anual)
    dio_dec = to_decimal(dio_objetivo_max)
    lt_dec = None if lead_time_dias is None else to_decimal(lead_time_dias)

    if monto_dec < _ZERO or inv_dec < _ZERO:
        raise ValueError("monto_compra e inventario_actual_valor deben ser >= 0")
    if cogs_dec <= _ZERO or ventas_dec <= _ZERO or dio_dec <= _ZERO:
        raise ValueError("cogs_anual, ventas_anual y dio_objetivo_max deben ser > 0")
    if lt_dec is not None and lt_dec < _ZERO:
        raise ValueError("lead_time_dias debe ser >= 0 o None")

    compra_options = tuple(
        compra_paths(
            monto_compra=float(monto_dec),
            inventario_actual_valor=float(inv_dec),
            cogs_anual=float(cogs_dec),
            ventas_anual=float(ventas_dec),
            dio_objetivo_max=float(dio_dec),
            lead_time_dias=None if lt_dec is None else float(lt_dec),
        )
    )

    # Derivar cantidad física solo si existe costo unitario medido en state (0 fabricación).
    ctx = decimal_ctx()
    unit_cost_e6: int | None = None
    if sku_clean in state.skus.sku_ids:
        idx = state.skus.index_of(sku_clean)
        unit_cost_e6 = _read_int(state.skus.unit_cost_e6, state.skus.has_unit_cost, idx)
    if unit_cost_e6 is None:
        sup_idx = state.suppliers.primary_index_for_sku(sku_clean)
        if sup_idx is not None:
            unit_cost_e6 = _read_int(
                state.suppliers.agreed_price_e6, state.suppliers.has_agreed_price, sup_idx
            )

    implied_qty: Decimal | None = None
    proposed_delta: dict[str, Decimal | int | str] = {
        "monto_compra_e6": decimal_to_e6(monto_dec),
        "dio_objetivo_max": dio_dec,
    }
    if lt_dec is not None:
        proposed_delta["lead_time_dias_input"] = lt_dec
    if unit_cost_e6 is not None and unit_cost_e6 > 0:
        implied_qty = ctx.divide(monto_dec, e6_to_decimal(unit_cost_e6))
        proposed_delta[f"order_qty:{sku_clean}"] = implied_qty
        proposed_delta["order_qty"] = implied_qty

    intent = PerturbationIntent(
        kind="replenishment",
        sku_ids=(sku_clean,),
        proposed_delta=proposed_delta,
        operator_proposal_id=f"compra_paths:{sku_clean}",
    )
    dossier = OperationalConstraintDAG().evaluate_intent(state, intent, now=now)

    recommended = next((o.action for o in compra_options if o.recommended), None)
    adapter_meta: dict[str, object] = {
        "source": "src.decision_paths.compra_paths",
        "sku": sku_clean,
        "monto_compra_e6": decimal_to_e6(monto_dec),
        "inventario_actual_valor_e6": decimal_to_e6(inv_dec),
        "dio_objetivo_max": dio_dec,
        "lead_time_dias": lt_dec,
        "unit_cost_e6_from_state": unit_cost_e6,
        "implied_order_qty": implied_qty,
        "compra_paths": compra_options,
        "recommended_action": recommended,
    }
    return _attach_adapter_context(dossier, "adapter_compra_paths", adapter_meta)


def evaluate_negotiation_coupled(
    state: CanonicalWorldState,
    *,
    context: NegotiationContext,
    vault: PrivateReservationVault,
    bids: Sequence[TcoBid],
    demand_units: int,
    allow_3pl_overflow: bool = False,
    overflow_storage_days: int | None = None,
    now: float | None = None,
) -> tuple[CoupledDecisionDossier, NegotiationTableOutcome]:
    """Fachada unificada sobre ``prepare_negotiation_table`` con dossier 7-ley garantizado.

    Incluso cuando ``ANTITRUST_HORIZONTAL_GATE`` detiene temprano la preparación de mesa,
    emite un ``CoupledDecisionDossier`` no nulo, verificado en las 7 leyes ``ALL_LAWS``,
    con ``conservation_delta_e6 == 0`` y 0 fuga del ``PrivateReservationVault``.
    """
    _require_world_state(state)
    outcome = prepare_negotiation_table(
        context=context,
        vault=vault,
        bids=bids,
        demand_units=demand_units,
        world_state=state,
        allow_3pl_overflow=allow_3pl_overflow,
        overflow_storage_days=overflow_storage_days,
    )

    dossier = outcome.dossier
    if dossier is None:
        antitrust_intent = PerturbationIntent(
            kind="negotiation",
            sku_ids=(context.sku,),
            proposed_delta={
                "order_qty": demand_units,
                "participants_include_horizontal_competitors": "true",
                "risk_tier": TIER_IRREVERSIBLE,
            },
            requires_irreversible_commit=True,
        )
        dossier = OperationalConstraintDAG().evaluate_intent(state, antitrust_intent, now=now)
        outcome = replace(outcome, dossier=dossier)
    elif now is not None:
        # Re-evalua deterministicamente con `now` explícito manteniendo el mismo intent.
        dossier = OperationalConstraintDAG().evaluate_intent(state, dossier.intent, now=now)
        outcome = replace(outcome, dossier=dossier)

    assert isinstance(dossier, CoupledDecisionDossier)
    assert len(dossier.verdicts) == len(ALL_LAWS)
    assert tuple(v.law_id for v in dossier.verdicts) == ALL_LAWS
    assert dossier.conservation_delta_e6 == 0
    public_keys = frozenset(b.supplier_key for b in bids)
    assert_no_vault_leak(dossier, vault, allowed_public_supplier_keys=public_keys)
    return dossier, outcome


__all__ = [
    "evaluate_compra_paths_coupled",
    "evaluate_hat_decision",
    "evaluate_negotiation_coupled",
    "evaluate_sop_integrated_plan",
]
