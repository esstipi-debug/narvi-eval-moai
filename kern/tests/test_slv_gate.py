"""Tests for src/slv_gate.py (censoring filter & Stock Lifetime Value gate)."""

from __future__ import annotations

import pandas as pd
import pytest

from src.elasticity_batch import estimate_portfolio_elasticities
from src.price_optimizer import STATUS_NEEDS_DATA, optimize_sku_price
from src.slv_gate import (
    compute_effective_horizon_days,
    evaluate_slv_gate,
    filter_censored_price_points,
)


def test_healthy_sku_blocked_by_opportunity_cost():
    res = evaluate_slv_gate(
        sku="HEALTHY-1",
        on_hand=60.0,
        daily_bau_demand=1.0,
        current_price=100.0,
        promo_price=70.0,
        unit_cost=40.0,
        fulfillment_cost_per_unit=5.0,
        annual_holding_rate=0.0,
        elasticity=-1.5,
        promo_window_days=14.0,
        season_horizon_days=90.0,
    )
    assert res.slv_bau_usd == pytest.approx(5700.0)
    assert res.slv_promo_usd == pytest.approx(4982.86, abs=0.5)
    assert res.slv_delta_usd < 0.0
    assert res.opportunity_cost_ratio is not None and res.opportunity_cost_ratio > 0.0
    assert res.passed is False


def test_perishable_sku_approved_by_slv_gate():
    res = evaluate_slv_gate(
        sku="PERISH-1",
        on_hand=100.0,
        daily_bau_demand=2.0,
        current_price=40.0,
        promo_price=28.0,
        unit_cost=20.0,
        fulfillment_cost_per_unit=0.0,
        annual_holding_rate=0.0,
        disposal_cost_per_unit=2.0,
        elasticity=-2.5,
        promo_window_days=10.0,
        shelf_life_days=10.0,
    )
    assert res.slv_bau_usd == pytest.approx(640.0)
    assert res.slv_promo_usd == pytest.approx(1263.55, abs=0.5)
    assert res.slv_delta_usd > 0.0
    assert res.expected_terminal_units_bau > res.expected_terminal_units_promo
    assert res.passed is True


def test_effective_horizon_picks_tightest_constraint():
    h_shelf = compute_effective_horizon_days(
        season_horizon_days=90.0,
        shelf_life_days=30.0,
        channel_gating_pct=0.33,
        transit_lead_time_days=5.0,
    )
    assert h_shelf == pytest.approx(15.1, abs=0.2)

    h_end = compute_effective_horizon_days(
        season_horizon_days=90.0,
        shelf_life_days=30.0,
        channel_gating_pct=0.33,
        transit_lead_time_days=5.0,
        days_to_end_date=10.0,
    )
    assert h_end == pytest.approx(10.0)


def test_censored_price_filter_drops_stockouts_and_triggers_needs_data():
    filtered = filter_censored_price_points(
        prices=[20.0, 22.0, 24.0, 20.0, 28.0, 30.0],
        quantities=[30.0, 26.0, 22.0, 28.0, 16.0, 12.0],
        on_hand_end=[10.0, 0.0, 0.0, 8.0, -1.0, 0.0],
    )
    assert filtered.n_total == 6
    assert filtered.n_censored_excluded == 4
    assert filtered.prices == (20.0, 20.0)
    assert filtered.quantities == (30.0, 28.0)
    assert filtered.clean_fraction == pytest.approx(2.0 / 6.0)

    df = pd.DataFrame({
        "product_id": ["SKU-CENS", "SKU-CENS"],
        "price": list(filtered.prices),
        "quantity": list(filtered.quantities),
        "category": ["cat_A", "cat_A"],
    })
    fits = estimate_portfolio_elasticities(df, category_col="category")
    opt = optimize_sku_price(fits["SKU-CENS"], landed_cost=10.0, current_price=20.0)
    assert opt.status == STATUS_NEEDS_DATA
    assert opt.proposed_price is None

    with pytest.raises(ValueError, match="equal length"):
        filter_censored_price_points([10.0], [5.0, 6.0], [1.0])


def test_dead_stock_mandatory_override():
    res_salvage = evaluate_slv_gate(
        sku="DEAD-1",
        on_hand=50.0,
        daily_bau_demand=0.0,
        current_price=30.0,
        promo_price=5.0,
        unit_cost=15.0,
        disposal_cost_per_unit=1.0,
        promo_window_days=14.0,
        promo_daily_demand=4.0,
        is_dead_stock=True,
    )
    assert res_salvage.mandatory_override is True
    assert res_salvage.passed is True
    assert res_salvage.slv_delta_usd > 0.0

    res_zero = evaluate_slv_gate(
        sku="DEAD-ZERO",
        on_hand=50.0,
        daily_bau_demand=0.0,
        current_price=30.0,
        promo_price=5.0,
        unit_cost=15.0,
        disposal_cost_per_unit=1.0,
        promo_window_days=14.0,
        is_dead_stock=True,
    )
    assert res_zero.mandatory_override is True
    assert res_zero.passed is True
    assert res_zero.slv_delta_usd == 0.0
