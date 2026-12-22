"""Pre-table Negotiation Orchestrator (`mesa.py`) coupled to the Canonical Operational Trunk.

Strictly Level 0/1 deterministic preparation (0 LLM):
  1. Enforces ``ANTITRUST_HORIZONTAL_GATE`` FIRST (immediate LEGAL escalation).
  2. Sanitizes untrusted supplier text (indirect prompt-injection quarantine).
  3. Evaluates all 7 Conservation Laws via ``src.trunk.OperationalConstraintDAG``
     -> ``CoupledDecisionDossier`` (honest degradation, L1 S4 runway degradation,
     L2 runway vs. measured lead_time_p90 staggered-delivery activation, L3 m3,
     L4 E&O/perishables, L5 dock B, L6 weekly cash cap, L7 authority).
  4. Enforces ``KraljicHoldUpGate`` (``VETO_AUCTION_ON_SPECIFIC_ASSETS``).
  5. Runs deterministic MILP + optional Cachon (2003) + internal Nash Bargaining
     (strictly isolated behind ``PrivateReservationVault`` Data Fencing).
  6. Runs internal mandate alignment via ``src.hat_council.tension_map`` +
     ``src.objection.judge`` / ``unmeasurable`` across all 6 ``HAT_KEYS``.
  7. Ranks ``operator:`` vs. motor paths vs. ``status_quo:`` via PR-1
     ``src.decision_paths.rank_paths`` (missing switching_cost or lead_time_std
     -> ``score=0.0, recommended=False``).
  8. Emits a data-fenced ``nosilo_core.guided.GuidedOutcome(status=HANDOFF)`` with
     ``HandoffPacket`` and explicit ``Residual`` for human task ``T15`` — NEVER
     emitting ``status="executed"`` without a valid HMAC ``Approval`` (TTL <= 120s)
     through ``nosilo_core.writeback`` (``TIER_IRREVERSIBLE``).
"""

from __future__ import annotations

import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal

from nosilo_core.guided import (
    CONFIDENCE_FLOOR,
    ESCALATED,
    EXECUTED,
    HANDOFF,
    OWNER_HUMAN,
    ExecutionOption,
    GuidedOutcome,
    HandoffPacket,
    Residual,
    as_executed,
    as_handoff,
    verify_guided,
)
from nosilo_core.writeback import (
    MAX_IRREVERSIBLE_TTL_SECONDS,
    RISK_TIER_TTL_POLICY,
    TIER_IRREVERSIBLE,
    ApplyResult,
    Approval,
    Changeset,
    InMemoryStore,
    WritebackRefused,
    apply,
    derive_idempotency_key,
    stage,
)
from src.decision_options import Objective, Scenario
from src.decision_paths import OPERATOR_PREFIX, STATUS_QUO_PREFIX, rank_paths
from src.discrete_demand import DiscretePMF
from src.hat_council import TensionMap, tension_map
from src.hats import (
    HAT_KEYS,
    HAT_PLANNER,
    Candidate,
    HatInputs,
    baseline_plan,
    evaluable_hats,
    hat_kpis,
    headline_kpi,
)
from src.objection import (
    NO_EVALUABLE as OBJECTION_NO_EVALUABLE,
)
from src.objection import (
    OBJETA,
)
from src.objection import (
    Verdict as ObjectionVerdict,
)
from src.objection import (
    judge as judge_objection,
)
from src.objection import (
    unmeasurable as unmeasurable_objection,
)
from src.trunk import (
    ALL_LAWS,
    CanonicalWorldState,
    CashWeekRecord,
    CoupledDecisionDossier,
    DockFlowRecord,
    GovernanceRecord,
    OperationalConstraintDAG,
    PerturbationIntent,
    SkuRecord,
    SupplierContractRecord,
    WarehouseSpaceRecord,
)

from .contracts import (
    EXACT_CTX,
    VETO_AUCTION_ON_SPECIFIC_ASSETS,
    AwardPlan,
    EvidenceChip,
    HoldUpGateResult,
    KraljicHoldUpGate,
    NegotiationContext,
    NegotiationPathCard,
    PrivateReservationVault,
    TableParameterSheet,
    TcoBid,
    assert_no_vault_leak,
    check_antitrust_horizontal_gate,
    e6_to_decimal,
    sanitize_untrusted_text,
)
from .solvers import (
    CachonCoordinationReport,
    NashBargainingResult,
    coordinate_cachon_contracts,
    dpo_equivalent_usd_per_day_e6,
    solve_nash_bargaining,
    solve_tco_award_milp,
)

MAX_NEGOTIATION_APPROVAL_TTL_SECONDS = MAX_IRREVERSIBLE_TTL_SECONDS
_ZERO = Decimal("0")


@dataclass(frozen=True)
class InternalMandateCheck:
    """Pre-table alignment check across the 6 functional hats (hat_council + objection)."""

    sku: str
    tension_map: TensionMap | None
    verdicts: tuple[ObjectionVerdict, ...]
    objecting_hats: tuple[str, ...]
    unevaluable_hats: tuple[str, ...]
    aligned: bool


@dataclass(frozen=True)
class NegotiationTableOutcome:
    """Complete pre-table negotiation package coupled to the Canonical Operational Trunk."""

    sku: str
    dossier: CoupledDecisionDossier | None
    holdup_gate: HoldUpGateResult | None
    award_plan: AwardPlan | None
    cachon_report: CachonCoordinationReport | None
    internal_nash: NashBargainingResult | None
    internal_mandate: InternalMandateCheck | None
    path_cards: tuple[NegotiationPathCard, ...]
    pr1_options: tuple[ExecutionOption, ...]
    parameter_sheet: TableParameterSheet | None
    guided_outcome: GuidedOutcome
    staggered_delivery_activated: bool = False
    margin_at_risk_e6: int | None = None
    runway_evidence_chip: EvidenceChip = "no_medido"


def run_internal_mandate_check(
    sku: str,
    *,
    hat_inputs: HatInputs | None = None,
    proposed_order_qty: float | None = None,
    proposed_service_level: float | None = None,
    hat_thresholds: Mapping[str, float | None] | None = None,
) -> InternalMandateCheck:
    """Run ``hat_council.tension_map`` + ``objection.judge`` over all 6 ``HAT_KEYS``."""
    if hat_inputs is None:
        verdicts = tuple(
            unmeasurable_objection(h, f"{h}: hat_inputs not supplied for pre-table mandate check")
            for h in HAT_KEYS
        )
        return InternalMandateCheck(
            sku=sku,
            tension_map=None,
            verdicts=verdicts,
            objecting_hats=(),
            unevaluable_hats=HAT_KEYS,
            aligned=False,
        )

    tmap = tension_map(hat_inputs)
    base = baseline_plan(hat_inputs)
    prop_q = float(proposed_order_qty) if proposed_order_qty is not None and proposed_order_qty > 0 else base.order_quantity
    prop_sl = (
        float(proposed_service_level)
        if proposed_service_level is not None and 0.0 < proposed_service_level < 1.0
        else base.service_level
    )
    proposed = Candidate(order_quantity=prop_q, service_level=prop_sl)

    eval_set = set(evaluable_hats(hat_inputs))
    thresholds = dict(hat_thresholds or {})
    verdicts_list: list[ObjectionVerdict] = []

    for h in HAT_KEYS:
        if h not in eval_set:
            verdicts_list.append(
                unmeasurable_objection(
                    h, f"{h}: missing physical profile (freight/perishable) for SKU {sku}"
                )
            )
            continue
        kpi_key = headline_kpi(h)
        k_cur = float(hat_kpis(hat_inputs, h, base)[kpi_key])
        k_prop = float(hat_kpis(hat_inputs, h, proposed)[kpi_key])
        breaches_sl = h == HAT_PLANNER and proposed.service_level < hat_inputs.config.sl_target
        verdicts_list.append(
            judge_objection(
                h,
                k_cur,
                k_prop,
                thresholds.get(h),
                breaches_sl_target=breaches_sl,
            )
        )

    verdicts = tuple(verdicts_list)
    objecting = tuple(v.hat_key for v in verdicts if v.status == OBJETA)
    unevaluable = tuple(v.hat_key for v in verdicts if v.status == OBJECTION_NO_EVALUABLE)
    return InternalMandateCheck(
        sku=sku,
        tension_map=tmap,
        verdicts=verdicts,
        objecting_hats=objecting,
        unevaluable_hats=unevaluable,
        aligned=(len(objecting) == 0 and len(unevaluable) == 0),
    )


def _synthesize_minimal_world_state(
    context: NegotiationContext,
    bids: Sequence[TcoBid],
    *,
    demand_units: int,
    daily_demand: Decimal | None,
    shelf_life_days: Decimal | None,
    available_volume_m3: Decimal | None,
    used_volume_m3: Decimal | None,
    unit_volume_m3: Decimal | None,
    overflow_3pl_cost_m3_e6: int | None,
    has_space: bool | None,
    weekly_cash_cap_e6: Mapping[int, int] | int | None,
    committed_cash_outflow_e6: Mapping[int, int] | None,
    wacc_annual: Decimal,
) -> CanonicalWorldState:
    """Build an honest-degradation ``CanonicalWorldState`` when caller omits one.

    Strictly refuses to fabricate omitted operational inputs: ``on_order``,
    ``agreed_price_e6``, ``payment_terms_source``, ``lead_time_measured_mean``,
    and ``committed_outflow_week_e6`` stay ``None`` unless explicitly provided.
    """
    book_oh: Decimal | None = None
    if context.days_to_stockout is not None and daily_demand is not None and daily_demand > _ZERO:
        book_oh = EXACT_CTX.multiply(context.days_to_stockout, daily_demand)

    unit_cost_e6 = min((b.landed_per_unit_e6 for b in bids), default=None)
    sku_rec = SkuRecord(
        sku_id=context.sku,
        book_on_hand=book_oh,
        on_order=None,
        daily_demand=daily_demand,
        unit_cost_e6=unit_cost_e6,
        shelf_life_days=shelf_life_days,
        is_perishable=True if shelf_life_days is not None else False,
        s4_unresolved_phantom=True if context.has_unresolved_s4_phantom else None,
    )
    sup_recs = [
        SupplierContractRecord(
            sku_id=context.sku,
            supplier_id=b.supplier_key,
            agreed_price_e6=None,
            moq=b.moq_units,
            order_multiple=b.order_multiple,
            dpo_days=b.dpo_days,
            payment_terms_source=None,
            lead_time_measured_mean=None,
            lead_time_std=b.measured_lead_time_std_days,
            lead_time_p90=b.measured_lead_time_p90_days or context.lead_time_p90_days,
            kraljic_quadrant=context.kraljic_quadrant,
            capacity_units=b.capacity_units,
            qualified_alternates=context.qualified_alternates,
            switching_cost_e6=b.switching_cost_e6,
        )
        for b in bids
    ]

    spaces: list[WarehouseSpaceRecord] = []
    sku_vols: dict[str, Decimal | None] = {}
    if has_space is not False and available_volume_m3 is not None:
        spaces.append(
            WarehouseSpaceRecord(
                location_id="WH-1",
                used_volume_m3=used_volume_m3,
                available_volume_m3=available_volume_m3,
                overflow_3pl_cost_m3_day_e6=overflow_3pl_cost_m3_e6,
            )
        )
        first_vol = unit_volume_m3
        if first_vol is None:
            for b in bids:
                if b.unit_volume_m3 is not None:
                    first_vol = b.unit_volume_m3
                    break
        sku_vols[context.sku] = first_vol

    dock_flows: list[DockFlowRecord] = []
    if context.bypass_pressure_b is not None:
        dock_flows.append(
            DockFlowRecord(location_id="WH-1", bypass_pressure_b=context.bypass_pressure_b)
        )

    cash_weeks: list[CashWeekRecord] = []
    committed_map = committed_cash_outflow_e6 or {}
    if isinstance(weekly_cash_cap_e6, Mapping):
        for wk, cap in sorted(weekly_cash_cap_e6.items()):
            wk_i = int(wk)
            cash_weeks.append(
                CashWeekRecord(
                    week_index=wk_i,
                    committed_outflow_week_e6=committed_map.get(wk_i),
                    cash_cap_week_e6=int(cap),
                )
            )
    elif isinstance(weekly_cash_cap_e6, int):
        for wk in range(0, 14):
            cash_weeks.append(
                CashWeekRecord(
                    week_index=wk,
                    committed_outflow_week_e6=committed_map.get(wk),
                    cash_cap_week_e6=weekly_cash_cap_e6,
                )
            )

    gov = GovernanceRecord(
        incentive_scheme=context.buyer_incentive_scheme,
        participants_include_horizontal_competitors=context.participants_include_horizontal_competitors,
    )
    return CanonicalWorldState.from_records(
        skus=[sku_rec],
        suppliers=sup_recs,
        warehouse_spaces=spaces,
        sku_volumes_m3=sku_vols,
        dock_flows=dock_flows,
        cash_weeks=cash_weeks,
        wacc_annual=wacc_annual,
        governance=gov,
    )


def _extract_sku_constraints(
    state: CanonicalWorldState,
    sku: str,
    out: dict[str, object],
) -> None:
    if sku not in state.skus.sku_ids:
        return
    idx = state.skus.index_of(sku)
    if bool(state.skus.has_daily_demand[idx]):
        out["daily_demand"] = Decimal(str(float(state.skus.daily_demand[idx])))
    if bool(state.skus.has_shelf_life[idx]):
        out["shelf_life_days"] = Decimal(str(float(state.skus.shelf_life_days[idx])))
    if bool(state.skus.has_s4_audit[idx]) and bool(state.skus.s4_unresolved_phantom[idx]):
        out["s4_open"] = True
    runway, chip = state.skus.days_to_stockout(sku)
    out["runway_days"] = runway
    out["runway_chip"] = chip
    if (
        out["daily_demand"] is not None
        and bool(state.skus.has_list_price[idx])
        and bool(state.skus.has_unit_cost[idx])
    ):
        margin_unit = max(0, int(state.skus.list_price_e6[idx]) - int(state.skus.unit_cost_e6[idx]))
        out["daily_gross_margin_e6"] = int(
            EXACT_CTX.multiply(out["daily_demand"], Decimal(margin_unit)).to_integral_value()  # type: ignore[arg-type]
        )


def _extract_space_supplier_cash(
    state: CanonicalWorldState,
    sku: str,
    out: dict[str, object],
) -> None:
    # Space view: incomplete/absent space propagates has_space=False (fail-closed P-NEG-7)
    loc_idx = state.space.location_index()
    sku_vol = state.space.sku_unit_volume(sku)
    if (
        loc_idx is not None
        and bool(state.space.has_available_volume[loc_idx])
        and bool(state.space.has_used_volume[loc_idx])
        and sku_vol is not None
    ):
        out["has_space"] = True
        out["available_volume_m3"] = Decimal(str(float(state.space.available_volume_m3[loc_idx])))
        out["used_volume_m3"] = Decimal(str(float(state.space.used_volume_m3[loc_idx])))
        out["unit_volume_m3"] = sku_vol
        if bool(state.space.has_overflow_3pl_cost[loc_idx]):
            out["overflow_3pl_cost_m3_day_e6"] = int(state.space.overflow_3pl_cost_m3_day_e6[loc_idx])
    else:
        out["has_space"] = False

    p90_vals = [
        Decimal(str(float(state.suppliers.lead_time_p90[i])))
        for i, s_id in enumerate(state.suppliers.sku_ids)
        if s_id == sku and bool(state.suppliers.has_lead_time_p90[i])
    ]
    if p90_vals:
        out["lead_time_p90_days"] = max(p90_vals)

    caps: dict[int, int] = {}
    committed: dict[int, int] = {}
    for wk in state.cash.week_indices:
        c_val = state.cash.cap_at(wk)
        if c_val is not None:
            caps[wk] = c_val
        cm_val = state.cash.committed_at(wk)
        if cm_val is not None:
            committed[wk] = cm_val
    if caps:
        out["weekly_cash_cap_e6"] = caps
    if committed:
        out["committed_cash_outflow_e6"] = committed


def _extract_world_constraints(
    state: CanonicalWorldState,
    sku: str,
) -> dict[str, object]:
    """Extract physical & financial constraints from ``CanonicalWorldState`` honoring ``has_*`` masks."""
    out: dict[str, object] = {
        "has_space": False,
        "available_volume_m3": None,
        "used_volume_m3": _ZERO,
        "unit_volume_m3": None,
        "overflow_3pl_cost_m3_day_e6": None,
        "daily_demand": None,
        "shelf_life_days": None,
        "runway_days": None,
        "runway_chip": "no_medido",
        "s4_open": False,
        "weekly_cash_cap_e6": None,
        "committed_cash_outflow_e6": None,
        "daily_gross_margin_e6": None,
        "lead_time_p90_days": None,
    }
    _extract_sku_constraints(state, sku, out)
    _extract_space_supplier_cash(state, sku, out)
    return out


@dataclass(frozen=True)
class _TableConstraints:
    effective_state: CanonicalWorldState
    ws_data: dict[str, object]
    eff_daily_demand: Decimal | None
    eff_shelf_life: Decimal | None
    eff_avail_vol: Decimal | None
    eff_used_vol: Decimal
    eff_unit_vol: Decimal | None
    eff_overflow_cost: int | None
    eff_has_space: bool | None
    eff_cash_cap: Mapping[int, int] | int | None
    eff_committed_cash: Mapping[int, int] | None


@dataclass
class _Pr1Accum:
    path_cards: list[NegotiationPathCard]
    measured_scenarios: list[Scenario]
    unmeasured_scenarios: list[Scenario]


def _antitrust_early_outcome(
    context: NegotiationContext,
    vault: PrivateReservationVault,
    world_state: CanonicalWorldState | None,
) -> NegotiationTableOutcome | None:
    horizontal_flag = context.participants_include_horizontal_competitors or (
        world_state is not None and world_state.governance.participants_include_horizontal_competitors
    )
    if not horizontal_flag:
        return None
    ctx_flagged = (
        context
        if context.participants_include_horizontal_competitors
        else replace(context, participants_include_horizontal_competitors=True)
    )
    esc = check_antitrust_horizontal_gate(ctx_flagged)
    assert esc is not None
    assert_no_vault_leak(esc, vault)
    assert verify_guided(esc) == []
    return NegotiationTableOutcome(
        sku=context.sku,
        dossier=None,
        holdup_gate=None,
        award_plan=None,
        cachon_report=None,
        internal_nash=None,
        internal_mandate=None,
        path_cards=(),
        pr1_options=(),
        parameter_sheet=None,
        guided_outcome=esc,
        runway_evidence_chip="no_medido",
    )


def _sanitize_supplier_bids(
    bids: Sequence[TcoBid],
) -> tuple[list[str], dict[str, str], frozenset[str]]:
    quarantined_all: list[str] = []
    sanitized_notes_by_supplier: dict[str, str] = {}
    public_supplier_keys = frozenset(b.supplier_key for b in bids)
    for bid in bids:
        if bid.untrusted_notes:
            san = sanitize_untrusted_text(bid.untrusted_notes)
            sanitized_notes_by_supplier[bid.supplier_key] = san.clean_text
            if san.injection_detected:
                quarantined_all.extend(f"{bid.supplier_key}:{frag}" for frag in san.quarantined_fragments)
    return quarantined_all, sanitized_notes_by_supplier, public_supplier_keys


def _compute_eff_overflow_cost(
    allow_3pl_overflow: bool,
    overflow_3pl_cost_m3_e6: int | None,
    overflow_storage_days: int | None,
    ws_rate: object,
    demand_units: int,
    eff_daily_demand: Decimal | None,
) -> int | None:
    if not allow_3pl_overflow:
        return None
    if overflow_3pl_cost_m3_e6 is not None:
        return overflow_3pl_cost_m3_e6
    if ws_rate is None:
        return None
    daily_rate = int(ws_rate)  # type: ignore[arg-type]
    if overflow_storage_days is not None:
        if overflow_storage_days <= 0:
            raise ValueError("overflow_storage_days must be > 0")
        return daily_rate * overflow_storage_days
    if eff_daily_demand is not None and eff_daily_demand > _ZERO:
        horizon_days = max(1, math.ceil(float(Decimal(demand_units) / eff_daily_demand)))
        return daily_rate * horizon_days
    return None


def _resolve_table_constraints(
    *,
    context: NegotiationContext,
    bids: Sequence[TcoBid],
    demand_units: int,
    world_state: CanonicalWorldState | None,
    wacc_annual: Decimal,
    daily_demand: Decimal | None,
    shelf_life_days: Decimal | None,
    available_volume_m3: Decimal | None,
    used_volume_m3: Decimal,
    unit_volume_m3: Decimal | None,
    overflow_3pl_cost_m3_e6: int | None,
    allow_3pl_overflow: bool,
    overflow_storage_days: int | None,
    has_space: bool | None,
    weekly_cash_cap_e6: Mapping[int, int] | int | None,
    committed_cash_outflow_e6: Mapping[int, int] | None,
) -> _TableConstraints:
    effective_state = world_state or _synthesize_minimal_world_state(
        context,
        bids,
        demand_units=demand_units,
        daily_demand=daily_demand,
        shelf_life_days=shelf_life_days,
        available_volume_m3=available_volume_m3,
        used_volume_m3=used_volume_m3 if available_volume_m3 is not None else None,
        unit_volume_m3=unit_volume_m3,
        overflow_3pl_cost_m3_e6=overflow_3pl_cost_m3_e6,
        has_space=has_space,
        weekly_cash_cap_e6=weekly_cash_cap_e6,
        committed_cash_outflow_e6=committed_cash_outflow_e6,
        wacc_annual=wacc_annual,
    )
    ws_data = _extract_world_constraints(effective_state, context.sku)
    eff_daily_demand = daily_demand if daily_demand is not None else ws_data["daily_demand"]  # type: ignore[assignment]
    eff_shelf_life = shelf_life_days if shelf_life_days is not None else ws_data["shelf_life_days"]  # type: ignore[assignment]
    eff_avail_vol = available_volume_m3 if available_volume_m3 is not None else ws_data["available_volume_m3"]  # type: ignore[assignment]
    eff_used_vol: Decimal = used_volume_m3 if available_volume_m3 is not None else ws_data["used_volume_m3"]  # type: ignore[assignment]
    eff_unit_vol = unit_volume_m3 if unit_volume_m3 is not None else ws_data["unit_volume_m3"]  # type: ignore[assignment]
    eff_overflow_cost = _compute_eff_overflow_cost(
        allow_3pl_overflow,
        overflow_3pl_cost_m3_e6,
        overflow_storage_days,
        ws_data["overflow_3pl_cost_m3_day_e6"],
        demand_units,
        eff_daily_demand,
    )
    if has_space is not None:
        eff_has_space: bool | None = has_space
    elif available_volume_m3 is not None:
        eff_has_space = True
    elif world_state is not None:
        eff_has_space = bool(ws_data["has_space"])
    else:
        eff_has_space = None
    eff_cash_cap = weekly_cash_cap_e6 if weekly_cash_cap_e6 is not None else ws_data["weekly_cash_cap_e6"]
    eff_committed_cash = (
        committed_cash_outflow_e6
        if committed_cash_outflow_e6 is not None
        else ws_data["committed_cash_outflow_e6"]
    )
    return _TableConstraints(
        effective_state=effective_state,
        ws_data=ws_data,
        eff_daily_demand=eff_daily_demand,
        eff_shelf_life=eff_shelf_life,
        eff_avail_vol=eff_avail_vol,
        eff_used_vol=eff_used_vol,
        eff_unit_vol=eff_unit_vol,
        eff_overflow_cost=eff_overflow_cost,
        eff_has_space=eff_has_space,
        eff_cash_cap=eff_cash_cap,  # type: ignore[arg-type]
        eff_committed_cash=eff_committed_cash,  # type: ignore[arg-type]
    )


def _evaluate_table_dossier(
    context: NegotiationContext,
    vault: PrivateReservationVault,
    bids: Sequence[TcoBid],
    demand_units: int,
    tc: _TableConstraints,
    allow_3pl_overflow: bool,
    operator_proposal_id: str | None,
    operator_proposal_supplier_key: str | None,
) -> tuple[HoldUpGateResult, CoupledDecisionDossier]:
    holdup_gate = KraljicHoldUpGate.evaluate(context, vault)
    proposed_mode = "reverse_auction" if holdup_gate.auction_eligible else "cachon_coordination"
    intent_delta: dict[str, Decimal | int | str] = {
        "order_qty": demand_units,
        "negotiation_mode": proposed_mode,
        "risk_tier": TIER_IRREVERSIBLE,
    }
    if bids:
        intent_delta["unit_price_e6"] = min(b.landed_per_unit_e6 for b in bids)
    if allow_3pl_overflow and tc.eff_overflow_cost is not None:
        intent_delta["allow_3pl_overflow"] = "true"
    intent = PerturbationIntent(
        kind="negotiation",
        sku_ids=(context.sku,),
        proposed_delta=intent_delta,
        operator_proposal_id=operator_proposal_id or operator_proposal_supplier_key,
        requires_irreversible_commit=True,
    )
    return holdup_gate, OperationalConstraintDAG().evaluate_intent(tc.effective_state, intent)


def _compute_runway_and_stagger(
    context: NegotiationContext,
    bids: Sequence[TcoBid],
    dossier: CoupledDecisionDossier,
    ws_data: dict[str, object],
) -> tuple[Decimal | None, EvidenceChip, Decimal | None, bool, int | None, list[str]]:
    l1_verdict = dossier.verdict_for("L1_MASA_FISICA")
    l2_verdict = dossier.verdict_for("L2_TIEMPO_COBERTURA")
    s4_unresolved = (
        context.has_unresolved_s4_phantom
        or bool(ws_data["s4_open"])
        or l1_verdict.status == "VIOLATIONS"
    )
    runway_days: Decimal | None = (
        context.days_to_stockout if context.days_to_stockout is not None else ws_data["runway_days"]  # type: ignore[assignment]
    )
    fallback_chip: EvidenceChip = (
        "medido" if runway_days is not None and l1_verdict.status == "PASSED"
        else ("declarado" if runway_days is not None else "no_medido")
    )
    raw_chip: EvidenceChip = ws_data["runway_chip"] if ws_data["runway_days"] is not None else fallback_chip  # type: ignore[assignment]
    # P-NEG-8: under open S4 phantom stock, runway chip MUST NEVER be "medido"
    runway_chip: EvidenceChip = (
        ("declarado" if runway_days is not None else "no_medido") if s4_unresolved else raw_chip
    )

    measured_p90: Decimal | None = context.lead_time_p90_days
    if measured_p90 is None:
        bid_p90s = [b.measured_lead_time_p90_days for b in bids if b.measured_lead_time_p90_days is not None]
        if bid_p90s:
            measured_p90 = max(bid_p90s)
        elif ws_data["lead_time_p90_days"] is not None:
            measured_p90 = ws_data["lead_time_p90_days"]  # type: ignore[assignment]

    staggered_activated = False
    margin_at_risk_e6: int | None = None
    unmeasured_all: list[str] = []
    l2_ctx = dossier.law_context.get("L2_TIEMPO_COBERTURA")
    l2_margin = l2_ctx.get("margin_at_risk_e6") if isinstance(l2_ctx, dict) else None

    if runway_days is not None and measured_p90 is not None and measured_p90 > runway_days:
        staggered_activated = True
        gap_days = EXACT_CTX.subtract(measured_p90, runway_days)
        daily_margin = (
            context.daily_gross_margin_e6
            if context.daily_gross_margin_e6 is not None
            else ws_data["daily_gross_margin_e6"]
        )
        if daily_margin is not None:
            margin_at_risk_e6 = int(
                EXACT_CTX.multiply(gap_days, Decimal(int(daily_margin))).to_integral_value()  # type: ignore[arg-type]
            )
        elif l2_margin is not None:
            margin_at_risk_e6 = int(l2_margin)
        else:
            unmeasured_all.append("daily_gross_margin_e6")
    elif l2_verdict.status == "VIOLATIONS":
        staggered_activated = True
        if l2_margin is not None:
            margin_at_risk_e6 = int(l2_margin)

    return runway_days, runway_chip, measured_p90, staggered_activated, margin_at_risk_e6, unmeasured_all


def _solve_table_milp(
    *,
    context: NegotiationContext,
    bids: Sequence[TcoBid],
    demand_units: int,
    tc: _TableConstraints,
    reorder_point: Decimal,
    wacc_annual: Decimal,
    reserve_price_e6: int | None = None,
    theta_max: Decimal = Decimal("1.0"),
    benchmark_floor_e6: int | None = None,
    abnormal_bid_band: Decimal = Decimal("0.15"),
) -> AwardPlan:
    return solve_tco_award_milp(
        sku=context.sku,
        demand_units=demand_units,
        bids=bids,
        reserve_price_e6=reserve_price_e6,
        theta_max=theta_max,
        wacc_annual=wacc_annual,
        daily_demand=tc.eff_daily_demand,  # type: ignore[arg-type]
        reorder_point=reorder_point,
        shelf_life_days=tc.eff_shelf_life,  # type: ignore[arg-type]
        available_volume_m3=tc.eff_avail_vol,  # type: ignore[arg-type]
        used_volume_m3=tc.eff_used_vol,  # type: ignore[arg-type]
        unit_volume_m3=tc.eff_unit_vol,  # type: ignore[arg-type]
        overflow_3pl_cost_m3_e6=tc.eff_overflow_cost,  # type: ignore[arg-type]
        has_space=tc.eff_has_space,  # type: ignore[arg-type]
        eo_classification=context.eo_classification,
        weekly_cash_cap_e6=tc.eff_cash_cap,  # type: ignore[arg-type]
        committed_cash_outflow_e6=tc.eff_committed_cash,  # type: ignore[arg-type]
        benchmark_floor_e6=benchmark_floor_e6,
        abnormal_bid_band=abnormal_bid_band,
    )


def _apply_stagger_margin(
    base_tco_e6: int | None,
    staggered_activated: bool,
    margin_at_risk_e6: int | None,
) -> int | None:
    if base_tco_e6 is None or not staggered_activated:
        return base_tco_e6
    return base_tco_e6 + margin_at_risk_e6 if margin_at_risk_e6 is not None else None


def _add_scenario_or_unmeasured(
    acc: _Pr1Accum,
    *,
    tco_e6: int | None,
    label: str,
    summary: str,
    unmeasured_summary: str,
    action: str,
    tradeoffs_prefix: str = "Net TCO",
    tradeoffs_suffix: str = "",
) -> None:
    if tco_e6 is not None:
        acc.measured_scenarios.append(
            Scenario(
                label=label,
                summary=summary,
                metrics={"net_tco_usd": float(e6_to_decimal(tco_e6))},
                action=action,
                tradeoffs=f"{tradeoffs_prefix} ${e6_to_decimal(tco_e6):,.2f}{tradeoffs_suffix}",
            )
        )
    else:
        acc.unmeasured_scenarios.append(
            Scenario(
                label=label,
                summary=unmeasured_summary,
                metrics={},
                action=action,
                tradeoffs="Cannot score without measured inputs (score=0.0, recommended=False)."
                if tradeoffs_prefix == "Operator"
                else "Score=0.0, recommended=False.",
            )
        )


def _build_pr1_cards_and_options(
    *,
    context: NegotiationContext,
    bids_for_solver: Sequence[TcoBid],
    award_plan: AwardPlan,
    holdup_gate: HoldUpGateResult,
    tc: _TableConstraints,
    demand_units: int,
    reorder_point: Decimal,
    wacc_annual: Decimal,
    reserve_price_e6: int | None,
    theta_max: Decimal,
    operator_proposal_supplier_key: str | None,
    operator_proposal_tco_e6: int | None,
    operator_proposal_id: str | None,
    missing_core_switch_data: bool,
    staggered_activated: bool,
    margin_at_risk_e6: int | None,
    unmeasured_tuple: tuple[str, ...],
) -> tuple[list[NegotiationPathCard], tuple[ExecutionOption, ...]]:
    acc = _Pr1Accum(path_cards=[], measured_scenarios=[], unmeasured_scenarios=[])

    incumbent_bids = [b for b in bids_for_solver if b.is_incumbent]
    incumbent_tco_e6: int | None = None
    if incumbent_bids and context.lead_time_std_days is not None:
        inc_plan = _solve_table_milp(
            context=context,
            bids=incumbent_bids,
            demand_units=demand_units,
            tc=tc,
            reorder_point=reorder_point,
            wacc_annual=wacc_annual,
        )
        if inc_plan.feasible:
            incumbent_tco_e6 = inc_plan.total_tco_e6

    # (a) Operator proposal (operator:)
    op_tco_e6 = operator_proposal_tco_e6
    if op_tco_e6 is None and operator_proposal_supplier_key is not None and not missing_core_switch_data:
        op_bids = [b for b in bids_for_solver if b.supplier_key == operator_proposal_supplier_key]
        if op_bids:
            op_plan = _solve_table_milp(
                context=context,
                bids=op_bids,
                demand_units=demand_units,
                tc=tc,
                reorder_point=reorder_point,
                wacc_annual=wacc_annual,
            )
            if op_plan.feasible:
                op_tco_e6 = op_plan.total_tco_e6
    op_tco_e6 = _apply_stagger_margin(op_tco_e6, staggered_activated, margin_at_risk_e6)
    op_action = OPERATOR_PREFIX + f"negotiation:{operator_proposal_id or 'proposed'}"
    _add_scenario_or_unmeasured(
        acc,
        tco_e6=op_tco_e6 if not missing_core_switch_data else None,
        label=f"Operator proposal ({operator_proposal_id or operator_proposal_supplier_key or 'buyer'})",
        summary="Buyer's proposed negotiation strategy evaluated on identical TCO criteria.",
        unmeasured_summary="Unmeasured: missing switching_cost_e6, lead_time_std_days, or feasible bid.",
        action=op_action,
        tradeoffs_prefix="Operator" if (op_tco_e6 is None or missing_core_switch_data) else "Net TCO",
    )

    # (b) Motor path: Reverse Auction (only if KraljicHoldUpGate permits)
    if not holdup_gate.auction_eligible:
        acc.path_cards.append(
            NegotiationPathCard(
                mode="reverse_auction",
                eligible=False,
                veto_reason=VETO_AUCTION_ON_SPECIFIC_ASSETS,
                net_tco_e6=None,
                working_capital_delta_e6=None,
                unmeasured_inputs=unmeasured_tuple,
                label="Reverse auction (VETOED)",
                action="negotiation:vetoed:reverse_auction",
                summary=f"Blocked by {VETO_AUCTION_ON_SPECIFIC_ASSETS}: {'; '.join(holdup_gate.reasons)}",
            )
        )
    else:
        auc_raw = award_plan.total_tco_e6 if (award_plan.feasible and not missing_core_switch_data) else None
        auc_tco = _apply_stagger_margin(auc_raw, staggered_activated, margin_at_risk_e6)
        card = NegotiationPathCard(
            mode="reverse_auction",
            eligible=True,
            veto_reason=None,
            net_tco_e6=auc_tco,
            working_capital_delta_e6=0 if auc_tco is not None else None,
            unmeasured_inputs=() if auc_tco is not None else unmeasured_tuple,
            label="Multi-attribute TCO reverse auction",
            action="negotiation:reverse_auction",
            summary="HiGHS multi-attribute TCO allocation under Kraljic leverage/non_critical rules.",
        )
        acc.path_cards.append(card)
        _add_scenario_or_unmeasured(
            acc,
            tco_e6=auc_tco,
            label=card.label,
            summary=card.summary,
            unmeasured_summary="Unmeasured: missing switching_cost_e6, lead_time_std_days, or margin_at_risk.",
            action=card.action,
        )

    # (c) Motor path: Dual-sourcing / Cachon relational coordination
    dual_plan = (
        _solve_table_milp(
            context=context,
            bids=bids_for_solver,
            demand_units=demand_units,
            tc=tc,
            reorder_point=reorder_point,
            wacc_annual=wacc_annual,
            reserve_price_e6=reserve_price_e6,
            theta_max=Decimal("0.70"),
        )
        if len(bids_for_solver) >= 2
        else None
    )
    dual_raw = (
        dual_plan.total_tco_e6
        if (dual_plan is not None and dual_plan.feasible and not missing_core_switch_data)
        else None
    )
    dual_tco = _apply_stagger_margin(dual_raw, staggered_activated, margin_at_risk_e6)
    dual_card = NegotiationPathCard(
        mode="dual_source_develop",
        eligible=True,
        veto_reason=None,
        net_tco_e6=dual_tco,
        working_capital_delta_e6=0 if dual_tco is not None else None,
        unmeasured_inputs=() if dual_tco is not None else unmeasured_tuple,
        label="Dual-source / supplier development (theta_max=0.70)",
        action="negotiation:dual_source_develop",
        summary="Mitigates hold-up concentration by capping single-supplier volume at 70%.",
    )
    acc.path_cards.append(dual_card)
    _add_scenario_or_unmeasured(
        acc,
        tco_e6=dual_tco,
        label=dual_card.label,
        summary=dual_card.summary,
        unmeasured_summary="Unmeasured: requires measured switching_cost_e6, lead_time_std_days, and >=2 feasible bids.",
        action=dual_card.action,
    )

    # (d) L2 Staggered Delivery path (P-NEG-8: activated whenever lead_time_p90 > days_to_stockout)
    if staggered_activated:
        _append_staggered_card(
            acc,
            context=context,
            bids_for_solver=bids_for_solver,
            demand_units=demand_units,
            tc=tc,
            reorder_point=reorder_point,
            wacc_annual=wacc_annual,
            reserve_price_e6=reserve_price_e6,
            theta_max=theta_max,
            missing_core_switch_data=missing_core_switch_data,
            unmeasured_tuple=unmeasured_tuple,
        )

    # (e) Status quo / Walk-away path (status_quo:) — P-NEG-8 blocks simple 100% walk-away when LT > runway
    _append_status_quo_card(
        acc,
        staggered_activated=staggered_activated,
        incumbent_tco_e6=incumbent_tco_e6,
        margin_at_risk_e6=margin_at_risk_e6,
        missing_core_switch_data=missing_core_switch_data,
        unmeasured_tuple=unmeasured_tuple,
    )

    if acc.measured_scenarios:
        pr1_options = tuple(
            rank_paths(acc.measured_scenarios, [Objective("net_tco_usd", weight=1.0)], acc.unmeasured_scenarios)
        )
    else:
        pr1_options = tuple(
            ExecutionOption(
                label=s.label,
                summary=s.summary,
                score=0.0,
                recommended=False,
                action=s.action,
                tradeoffs=s.tradeoffs,
            )
            for s in acc.unmeasured_scenarios
        )
    return acc.path_cards, pr1_options


def _append_staggered_card(
    acc: _Pr1Accum,
    *,
    context: NegotiationContext,
    bids_for_solver: Sequence[TcoBid],
    demand_units: int,
    tc: _TableConstraints,
    reorder_point: Decimal,
    wacc_annual: Decimal,
    reserve_price_e6: int | None,
    theta_max: Decimal,
    missing_core_switch_data: bool,
    unmeasured_tuple: tuple[str, ...],
) -> None:
    stag_tco: int | None = None
    if not missing_core_switch_data and demand_units >= 2:
        tranche_1 = demand_units // 2
        tranche_2 = demand_units - tranche_1
        plan_t1 = _solve_table_milp(
            context=context,
            bids=bids_for_solver,
            demand_units=tranche_1,
            tc=tc,
            reorder_point=reorder_point,
            wacc_annual=wacc_annual,
            reserve_price_e6=reserve_price_e6,
            theta_max=theta_max,
        )
        plan_t2 = _solve_table_milp(
            context=context,
            bids=bids_for_solver,
            demand_units=tranche_2,
            tc=tc,
            reorder_point=reorder_point,
            wacc_annual=wacc_annual,
            reserve_price_e6=reserve_price_e6,
            theta_max=theta_max,
        )
        if plan_t1.feasible and plan_t2.feasible:
            # Reconcile exact 2-tranche TCO (avoiding double-counting one-time switching cost)
            dup_sw = sum(
                min(a1.switching_cost_e6, a2.switching_cost_e6)
                for a1, a2 in zip(plan_t1.allocations, plan_t2.allocations)
            )
            stag_tco = plan_t1.total_tco_e6 + plan_t2.total_tco_e6 - dup_sw
    stag_card = NegotiationPathCard(
        mode="staggered_delivery",
        eligible=True,
        veto_reason=None,
        net_tco_e6=stag_tco,
        working_capital_delta_e6=0 if stag_tco is not None else None,
        unmeasured_inputs=() if stag_tco is not None else unmeasured_tuple,
        label="Staggered delivery (fast bridge tranche 1 + consolidated tranche 2)",
        action="negotiation:staggered_delivery",
        summary="L2 runway protection: bridges (lead_time_p90 - days_to_stockout) gap without stockout.",
    )
    acc.path_cards.append(stag_card)
    _add_scenario_or_unmeasured(
        acc,
        tco_e6=stag_tco,
        label=stag_card.label,
        summary=stag_card.summary,
        unmeasured_summary="Staggered delivery activated by L2 gap; missing switching/LT data for TCO score.",
        action=stag_card.action,
        tradeoffs_suffix="; avoids stockout margin at risk",
    )


def _append_status_quo_card(
    acc: _Pr1Accum,
    *,
    staggered_activated: bool,
    incumbent_tco_e6: int | None,
    margin_at_risk_e6: int | None,
    missing_core_switch_data: bool,
    unmeasured_tuple: tuple[str, ...],
) -> None:
    sq_action = STATUS_QUO_PREFIX + "negotiation:walk_away_batna"
    if staggered_activated:
        sq_card = NegotiationPathCard(
            mode="walk_away_batna",
            eligible=False,
            veto_reason="L2_LEAD_TIME_EXCEEDS_RUNWAY",
            net_tco_e6=(
                (incumbent_tco_e6 + margin_at_risk_e6)
                if incumbent_tco_e6 is not None and margin_at_risk_e6 is not None
                else None
            ),
            working_capital_delta_e6=None,
            unmeasured_inputs=unmeasured_tuple,
            label="Status quo / simple 100% walk-away (BLOCKED by L2 runway gap)",
            action=sq_action,
            summary="Blocked: measured lead_time_p90 exceeds days_to_stockout; requires staggered bridge.",
        )
        acc.path_cards.append(sq_card)
        acc.unmeasured_scenarios.append(
            Scenario(
                label=sq_card.label,
                summary=sq_card.summary,
                metrics={},
                action=sq_action,
                tradeoffs=(
                    f"Margin at risk ${e6_to_decimal(margin_at_risk_e6):,.2f}"
                    if margin_at_risk_e6 is not None
                    else "Margin at risk unmeasured"
                ),
            )
        )
        return

    sq_tco = incumbent_tco_e6 if not missing_core_switch_data else None
    sq_card = NegotiationPathCard(
        mode="walk_away_batna",
        eligible=True,
        veto_reason=None,
        net_tco_e6=sq_tco,
        working_capital_delta_e6=0 if sq_tco is not None else None,
        unmeasured_inputs=() if sq_tco is not None else unmeasured_tuple,
        label="Status quo (renew incumbent / walk-away benchmark)",
        action=sq_action,
        summary="Baseline cost of renewing incumbent terms without switching.",
    )
    acc.path_cards.append(sq_card)
    _add_scenario_or_unmeasured(
        acc,
        tco_e6=sq_tco,
        label=sq_card.label,
        summary=sq_card.summary,
        unmeasured_summary="Unmeasured: incumbent TCO or measured lead_time_std_days unavailable.",
        action=sq_action,
        tradeoffs_prefix="Baseline TCO",
    )


def _assemble_handoff_outcome(
    *,
    context: NegotiationContext,
    vault: PrivateReservationVault,
    bids: Sequence[TcoBid],
    demand_units: int,
    wacc_annual: Decimal,
    dossier: CoupledDecisionDossier,
    holdup_gate: HoldUpGateResult,
    award_plan: AwardPlan,
    cachon_report: CachonCoordinationReport | None,
    internal_nash: NashBargainingResult | None,
    internal_mandate: InternalMandateCheck,
    path_cards: list[NegotiationPathCard],
    pr1_options: tuple[ExecutionOption, ...],
    runway_days: Decimal | None,
    runway_chip: EvidenceChip,
    measured_p90: Decimal | None,
    staggered_activated: bool,
    margin_at_risk_e6: int | None,
    missing_core_switch_data: bool,
    unmeasured_tuple: tuple[str, ...],
    sanitized_notes_by_supplier: dict[str, str],
    quarantined_all: list[str],
    public_supplier_keys: frozenset[str],
) -> NegotiationTableOutcome:
    annual_spend_est_e6 = (
        min(b.landed_per_unit_e6 for b in bids) * demand_units if bids else 0
    )
    visible_params: dict[str, object] = {
        "kraljic_quadrant": context.kraljic_quadrant,
        "qualified_alternates": context.qualified_alternates,
        "auction_eligible": holdup_gate.auction_eligible,
        "auction_veto_reason": holdup_gate.veto_reason,
        "demand_units": demand_units,
        "best_landed_per_unit_e6": min((b.landed_per_unit_e6 for b in bids), default=None),
        "dpo_equivalent_per_day_e6": dpo_equivalent_usd_per_day_e6(
            annual_spend_e6=annual_spend_est_e6, wacc_annual=wacc_annual
        ),
        "days_to_stockout": str(runway_days) if runway_days is not None else None,
        "measured_lead_time_p90_days": str(measured_p90) if measured_p90 is not None else None,
        "staggered_delivery_activated": staggered_activated,
        "margin_at_risk_e6": margin_at_risk_e6,
        "abnormal_bid_suppliers": list(award_plan.abnormal_bid_suppliers),
        "trunk_verdicts": {v.law_id: v.status for v in dossier.verdicts},
        "internal_mandate_aligned": internal_mandate.aligned,
        "internal_objecting_hats": list(internal_mandate.objecting_hats),
        "internal_unevaluable_hats": list(internal_mandate.unevaluable_hats),
        "sanitized_supplier_notes": sanitized_notes_by_supplier,
    }
    if cachon_report is not None:
        visible_params["cachon_integrated_optimal_qty"] = cachon_report.integrated_optimal_qty
        visible_params["cachon_coordinating_contracts"] = [
            c.contract_type for c in cachon_report.contracts if c.coordinates_channel
        ]

    sheet = TableParameterSheet(
        sku=context.sku,
        visible_buyer_params=visible_params,
        private_vault=vault,
        unmeasured_inputs=unmeasured_tuple,
        scored_po_ids=context.scored_po_ids,
        runway_evidence_chip=runway_chip,
        quarantined_injections=tuple(quarantined_all),
        public_supplier_keys=tuple(sorted(public_supplier_keys)),
    )
    external_data = sheet.to_external_handoff_dict()

    residuals: list[Residual] = [
        Residual(
            description=(
                "T15 human face-to-face supplier negotiation, commercial judgment, and explicit "
                "out-of-band HMAC signature (TTL <= 120s) before any ERP commitment."
            ),
            owner=OWNER_HUMAN,
            risk_if_skipped=(
                "Violates T15 irreducible human boundary, creates Moral Crumple Zone liability, "
                "and risks unauthorized binding commitments."
            ),
        )
    ]
    for v in dossier.verdicts:
        if v.status != "PASSED":
            residuals.append(
                Residual(
                    description=f"Trunk {v.law_id} [{v.status}]: {v.detail or ', '.join(v.missing_columns)}",
                    owner=OWNER_HUMAN,
                    risk_if_skipped=v.risk_if_skipped,
                )
            )

    handoff = HandoffPacket(
        title=f"Pre-table Negotiation Handoff (T15) — {context.sku}",
        steps=[
            f"Verify all 7 Canonical Trunk verdicts (violated: {', '.join(dossier.violated_laws) or 'none'}; unevaluable: {', '.join(dossier.unevaluable_laws) or 'none'}).",
            f"Resolve internal mandate clashes before supplier outreach (objecting hats: {', '.join(internal_mandate.objecting_hats) or 'none'}).",
            "Compare PR-1 paths (operator: vs motor vs status_quo:) and verify unmeasured_inputs list.",
            "Execute T15 negotiation with the supplier using only visible parameter sheet.",
            "Stage TIER_IRREVERSIBLE award changeset and sign HMAC Approval (ttl_seconds <= 120) prior to ERP commit.",
        ],
        artifact=(
            f"SKU={context.sku} | Kraljic={context.kraljic_quadrant} | "
            f"Auction={'ELIGIBLE' if holdup_gate.auction_eligible else holdup_gate.veto_reason} | "
            f"RunwayChip={runway_chip} | Staggered={staggered_activated} | "
            f"AwardStatus={award_plan.status} | Unmeasured={len(unmeasured_tuple)} | "
            f"QuarantinedInjections={len(quarantined_all)}"
        ),
        data=external_data,
        deadline="HMAC Approval TTL <= 120s before ERP commit",
        risk_if_skipped="Entering supplier negotiation without reconciled TCO, physical limits, or internal mandate.",
    )

    confidence = max(
        CONFIDENCE_FLOOR,
        round(1.0 - 0.10 * len(dossier.unevaluable_laws) - (0.15 if missing_core_switch_data else 0.0), 4),
    )
    guided_base = as_handoff(
        summary=(
            f"Pre-table negotiation package ready for human T15 execution on {context.sku} "
            f"(award={award_plan.status}, trunk_violations={len(dossier.violated_laws)}, "
            f"unmeasured={len(unmeasured_tuple)})."
        ),
        packets=[handoff],
        confidence=confidence,
        residuals=residuals,
    )
    guided_outcome = replace(guided_base, options=list(pr1_options))

    # Final fail-closed gates: 0 vault leaks and 0 verify_guided issues; NEVER EXECUTED here
    assert guided_outcome.status == HANDOFF and guided_outcome.status != EXECUTED
    assert_no_vault_leak(handoff, vault, allowed_public_supplier_keys=public_supplier_keys)
    assert_no_vault_leak(guided_outcome, vault, allowed_public_supplier_keys=public_supplier_keys)
    issues = verify_guided(guided_outcome)
    if issues:
        raise RuntimeError(f"GuidedOutcome contract failed: {issues}")

    return NegotiationTableOutcome(
        sku=context.sku,
        dossier=dossier,
        holdup_gate=holdup_gate,
        award_plan=award_plan,
        cachon_report=cachon_report,
        internal_nash=internal_nash,
        internal_mandate=internal_mandate,
        path_cards=tuple(path_cards),
        pr1_options=pr1_options,
        parameter_sheet=sheet,
        guided_outcome=guided_outcome,
        staggered_delivery_activated=staggered_activated,
        margin_at_risk_e6=margin_at_risk_e6,
        runway_evidence_chip=runway_chip,
    )


def prepare_negotiation_table(
    *,
    context: NegotiationContext,
    vault: PrivateReservationVault,
    bids: Sequence[TcoBid],
    demand_units: int,
    world_state: CanonicalWorldState | None = None,
    operator_proposal_supplier_key: str | None = None,
    operator_proposal_tco_e6: int | None = None,
    operator_proposal_id: str | None = None,
    reserve_price_e6: int | None = None,
    theta_max: Decimal = Decimal("1.0"),
    wacc_annual: Decimal = Decimal("0.12"),
    daily_demand: Decimal | None = None,
    reorder_point: Decimal = _ZERO,
    shelf_life_days: Decimal | None = None,
    available_volume_m3: Decimal | None = None,
    used_volume_m3: Decimal = _ZERO,
    unit_volume_m3: Decimal | None = None,
    overflow_3pl_cost_m3_e6: int | None = None,
    allow_3pl_overflow: bool = False,
    overflow_storage_days: int | None = None,
    has_space: bool | None = None,
    weekly_cash_cap_e6: Mapping[int, int] | int | None = None,
    committed_cash_outflow_e6: Mapping[int, int] | None = None,
    benchmark_floor_e6: int | None = None,
    abnormal_bid_band: Decimal = Decimal("0.15"),
    cachon_pmf: DiscretePMF | None = None,
    retail_price_e6: int | None = None,
    production_cost_e6: int | None = None,
    salvage_value_e6: int = 0,
    supplier_floor_e6: int | None = None,
    hat_inputs: HatInputs | None = None,
    hat_thresholds: Mapping[str, float | None] | None = None,
) -> NegotiationTableOutcome:
    """Prepare a complete, data-fenced, Trunk-coupled pre-table negotiation package (Level 1)."""
    if context.sku != vault.sku:
        raise ValueError(f"context.sku ({context.sku!r}) != vault.sku ({vault.sku!r})")

    # 1. ANTITRUST_HORIZONTAL_GATE — FIRST, before any solver or draft
    early_antitrust = _antitrust_early_outcome(context, vault, world_state)
    if early_antitrust is not None:
        return early_antitrust

    # 2. Sanitize ALL non-empty supplier notes (even if contains_untrusted_text=False)
    quarantined_all, sanitized_notes_by_supplier, public_supplier_keys = _sanitize_supplier_bids(bids)

    # 3. Coupled Canonical Operational Trunk evaluation (7 Conservation Laws)
    tc = _resolve_table_constraints(
        context=context,
        bids=bids,
        demand_units=demand_units,
        world_state=world_state,
        wacc_annual=wacc_annual,
        daily_demand=daily_demand,
        shelf_life_days=shelf_life_days,
        available_volume_m3=available_volume_m3,
        used_volume_m3=used_volume_m3,
        unit_volume_m3=unit_volume_m3,
        overflow_3pl_cost_m3_e6=overflow_3pl_cost_m3_e6,
        allow_3pl_overflow=allow_3pl_overflow,
        overflow_storage_days=overflow_storage_days,
        has_space=has_space,
        weekly_cash_cap_e6=weekly_cash_cap_e6,
        committed_cash_outflow_e6=committed_cash_outflow_e6,
    )
    holdup_gate, dossier = _evaluate_table_dossier(
        context, vault, bids, demand_units, tc, allow_3pl_overflow,
        operator_proposal_id, operator_proposal_supplier_key,
    )

    # 4. L1 S4 phantom stock check & L2 runway vs. lead_time_p90 check (P-NEG-8)
    runway_days, runway_chip, measured_p90, staggered_activated, margin_at_risk_e6, unmeasured_all = (
        _compute_runway_and_stagger(context, bids, dossier, tc.ws_data)
    )

    # 5. Deterministic Solvers (0 LLM): MILP + optional Cachon + internal Nash
    bids_for_solver = [
        (replace(b, switching_cost_e6=vault.switching_cost_e6)
         if not b.is_incumbent and b.switching_cost_e6 is None and vault.switching_cost_e6 is not None
         else b)
        for b in bids
    ]
    award_plan = _solve_table_milp(
        context=context,
        bids=bids_for_solver,
        demand_units=demand_units,
        tc=tc,
        reorder_point=reorder_point,
        wacc_annual=wacc_annual,
        reserve_price_e6=reserve_price_e6,
        theta_max=theta_max,
        benchmark_floor_e6=benchmark_floor_e6,
        abnormal_bid_band=abnormal_bid_band,
    )
    unmeasured_all.extend(award_plan.unmeasured_inputs)
    if vault.switching_cost_e6 is None:
        unmeasured_all.append("vault.switching_cost_e6")
    if context.lead_time_std_days is None:
        unmeasured_all.append("context.lead_time_std_days")
    for v in dossier.verdicts:
        if v.status == "NOT_EVALUABLE":
            unmeasured_all.extend(v.missing_columns)
    unmeasured_tuple = tuple(dict.fromkeys(unmeasured_all))

    cachon_report: CachonCoordinationReport | None = None
    if cachon_pmf is not None and retail_price_e6 is not None and production_cost_e6 is not None and bids:
        w0 = min(b.unit_price_e6 for b in bids)
        if retail_price_e6 > w0 > production_cost_e6 >= salvage_value_e6 >= 0:
            cachon_report = coordinate_cachon_contracts(
                pmf=cachon_pmf,
                retail_price_e6=retail_price_e6,
                production_cost_e6=production_cost_e6,
                salvage_value_e6=salvage_value_e6,
                wholesale_price_e6=w0,
            )

    internal_nash = (
        solve_nash_bargaining(
            buyer_walk_away_e6=vault.walk_away_tco_e6,
            supplier_walk_away_e6=supplier_floor_e6,
        )
        if supplier_floor_e6 is not None
        else None
    )

    # 6. Internal Mandate Check (hat_council + objection)
    internal_mandate = run_internal_mandate_check(
        context.sku,
        hat_inputs=hat_inputs,
        proposed_order_qty=float(demand_units) if demand_units > 0 else None,
        hat_thresholds=hat_thresholds,
    )

    # 7. PR-1 Counterfactual Ranking (operator: vs motor vs status_quo:)
    missing_core_switch_data = vault.switching_cost_e6 is None or context.lead_time_std_days is None
    path_cards, pr1_options = _build_pr1_cards_and_options(
        context=context,
        bids_for_solver=bids_for_solver,
        award_plan=award_plan,
        holdup_gate=holdup_gate,
        tc=tc,
        demand_units=demand_units,
        reorder_point=reorder_point,
        wacc_annual=wacc_annual,
        reserve_price_e6=reserve_price_e6,
        theta_max=theta_max,
        operator_proposal_supplier_key=operator_proposal_supplier_key,
        operator_proposal_tco_e6=operator_proposal_tco_e6,
        operator_proposal_id=operator_proposal_id,
        missing_core_switch_data=missing_core_switch_data,
        staggered_activated=staggered_activated,
        margin_at_risk_e6=margin_at_risk_e6,
        unmeasured_tuple=unmeasured_tuple,
    )

    # 8. Build strictly data-fenced TableParameterSheet & HandoffPacket with T15 Residual
    return _assemble_handoff_outcome(
        context=context,
        vault=vault,
        bids=bids,
        demand_units=demand_units,
        wacc_annual=wacc_annual,
        dossier=dossier,
        holdup_gate=holdup_gate,
        award_plan=award_plan,
        cachon_report=cachon_report,
        internal_nash=internal_nash,
        internal_mandate=internal_mandate,
        path_cards=path_cards,
        pr1_options=pr1_options,
        runway_days=runway_days,
        runway_chip=runway_chip,
        measured_p90=measured_p90,
        staggered_activated=staggered_activated,
        margin_at_risk_e6=margin_at_risk_e6,
        missing_core_switch_data=missing_core_switch_data,
        unmeasured_tuple=unmeasured_tuple,
        sanitized_notes_by_supplier=sanitized_notes_by_supplier,
        quarantined_all=quarantined_all,
        public_supplier_keys=public_supplier_keys,
    )


# ── Safe-Staging Writeback Boundary (TIER_IRREVERSIBLE + HMAC TTL 120s) ───────


def stage_award_changeset(
    store: InMemoryStore,
    award_plan: AwardPlan,
    *,
    dossier: CoupledDecisionDossier,
    target: str = "erp:procurement_award",
    reason: str = "",
) -> Changeset:
    """Stage an irreversible procurement award changeset bound to a verified 7-law dossier.

    Enforces tronco spec §4/§5.1: no ``TIER_IRREVERSIBLE`` changeset may be staged
    without a verified ``CoupledDecisionDossier`` covering ``award_plan.sku`` across
    all 7 Conservation Laws with exact conservation (``conservation_delta_e6 == 0``).
    """
    if not isinstance(dossier, CoupledDecisionDossier):
        raise TypeError(
            f"stage_award_changeset requires a verified CoupledDecisionDossier, "
            f"got {type(dossier).__name__}"
        )
    if award_plan.sku not in dossier.intent.sku_ids:
        raise ValueError(
            f"dossier sku_ids {dossier.intent.sku_ids!r} do not cover award_plan.sku {award_plan.sku!r}"
        )
    if len(dossier.verdicts) != len(ALL_LAWS) or tuple(v.law_id for v in dossier.verdicts) != ALL_LAWS:
        raise ValueError("dossier must contain all 7 Conservation Law verdicts in ALL_LAWS order")
    if dossier.conservation_delta_e6 != 0:
        raise ValueError(
            f"cannot stage award under broken conservation (delta_e6={dossier.conservation_delta_e6})"
        )
    if dossier.guided_outcome.status == ESCALATED:
        raise ValueError("cannot stage award when CoupledDecisionDossier is ESCALATED")
    l7_ctx = dossier.law_context.get("L7_INCENTIVOS_AUTORIDAD")
    l7_verdict = dossier.verdict_for("L7_INCENTIVOS_AUTORIDAD")
    if (
        isinstance(l7_ctx, Mapping)
        and (
            l7_ctx.get("antitrust_escalation")
            or l7_ctx.get("auction_vetoes")
            or l7_ctx.get("vetoes")
            or l7_ctx.get("kraljic_vetoes")
            or l7_ctx.get("ppv_silo_conflict")
        )
    ) or (
        l7_verdict.status == "VIOLATIONS"
        and (
            VETO_AUCTION_ON_SPECIFIC_ASSETS in l7_verdict.detail
            or "ANTITRUST_HORIZONTAL_GATE" in l7_verdict.detail
        )
    ):
        raise ValueError(
            "cannot stage award when L7_INCENTIVOS_AUTORIDAD has antitrust, Kraljic auction veto, "
            "or PPV-silo conflict violations"
        )
    blocking_physical_laws = [
        v.law_id
        for v in dossier.verdicts
        if v.law_id != "L7_INCENTIVOS_AUTORIDAD" and v.status == "VIOLATIONS"
    ]
    if blocking_physical_laws:
        raise ValueError(
            f"cannot stage TIER_IRREVERSIBLE award while trunk laws have VIOLATIONS: {blocking_physical_laws}"
        )
    if not award_plan.feasible or award_plan.status != "OPTIMAL":
        raise ValueError(
            f"cannot stage award changeset for non-optimal AwardPlan (status={award_plan.status!r})"
        )
    edits: dict[str, dict[str, object]] = {}
    for alloc in award_plan.allocations:
        if not alloc.is_active:
            continue
        entity_id = f"{award_plan.sku}::{alloc.supplier_key}"
        edits[entity_id] = {
            "allocated_units": int(alloc.allocated_units),
            "unit_tco_e6": int(alloc.unit_tco_e6),
            "line_tco_e6": int(alloc.line_tco_e6),
            "payment_due_week": int(alloc.payment_due_week),
            "dossier_sha256": dossier.sha256_inputs,
        }
    key = derive_idempotency_key("neg-award", edits)
    return stage(
        store,
        target,
        edits,
        risk_tier=TIER_IRREVERSIBLE,
        idempotency_key=key,
        reason=(
            reason
            or f"Staged procurement award for {award_plan.sku} ({award_plan.demand_units} units, "
            f"dossier={dossier.sha256_inputs[:12]})"
        ),
    )


def commit_award_changeset(
    store: InMemoryStore,
    changeset: Changeset,
    *,
    approval: Approval | None = None,
    now: float | None = None,
    max_ttl_seconds: float = MAX_NEGOTIATION_APPROVAL_TTL_SECONDS,
) -> tuple[ApplyResult, GuidedOutcome]:
    """Apply a TIER_IRREVERSIBLE award changeset ONLY with valid HMAC Approval (TTL <= 120s).

    Raises ``WritebackRefused`` (or ``ApprovalSecretNotConfigured``) if approval is
    missing, mismatched, expired, forged, or exceeds ``max_ttl_seconds``. NEVER emits
    ``GuidedOutcome(status="executed")`` without a verified HMAC approval.
    """
    if changeset.risk_tier != TIER_IRREVERSIBLE:
        raise WritebackRefused(
            f"negotiation award commit requires TIER_IRREVERSIBLE, got {changeset.risk_tier!r}"
        )
    if not changeset.changes or changeset.is_noop:
        raise WritebackRefused("cannot commit empty or no-op negotiation award changeset")
    eval_now = time.time() if now is None else now
    if approval is None:
        raise WritebackRefused(
            "TIER_IRREVERSIBLE negotiation award refused: valid HMAC Approval (ttl_seconds <= 120) required"
        )
    if approval.expires_at - eval_now > max_ttl_seconds:
        raise WritebackRefused(
            f"approval TTL ({approval.expires_at - eval_now:.1f}s) exceeds max {max_ttl_seconds:.0f}s"
        )
    result = apply(store, changeset, approval=approval, now=eval_now, ttl_policy=RISK_TIER_TTL_POLICY)
    outcome = as_executed(
        summary=(
            f"Procurement award changeset {changeset.idempotency_key} applied "
            f"(approved_by={approval.approved_by}, idempotent_skip={result.idempotent_skip})."
        ),
        confidence=1.0,
        residuals=[
            Residual(
                description="Verify supplier acknowledgement of issued purchase order / contract addendum.",
                owner=OWNER_HUMAN,
                risk_if_skipped="Unacknowledged PO may cause unflagged lead-time slippage.",
            )
        ],
    )
    assert verify_guided(outcome) == []
    return result, outcome
