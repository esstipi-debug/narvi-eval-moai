"""Tests for src/pre_commercial.py (ranking, exclusions, ledger, and 8 QA invariants)."""

from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path

from src.commercial_ledger import CommercialLedger, OverrideTransaction, reconcile_with_cost_to_serve
from src.cost_to_serve import SegmentActivity, ServiceCostRates
from src.pre_commercial import (
    CommercialPlay,
    assemble_playbook,
    pre_commercial_passed,
    verify_pre_commercial,
)
from src.price_optimizer import IDENTIFICATION_CAVEAT


def _play(**overrides) -> CommercialPlay:
    base = dict(
        play_id="",
        rank=0,
        bucket="offensive_oos_attack",
        product_id="SKU-1",
        segment_or_channel="Retail",
        recommended_action="Attack rival OOS window.",
        current_price=50.0,
        proposed_price=None,
        proposed_price_low=None,
        proposed_price_high=None,
        discount_pct=None,
        unlockable_net_margin_usd=500.0,
        recoverable_cash_usd=200.0,
        slv_bau_usd=None,
        slv_promo_usd=None,
        slv_delta_usd=None,
        days_of_cover=25.0,
        on_order_before_window=10.0,
        top_complement_sku=None,
        complement_lift=None,
        complement_stock_risk=False,
        top_substitute_sku=None,
        cannibalization_flag=False,
        compliance_status="not_applicable",
        competitor_signal="competitor_oos",
        elasticity_status="needs_data",
        n_censored_excluded=0,
        identification_caveat="",
        override_surcharge_usd=0.0,
        requires_human_signoff=False,
        evidence_trail="rival OOS",
    )
    base.update(overrides)
    return CommercialPlay(**base)


def test_assemble_playbook_ranks_opportunity_first_and_filters_blocks():
    p_low = _play(product_id="SKU-OOS", unlockable_net_margin_usd=600.0)
    p_high = _play(
        bucket="price_headroom_raise",
        product_id="SKU-HEAD",
        proposed_price=58.0,
        unlockable_net_margin_usd=1200.0,
        elasticity_status="ok",
        identification_caveat=IDENTIFICATION_CAVEAT,
        requires_human_signoff=True,
    )
    p_blocked = _play(
        bucket="perishable_salvage_push",
        product_id="SKU-OMNIBUS",
        proposed_price=28.0,
        compliance_status="hard_blocked",
        evidence_trail="EU Omnibus 30d mismatch",
    )
    p_slv_bad = _play(
        bucket="slv_clearance_push",
        product_id="SKU-SLV-BAD",
        proposed_price=30.0,
        slv_bau_usd=1000.0,
        slv_promo_usd=950.0,
        slv_delta_usd=-50.0,
    )

    ledger = CommercialLedger()
    ledger.record_override(OverrideTransaction(
        transaction_id="TX-1",
        timestamp_iso="2026-11-10T00:00:00Z",
        sku="SKU-L",
        units=5.0,
        requester_cost_center="Retail",
        operational_credit_center="LOGISTICS_FREIGHT_EXPEDITE",
        standard_freight_cost=10.0,
        expedited_freight_cost=25.0,
    ))
    rec = reconcile_with_cost_to_serve(
        SegmentActivity(segment="Retail", revenue=5000.0, units=100.0, orders=20.0, cogs=2500.0, outbound_freight=100.0),
        ServiceCostRates(cost_per_order=2.0, cost_per_unit_shipped=0.5),
        ledger,
        "Retail",
    )

    report = assemble_playbook(
        cycle_id="cycle-test",
        as_of="2026-11-10",
        market="eu",
        input_sku_universe=["SKU-OOS", "SKU-HEAD", "SKU-OMNIBUS", "SKU-SLV-BAD", "IDLE-SKU"],
        candidate_plays=[p_low, p_high, p_blocked, p_slv_bad],
        reconciled_segments=[rec],
        ledger=ledger,
    )
    assert [p.product_id for p in report.plays] == ["SKU-HEAD", "SKU-OOS"]
    assert [p.rank for p in report.plays] == [1, 2]
    excl_reasons = {e.product_id: e.exclusion_reason for e in report.excluded}
    assert "compliance_hard_blocked" in excl_reasons["SKU-OMNIBUS"]
    assert "slv_gate_blocked" in excl_reasons["SKU-SLV-BAD"]
    assert excl_reasons["IDLE-SKU"] == "no_actionable_commercial_trigger"
    assert report.ledger_balanced is True
    assert verify_pre_commercial(report) == []
    assert pre_commercial_passed(report) is True


def test_verify_catches_all_blocking_qa_invariants():
    valid = assemble_playbook(
        cycle_id="c1",
        as_of="2026-11-10",
        market="eu",
        input_sku_universe=["SKU-1"],
        candidate_plays=[_play(product_id="SKU-1")],
    )
    assert verify_pre_commercial(valid) == []

    assert any("unbalanced" in m for m in verify_pre_commercial(replace(valid, ledger_balanced=False)))
    assert any("non-finite" in m for m in verify_pre_commercial(replace(valid, total_unlockable_net_margin_usd=float("nan"))))
    assert any("silent SKU drops" in m for m in verify_pre_commercial(replace(valid, input_sku_universe=("SKU-1", "DROPPED"))))

    bad_seg = reconcile_with_cost_to_serve(
        SegmentActivity(segment="Retail", revenue=1000.0, units=10.0, orders=2.0, cogs=500.0),
        ServiceCostRates(),
        CommercialLedger(),
        "Retail",
    )
    bad_seg = replace(bad_seg, is_margin_conserved=False, reconciliation_error=12.0)
    assert any("margin conservation broken" in m for m in verify_pre_commercial(replace(valid, reconciled_segments=(bad_seg,))))

    p0 = valid.plays[0]
    cases = [
        (replace(p0, compliance_status="hard_blocked"), "hard_blocked"),
        (replace(p0, bucket="price_headroom_raise", elasticity_status="needs_data", proposed_price=60.0), "fabricated proposed_price"),
        (replace(p0, elasticity_status="ok", proposed_price=60.0, identification_caveat=""), "identification_caveat"),
        (replace(p0, bucket="slv_clearance_push", slv_delta_usd=0.0), "slv_delta_usd"),
        (replace(p0, bucket="meli_presale_draft", requires_human_signoff=False), "human signoff"),
    ]
    for bad_play, expected_substr in cases:
        issues = verify_pre_commercial(replace(valid, plays=(bad_play,)))
        assert any(expected_substr in msg for msg in issues), (expected_substr, issues)


def test_pre_commercial_file_and_function_ceilings():
    root = Path(__file__).resolve().parents[1]
    targets = (
        "src/slv_gate.py",
        "src/basket_screen.py",
        "src/pre_commercial.py",
        "src/simworld/commercial_world.py",
        "src/simworld/commercial_scorer.py",
        "jobs/pre_commercial_inputs.py",
        "jobs/pre_commercial_plays.py",
        "jobs/pre_commercial_job.py",
        "scm_agent/pre_commercial_gate.py",
        "examples/run_pre_commercial.py",
        "src/client_profile.py",
    )
    for rel in targets:
        src_text = (root / rel).read_text(encoding="utf-8")
        lines = len(src_text.splitlines())
        assert lines <= 800, f"{rel}: {lines} lines > 800"
        tree = ast.parse(src_text)
        long_fns = {
            node.name: node.end_lineno - node.lineno + 1
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and (node.end_lineno - node.lineno + 1) > 50
        }
        assert long_fns == {}, f"{rel}: functions over 50 lines: {long_fns}"
