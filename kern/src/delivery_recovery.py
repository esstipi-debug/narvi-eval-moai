"""Bounded Delivery Recovery Resolver (Order-to-Delivery exception seam).

Composes three existing Kern deterministic engines without opening a generic CRM:
1. ``src.atp_allocation.quote_atp_order`` — ring-fences Tier-1 contracts and computes
   immediate available stock, shortage, and BOM Cumulative Lead Time (CLT).
2. ``src.fulfillment_milestones.scan_chain`` — optionally inspects fulfillment hops for
   sequence violations or uninstrumented late deliveries.
3. ``src.cost_to_serve.cost_to_serve`` — scores three deterministic recovery options
   (``wait``, ``partial_ship``, ``expedite``) under an explicit net-margin floor.

Every recovery recommendation is gated under shared ``nosilo_core.autonomy`` Tier T2
(human approval required) and, when a shortage/delay or milestone violation impacts an
invoiced order, emits a float-free ``event-envelope/1`` ``collections.dispute_pause``
alert directly consumable by ``collections-service`` without cross-repo imports.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from nosilo_core import autonomy as core_autonomy
from nosilo_core import writeback
from nosilo_core.sobre import a_utc, sellar_flujo
from src.atp_allocation import AtpQuote, BomGraph, Tier1Contract, quote_atp_order
from src.connectors.milestones import MilestoneEvent
from src.cost_to_serve import SegmentActivity, ServiceCostRates, cost_to_serve
from src.fulfillment_milestones import ChainScan, scan_chain


@dataclass(frozen=True)
class DeliveryRecoveryCase:
    order_id: str
    customer_id: str
    sku: str
    requested_units: int
    requested_lead_time_days: int
    unit_price_minor: int
    unit_cogs_minor: int
    base_freight_minor: int
    partial_extra_freight_minor: int
    expedite_freight_minor: int
    late_penalty_minor: int
    min_net_margin_bps: int
    service_rates: ServiceCostRates
    bom: BomGraph
    inventory_on_hand: Mapping[str, float]
    tier1_contracts: Sequence[Tier1Contract] = ()
    invoice_id: str | None = None
    milestone_events: Sequence[MilestoneEvent] = ()
    promised_by_order: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.order_id.strip():
            raise ValueError("order_id must be non-empty")
        if self.requested_units <= 0:
            raise ValueError("requested_units must be > 0")
        if self.unit_price_minor <= 0:
            raise ValueError("unit_price_minor must be > 0")


@dataclass(frozen=True)
class RecoveryOptionResult:
    action: str  # "wait" | "partial_ship" | "expedite"
    shipped_now_units: int
    backordered_units: int
    revenue_minor: int
    total_cost_minor: int
    net_to_serve_minor: int
    net_margin_bps: int
    margin_ceiling_breached: bool
    feasible: bool
    rationale: str

    def to_payload(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "shipped_now_units": self.shipped_now_units,
            "backordered_units": self.backordered_units,
            "revenue_minor": self.revenue_minor,
            "total_cost_minor": self.total_cost_minor,
            "net_to_serve_minor": self.net_to_serve_minor,
            "net_margin_bps": self.net_margin_bps,
            "margin_ceiling_breached": self.margin_ceiling_breached,
            "feasible": self.feasible,
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class DeliveryRecoveryPlan:
    order_id: str
    invoice_id: str | None
    customer_id: str
    sku: str
    atp_quote: AtpQuote
    chain_scan: ChainScan | None
    options: tuple[RecoveryOptionResult, ...]
    recommended_action: str
    recommended_net_to_serve_minor: int
    recommended_net_margin_bps: int
    collections_pause_required: bool
    dispute_reason_code: str
    autonomy_decision: core_autonomy.AutonomyDecision


def _score_option(
    *,
    action: str,
    case: DeliveryRecoveryCase,
    shipped_now: int,
    backordered: int,
    orders_count: int,
    outbound_freight_minor: int,
    penalty_minor: int,
    feasible_physically: bool,
    rationale: str,
) -> RecoveryOptionResult:
    revenue_minor = case.requested_units * case.unit_price_minor
    cogs_minor = case.requested_units * case.unit_cogs_minor
    cts = cost_to_serve(
        SegmentActivity(
            segment=f"{case.order_id}:{action}",
            revenue=float(revenue_minor),
            units=float(case.requested_units),
            orders=float(orders_count),
            cogs=float(cogs_minor),
            outbound_freight=float(outbound_freight_minor),
            overhead=float(penalty_minor),
        ),
        case.service_rates,
    )
    total_cost_minor = int(round(cts.total_cost_to_serve))
    net_minor = revenue_minor - total_cost_minor
    margin_bps = (net_minor * 10_000) // revenue_minor if revenue_minor > 0 else 0
    margin_breached = margin_bps < case.min_net_margin_bps
    feasible = feasible_physically and not margin_breached
    return RecoveryOptionResult(
        action=action,
        shipped_now_units=shipped_now,
        backordered_units=backordered,
        revenue_minor=revenue_minor,
        total_cost_minor=total_cost_minor,
        net_to_serve_minor=net_minor,
        net_margin_bps=margin_bps,
        margin_ceiling_breached=margin_breached,
        feasible=feasible,
        rationale=rationale,
    )


def resolve_delivery_recovery(case: DeliveryRecoveryCase) -> DeliveryRecoveryPlan:
    """Resolve wait vs. partial_ship vs. expedite under margin floor & T2 autonomy."""
    quote = quote_atp_order(
        bom=case.bom,
        sku=case.sku,
        requested_units=float(case.requested_units),
        requested_lead_time_days=case.requested_lead_time_days,
        inventory_on_hand=dict(case.inventory_on_hand),
        tier1_contracts=list(case.tier1_contracts),
    )

    chain: ChainScan | None = None
    has_milestone_issue = False
    if case.milestone_events:
        chain = scan_chain(case.milestone_events, promised=case.promised_by_order)
        has_milestone_issue = bool(chain.sequence_violations) or bool(chain.uninstrumented_late)

    immediate_units = int(quote.immediate_available_units)
    shortage_units = int(quote.shortage_units)
    is_delayed = (shortage_units > 0 and not quote.is_fulfilled_within_requested_time) or has_milestone_issue

    # 1. WAIT: ship full order once CLT clears (incurs full late penalty if delayed).
    wait_penalty = case.late_penalty_minor if is_delayed else 0
    opt_wait = _score_option(
        action="wait",
        case=case,
        shipped_now=case.requested_units if shortage_units == 0 else 0,
        backordered=shortage_units,
        orders_count=1,
        outbound_freight_minor=case.base_freight_minor,
        penalty_minor=wait_penalty,
        feasible_physically=True,
        rationale="Ship complete after replenishment lead time clears.",
    )

    # 2. PARTIAL SHIP: ship immediate stock now + backorder shortage (2 shipments, proportional penalty).
    can_partial = immediate_units > 0 and shortage_units > 0
    partial_penalty = (
        (case.late_penalty_minor * shortage_units) // case.requested_units if is_delayed and can_partial else wait_penalty
    )
    opt_partial = _score_option(
        action="partial_ship",
        case=case,
        shipped_now=immediate_units,
        backordered=shortage_units,
        orders_count=2 if can_partial else 1,
        outbound_freight_minor=case.base_freight_minor + (case.partial_extra_freight_minor if can_partial else 0),
        penalty_minor=partial_penalty,
        feasible_physically=can_partial,
        rationale="Split shipment: release available units immediately and backorder shortage.",
    )

    # 3. EXPEDITE: pay expedite freight to clear delay (zero late penalty), gated by margin floor.
    opt_expedite = _score_option(
        action="expedite",
        case=case,
        shipped_now=case.requested_units,
        backordered=0,
        orders_count=1,
        outbound_freight_minor=case.expedite_freight_minor,
        penalty_minor=0,
        feasible_physically=True,
        rationale="Expedite fulfillment to preserve delivery promise within net-margin floor.",
    )

    options = (opt_wait, opt_partial, opt_expedite)
    feasible_options = [o for o in options if o.feasible]
    best = (
        max(feasible_options, key=lambda o: o.net_to_serve_minor)
        if feasible_options
        else max(options, key=lambda o: o.net_to_serve_minor)
    )

    collections_pause = bool(case.invoice_id) and (shortage_units > 0 or is_delayed or has_milestone_issue)
    if has_milestone_issue:
        reason_code = "milestone_sequence_or_late_delivery"
    elif shortage_units > 0:
        reason_code = "incomplete_delivery_shortage"
    elif is_delayed:
        reason_code = "delivery_delayed_past_promise"
    else:
        reason_code = "on_time_complete"

    decision = core_autonomy.enforce_tier_policy(
        core_autonomy.TIER_T2,
        risk_tier=writeback.TIER_REVERSIBLE,
        summary=(
            f"Delivery recovery for {case.order_id} ({case.sku}): recommend {best.action} "
            f"(net margin {best.net_margin_bps}bps, shortage {shortage_units}u)."
        ),
        action_label=f"delivery_recovery:{best.action}",
        target=f"order:{case.order_id}",
        record_id=f"rec-{case.order_id}",
        payload={
            "order_id": case.order_id,
            "recommended_action": best.action,
            "net_margin_bps": best.net_margin_bps,
            "collections_pause_required": collections_pause,
        },
    )

    return DeliveryRecoveryPlan(
        order_id=case.order_id,
        invoice_id=case.invoice_id,
        customer_id=case.customer_id,
        sku=case.sku,
        atp_quote=quote,
        chain_scan=chain,
        options=options,
        recommended_action=best.action,
        recommended_net_to_serve_minor=best.net_to_serve_minor,
        recommended_net_margin_bps=best.net_margin_bps,
        collections_pause_required=collections_pause,
        dispute_reason_code=reason_code,
        autonomy_decision=decision,
    )


def _slug(value: str, fallback: str = "order") -> str:
    cleaned = "".join(c if c.isascii() and (c.isalnum() or c == "-") else "-" for c in value.strip().lower())
    cleaned = "-".join(part for part in cleaned.split("-") if part)
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"{fallback}-{cleaned}" if cleaned else fallback
    if len(cleaned) < 2:
        cleaned = f"{cleaned}-0"
    return cleaned[:40]


def delivery_recovery_to_event_envelopes(
    plan: DeliveryRecoveryPlan,
    *,
    producer: str = "kern",
    stream: str = "delivery-recovery",
    occurred_at: str | None = None,
) -> list[dict[str, Any]]:
    """Emit T2 recovery proposal + optional collections-service ``collections.dispute_pause`` alert."""
    ts = occurred_at or a_utc(datetime.now(timezone.utc))
    prod_slug = _slug(producer, "kern")
    stream_slug = _slug(stream, "delivery-recovery")
    shortage_units = int(plan.atp_quote.shortage_units)

    events: list[dict[str, Any]] = [
        {
            "producer": prod_slug,
            "stream": stream_slug,
            "event_id": f"recovery:{plan.order_id}",
            "event_type": "delivery.recovery.proposal",
            "kind": "proposal",
            "actor": {"type": "system", "role": "delivery-recovery", "seal": None},
            "objects": [
                {"type": "order", "id": plan.order_id},
                {"type": "sku", "id": plan.sku},
            ],
            "summary": (
                f"T2 delivery recovery for {plan.order_id}: {plan.recommended_action} "
                f"(margin {plan.recommended_net_margin_bps}bps, shortage {shortage_units}u)."
            )[:280],
            "occurred_at": ts,
            "recorded_at": ts,
            "signature_ref": None,
            "payload": {
                "order_id": plan.order_id,
                "invoice_id": plan.invoice_id,
                "customer_id": plan.customer_id,
                "sku": plan.sku,
                "shortage_units": shortage_units,
                "immediate_available_units": int(plan.atp_quote.immediate_available_units),
                "tier1_reserved_units": int(plan.atp_quote.tier1_reserved_units),
                "recommended_action": plan.recommended_action,
                "recommended_net_to_serve_minor": plan.recommended_net_to_serve_minor,
                "recommended_net_margin_bps": plan.recommended_net_margin_bps,
                "autonomy_tier": plan.autonomy_decision.tier,
                "requires_human_signature": plan.autonomy_decision.requires_human_signature,
                "options": [o.to_payload() for o in plan.options],
            },
        }
    ]

    if plan.collections_pause_required and plan.invoice_id:
        events.append(
            {
                "producer": prod_slug,
                "stream": stream_slug,
                "event_id": f"dispute-pause:{plan.invoice_id}",
                "event_type": "collections.dispute_pause",
                "kind": "alert",
                "actor": {"type": "system", "role": "delivery-recovery", "seal": None},
                "objects": [
                    {"type": "order", "id": plan.order_id},
                    {"type": "invoice", "id": plan.invoice_id},
                    {"type": "customer", "id": plan.customer_id},
                ],
                "summary": (
                    f"Pause collections on invoice {plan.invoice_id} (order {plan.order_id}): "
                    f"{plan.dispute_reason_code}, shortage {shortage_units}u."
                )[:280],
                "occurred_at": ts,
                "recorded_at": ts,
                "signature_ref": None,
                "payload": {
                    "pause_collections": True,
                    "target_consumer": "collections-service",
                    "order_id": plan.order_id,
                    "invoice_id": plan.invoice_id,
                    "customer_id": plan.customer_id,
                    "reason_code": plan.dispute_reason_code,
                    "shortage_units": shortage_units,
                    "recommended_action": plan.recommended_action,
                    "recommended_net_margin_bps": plan.recommended_net_margin_bps,
                },
            }
        )

    return sellar_flujo(events)
