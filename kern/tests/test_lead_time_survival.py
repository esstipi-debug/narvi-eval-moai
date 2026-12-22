"""Tests for Candidate #1 v3: heavy-tail KM survival, L_eff, and lost-sales control."""

from __future__ import annotations

import numpy as np
import pytest

from src.lead_time_survival import (
    PipelineLot,
    PurchaseOrderObservation,
    damped_crossover_order,
    estimate_survival_lead_time,
    kaplan_meier_pmf,
)


def test_kaplan_meier_corrects_right_censored_downward_bias() -> None:
    obs = [2] * 10 + [6, 6, 7, 7, 8, 8, 9, 9, 10, 10]
    ev = [1] * 10 + [0] * 10
    pmf = kaplan_meier_pmf(obs, ev, max_lead_time=10)
    assert pytest.approx(float(pmf.sum()), abs=1e-12) == 1.0
    km_mean = float(np.dot(np.arange(len(pmf), dtype=float), pmf))
    assert km_mean > 5.5


def test_fail_closed_activation_gate_under_stable_no_crossover_regime() -> None:
    orders = [PurchaseOrderObservation(placed_period=t, delivered_period=t + 2) for t in range(30)]
    surv = estimate_survival_lead_time(orders, current_period=40)
    assert not surv.active
    assert surv.open_po_frac == 0.0
    assert surv.empirical_crossover_rate == 0.0

    dec = damped_crossover_order(
        on_hand=10.0,
        pipeline_orders=[PipelineLot(placed_period=39, qty=5.0)],
        current_period=40,
        demand_mean=10.0,
        demand_std=2.0,
        critical_ratio=0.90,
        survival=surv,
    )
    assert not dec.used_survival_policy
    assert dec.kappa == 1.0 and dec.chi == 0.0


def test_heavy_tail_zombie_guard_preserves_tail_but_drops_true_zombies() -> None:
    # 18 closed orders with LT=2 and 2 heavy-tail orders with LT=10 -> median=2, p95=10, cap=17.5.
    closed = [PurchaseOrderObservation(placed_period=t, delivered_period=t + 2) for t in range(18)]
    closed.append(PurchaseOrderObservation(placed_period=18, delivered_period=28))
    closed.append(PurchaseOrderObservation(placed_period=19, delivered_period=29))
    explicit_cancel = PurchaseOrderObservation(placed_period=2, delivered_period=None, status="canceled")
    legit_tail_open = PurchaseOrderObservation(placed_period=38, delivered_period=None)  # age=12 <= 17.5 (kept!)
    true_zombie = PurchaseOrderObservation(placed_period=10, delivered_period=None)  # age=40 > 17.5 (dropped!)

    surv = estimate_survival_lead_time(
        closed + [explicit_cancel, legit_tail_open, true_zombie],
        current_period=50,
    )
    assert surv.n_zombie_dropped == 1
    assert surv.n_open == 1
    assert surv.n_closed == 20


def test_crossover_activates_and_autocorrelation_dampens_overtaking() -> None:
    orders_iid = [PurchaseOrderObservation(placed_period=t, delivered_period=t + lt) for t, lt in enumerate([2, 10] * 20)]
    orders_pers = [PurchaseOrderObservation(placed_period=t, delivered_period=t + lt) for t, lt in enumerate([2] * 20 + [10] * 20)]

    s_iid = estimate_survival_lead_time(orders_iid, current_period=60)
    s_pers = estimate_survival_lead_time(orders_pers, current_period=60)
    assert s_iid.active and s_iid.eff_std < s_iid.closed_std
    assert s_pers.autocorr_r1 > 0.80 and s_pers.kappa > s_iid.kappa


def test_s1_strict_online_causality_under_future_mutation() -> None:
    base = [PurchaseOrderObservation(placed_period=t, delivered_period=t + 3) for t in range(20)]
    future_a = base + [
        PurchaseOrderObservation(placed_period=23, delivered_period=28),
        PurchaseOrderObservation(placed_period=30, delivered_period=33),
    ]
    future_b = base + [
        PurchaseOrderObservation(placed_period=23, delivered_period=99),
        PurchaseOrderObservation(placed_period=30, delivered_period=45),
    ]
    assert estimate_survival_lead_time(future_a, current_period=25) == estimate_survival_lead_time(
        future_b, current_period=25
    )


def test_s2_exact_scale_invariance_under_demand_unit_multiplier() -> None:
    orders = [PurchaseOrderObservation(placed_period=t, delivered_period=t + lt) for t, lt in enumerate([2, 8, 3, 9, 2, 7] * 8)]
    surv = estimate_survival_lead_time(orders, current_period=60)
    assert surv.active

    dec_1 = damped_crossover_order(
        on_hand=15.0,
        pipeline_orders=[PipelineLot(placed_period=55, qty=12.0), PipelineLot(placed_period=58, qty=7.5)],
        current_period=60,
        demand_mean=10.0,
        demand_std=3.2,
        critical_ratio=0.90,
        survival=surv,
    )
    scale = 1000.0
    dec_k = damped_crossover_order(
        on_hand=15.0 * scale,
        pipeline_orders=[PipelineLot(placed_period=55, qty=12.0 * scale), PipelineLot(placed_period=58, qty=7.5 * scale)],
        current_period=60,
        demand_mean=10.0 * scale,
        demand_std=3.2 * scale,
        critical_ratio=0.90,
        survival=surv,
    )
    assert abs(dec_k.order_qty / scale - dec_1.order_qty) < 1e-11
    assert abs(dec_k.base_stock_effective / scale - dec_1.base_stock_effective) < 1e-11


def test_regime_guard_validation_and_edge_branches() -> None:
    orders = [PurchaseOrderObservation(placed_period=t, delivered_period=t + lt) for t, lt in enumerate([6, 12] * 15)]
    surv = estimate_survival_lead_time(orders, current_period=45)
    with pytest.raises(ValueError, match="unsupported regime"):
        damped_crossover_order(0.0, [], 45, 20.0, 4.0, 0.90, surv, regime="backlogging")

    assert damped_crossover_order(0.0, [], 45, 20.0, 4.0, 0.95, surv, remaining_periods=surv.eff_mean).order_qty == 0.0
    assert damped_crossover_order(0.0, [], 45, 20.0, 4.0, 0.95, surv, remaining_periods=surv.eff_mean + 2.0).order_qty > 0.0
    assert damped_crossover_order(0.0, [], 45, 0.0, 0.0, 0.90, surv).order_qty == 0.0

    # Empty / all-open orders fail closed cleanly without dividing by zero.
    empty_s = estimate_survival_lead_time([PurchaseOrderObservation(placed_period=None), PurchaseOrderObservation(10.0, 8.0)], current_period=5.0)
    assert not empty_s.active and empty_s.n_closed == 0
    fb_stop = damped_crossover_order(0.0, [], 5.0, 10.0, 2.0, 0.90, empty_s, remaining_periods=0.5)
    assert fb_stop.order_qty == 0.0
    fb_open = damped_crossover_order(0.0, [], 5.0, 10.0, 2.0, 0.90, empty_s, remaining_periods=5.0)
    assert fb_open.order_qty > 0.0

    with pytest.raises(ValueError, match="max_lead_time"):
        kaplan_meier_pmf([1], [1], 0)
    with pytest.raises(ValueError, match="identical shape"):
        kaplan_meier_pmf([1, 2], [1], 2)
    assert float(kaplan_meier_pmf([], [], 4)[2]) == 1.0
    with pytest.raises(ValueError, match="window and min_closed"):
        estimate_survival_lead_time([], 1.0, window=0)
    with pytest.raises(ValueError, match="current_period must be finite"):
        estimate_survival_lead_time([], float("nan"))
    with pytest.raises(ValueError, match="demand_mean"):
        damped_crossover_order(0.0, [], 5.0, -1.0, 0.0, 0.9, surv)
    with pytest.raises(ValueError, match="critical_ratio"):
        damped_crossover_order(0.0, [], 5.0, 1.0, 0.0, 1.0, surv)
