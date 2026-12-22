"""TDD tests for Slice 4: Bounded Delivery Recovery Resolver + collections dispute-pause signal."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

from nosilo_core import autonomy as core_autonomy
from nosilo_core.sobre import escribir_jsonl
from src.atp_allocation import BomGraph, Tier1Contract
from src.cost_to_serve import ServiceCostRates
from src.delivery_recovery import (
    DeliveryRecoveryCase,
    delivery_recovery_to_event_envelopes,
    resolve_delivery_recovery,
)


def _load_mellon_envelope_validator():
    env_override = os.environ.get("NARVI_MELLON_CONTRACT_PATH", "").strip()
    ref = (
        Path(env_override)
        if env_override
        else Path(__file__).resolve().parents[2] / "contracts" / "event-envelope" / "envelope.py"
    )
    if not ref.is_file():
        pytest.skip("Reference envelope.py not found on disk")
    spec = importlib.util.spec_from_file_location("mellon_envelope_ref_s4", ref)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _bom_single_sku(sku: str = "SKU-A", lead_time_days: int = 7) -> BomGraph:
    g = BomGraph()
    g.add_item(sku, lead_time_days=lead_time_days)
    return g


def test_delivery_recovery_ranks_wait_partial_expedite_under_t2_and_emits_dispute_pause(tmp_path: Path) -> None:
    case = DeliveryRecoveryCase(
        order_id="ORD-500",
        invoice_id="INV-9001",
        customer_id="CUST-RUT-76123456",
        sku="SKU-A",
        requested_units=100,
        requested_lead_time_days=2,
        unit_price_minor=10_000,          # Revenue = 1,000,000
        unit_cogs_minor=6_000,            # COGS = 600,000
        base_freight_minor=30_000,
        partial_extra_freight_minor=25_000,
        expedite_freight_minor=90_000,    # Net with expedite = 1,000,000 - 600,000 - 90,000 - 20,000 = 290,000 (29% margin)
        late_penalty_minor=150_000,
        min_net_margin_bps=1500,          # 15% margin floor
        service_rates=ServiceCostRates(cost_per_order=100.0, cost_per_unit_shipped=1.0),
        bom=_bom_single_sku("SKU-A", lead_time_days=7),
        inventory_on_hand={"SKU-A": 60.0},
        tier1_contracts=[],
    )
    plan = resolve_delivery_recovery(case)
    assert plan.atp_quote.immediate_available_units == 60.0
    assert plan.atp_quote.shortage_units == 40.0
    assert len(plan.options) == 3
    assert {o.action for o in plan.options} == {"wait", "partial_ship", "expedite"}
    assert plan.autonomy_decision.tier == core_autonomy.TIER_T2
    assert plan.autonomy_decision.status == core_autonomy.STATUS_PENDING
    assert plan.autonomy_decision.requires_human_signature is True
    assert plan.recommended_action == "expedite"
    assert plan.collections_pause_required is True

    envelopes = delivery_recovery_to_event_envelopes(plan, occurred_at="2026-12-08T11:00:00Z")
    assert len(envelopes) == 2
    assert envelopes[0]["kind"] == "proposal"
    assert envelopes[0]["event_type"] == "delivery.recovery.proposal"
    assert envelopes[1]["kind"] == "alert"
    assert envelopes[1]["event_type"] == "collections.dispute_pause"
    assert envelopes[1]["payload"]["pause_collections"] is True
    assert envelopes[1]["payload"]["invoice_id"] == "INV-9001"

    out = tmp_path / "delivery_recovery.jsonl"
    escribir_jsonl(out, envelopes)
    mellon_env = _load_mellon_envelope_validator()
    assert mellon_env.verify_stream(mellon_env.read_jsonl(out)) == []


def test_delivery_recovery_blocks_expedite_when_margin_ceiling_breached() -> None:
    case = DeliveryRecoveryCase(
        order_id="ORD-501",
        invoice_id="INV-9002",
        customer_id="CUST-2",
        sku="SKU-A",
        requested_units=100,
        requested_lead_time_days=2,
        unit_price_minor=10_000,
        unit_cogs_minor=7_500,            # Tighter margin (25% gross)
        base_freight_minor=20_000,
        partial_extra_freight_minor=15_000,
        expedite_freight_minor=200_000,   # Crushes net margin to ~3% (< 12% floor!)
        late_penalty_minor=50_000,
        min_net_margin_bps=1200,
        service_rates=ServiceCostRates(cost_per_order=50.0, cost_per_unit_shipped=0.5),
        bom=_bom_single_sku("SKU-A", lead_time_days=6),
        inventory_on_hand={"SKU-A": 80.0},
        tier1_contracts=[Tier1Contract("VIP-1", "SKU-A", 20.0, 100.0, 20.0)],
    )
    plan = resolve_delivery_recovery(case)
    by_action = {o.action: o for o in plan.options}
    assert by_action["expedite"].margin_ceiling_breached is True
    assert by_action["expedite"].feasible is False
    assert plan.recommended_action in ("partial_ship", "wait")
    assert plan.atp_quote.tier1_reserved_units == 20.0


def test_delivery_recovery_no_dispute_pause_when_fully_available_and_on_time() -> None:
    case = DeliveryRecoveryCase(
        order_id="ORD-502",
        invoice_id="INV-9003",
        customer_id="CUST-3",
        sku="SKU-A",
        requested_units=50,
        requested_lead_time_days=5,
        unit_price_minor=10_000,
        unit_cogs_minor=6_000,
        base_freight_minor=10_000,
        partial_extra_freight_minor=10_000,
        expedite_freight_minor=40_000,
        late_penalty_minor=50_000,
        min_net_margin_bps=1000,
        service_rates=ServiceCostRates(),
        bom=_bom_single_sku("SKU-A", lead_time_days=3),
        inventory_on_hand={"SKU-A": 100.0},
        tier1_contracts=[],
    )
    plan = resolve_delivery_recovery(case)
    assert plan.collections_pause_required is False
    envelopes = delivery_recovery_to_event_envelopes(plan, occurred_at="2026-12-08T11:05:00Z")
    assert len(envelopes) == 1
    assert envelopes[0]["event_type"] == "delivery.recovery.proposal"
