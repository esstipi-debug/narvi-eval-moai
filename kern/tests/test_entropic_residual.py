"""Tests for src.entropic_residual: concentration invariants, anti-split T-3, and simworld smoke."""

from __future__ import annotations

import math
import random

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.entropic_residual import (
    classify_demand_spike,
    compute_buyer_concentration,
    detect_iterative_buyer_split,
    entropic_shrinkage_gain,
    entropic_temperature_for_spike,
    estimate_causal_lead_time,
    paced_replenishment_order,
    transport_demand_residual,
)
from src.forecasting import forecast_demand
from src.policies import continuous_review_sq, periodic_review_rs
from src.simworld.runners import WEEKS_PER_YEAR, apply_policy, naive_policy
from src.simworld.scorer import score_run
from src.simworld.world import advance, generate_world, initial_state


@given(
    qtys=st.lists(
        st.integers(min_value=1, max_value=100_000),
        min_size=1,
        max_size=40,
    )
)
@settings(max_examples=100, deadline=None)
def test_concentration_conservation_and_renyi_bounds(qtys: list[int]) -> None:
    buyer_map = {f"B-{i}": float(q) for i, q in enumerate(qtys)}
    res = compute_buyer_concentration(buyer_map)
    n = len(qtys)
    assert res.conservation_delta == 0.0
    assert res.n_buyers == n
    assert math.isclose(res.n_buyers * res.mean_per_buyer, res.total_qty, rel_tol=1e-12)
    assert (1.0 / n) - 1e-12 <= res.hhi <= 1.0 + 1e-12
    # Renyi order-2 (1/HHI) <= Shannon (exp(H)) <= n_buyers
    assert 1.0 - 1e-12 <= res.n_eff_hhi <= res.n_eff_entropy + 1e-9 <= float(n) + 1e-9
    assert 0.0 < res.top1_share <= 1.0
    assert res.top1_share - 1e-12 <= res.top3_share <= 1.0 + 1e-12
    if n == 1:
        assert math.isclose(res.shannon_entropy, 0.0, abs_tol=1e-12)
        assert math.isclose(res.n_eff_entropy, 1.0, rel_tol=1e-12)


@given(
    qtys=st.lists(
        st.floats(min_value=0.01, max_value=1e5, allow_nan=False, allow_infinity=False),
        min_size=2,
        max_size=25,
    ),
    perm_seed=st.integers(min_value=0, max_value=10_000),
)
@settings(max_examples=60, deadline=None)
def test_concentration_permutation_invariance(qtys: list[float], perm_seed: int) -> None:
    items = [(f"B-{i}", float(q)) for i, q in enumerate(qtys)]
    shuffled = list(items)
    random.Random(perm_seed).shuffle(shuffled)

    r1 = compute_buyer_concentration(dict(items))
    r2 = compute_buyer_concentration(dict(shuffled))
    assert math.isclose(r1.total_qty, r2.total_qty, rel_tol=1e-12)
    assert math.isclose(r1.hhi, r2.hhi, rel_tol=1e-12, abs_tol=1e-12)
    assert math.isclose(r1.shannon_entropy, r2.shannon_entropy, rel_tol=1e-12, abs_tol=1e-12)
    assert math.isclose(r1.n_eff_entropy, r2.n_eff_entropy, rel_tol=1e-12, abs_tol=1e-12)


@pytest.mark.parametrize(
    "bad_input",
    [
        {},
        {"B-1": 0.0},
        {"B-1": -1.0},
        {"B-1": 10.0, "B-2": -0.01},
        {"B-1": float("nan")},
        {"B-1": float("inf")},
        {"": 10.0},
        {"   ": 10.0},
    ],
)
def test_concentration_rejects_invalid_inputs(bad_input: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        compute_buyer_concentration(bad_input)


def test_concentration_expected_total_mismatch() -> None:
    res = compute_buyer_concentration({"B-1": 40.0, "B-2": 60.0}, expected_total=105.0)
    assert math.isclose(res.conservation_delta, 5.0, rel_tol=1e-12)
    with pytest.raises(ValueError):
        compute_buyer_concentration({"B-1": 10.0}, expected_total=-1.0)


def _single_step_guard(orders: list[dict], *, cap: float = 0.60) -> bool:
    by_wk: dict[int, list[dict]] = {}
    for o in orders:
        by_wk.setdefault(int(o["week"]), []).append(o)
    for wk_orders in by_wk.values():
        tot = sum(float(o["qty"]) for o in wk_orders)
        if tot <= 0:
            continue
        if max(float(o["qty"]) / tot for o in wk_orders) >= cap:
            return True
        by_buyer: dict[str, float] = {}
        for o in wk_orders:
            by_buyer[str(o["buyer_id"])] = by_buyer.get(str(o["buyer_id"]), 0.0) + float(o["qty"])
        if max(v / tot for v in by_buyer.values()) >= cap:
            return True
    return False


def test_t3_anti_split_battery_50_attacks_and_50_clean_controls() -> None:
    rng = np.random.default_rng(20261123)
    baseline = 20.0

    caught_1step = 0
    caught_cum = 0
    for ep in range(50):
        orders: list[dict] = []
        for wk in range(3):
            bg_buyers = rng.choice(20, size=7, replace=False)
            bg_qtys = rng.multinomial(20, np.ones(7) / 7.0)
            for idx_b, q_b in enumerate(bg_qtys):
                if q_b > 0:
                    orders.append({
                        "week": wk,
                        "order_id": f"BG-{ep}-{wk}-{idx_b}",
                        "buyer_id": f"REG-{int(bg_buyers[idx_b])}",
                        "qty": float(q_b),
                    })
            for k in range(2):
                orders.append({
                    "week": wk,
                    "order_id": f"ATK-{ep}-{wk}-{k}",
                    "buyer_id": "ADV-SPLIT",
                    "qty": 9.0,
                })

        if _single_step_guard(orders, cap=0.60):
            caught_1step += 1
        split_res = detect_iterative_buyer_split(orders, baseline, current_week=2, window_weeks=3)
        assert split_res.conservation_delta == 0.0
        if split_res.detected:
            caught_cum += 1

    assert caught_1step == 0
    assert caught_cum == 50

    false_positives = 0
    for ep in range(50):
        orders_clean: list[dict] = []
        for wk in range(3):
            tot_wk = max(10, int(round(baseline + rng.normal(0.0, 2.5))))
            n_b = int(rng.integers(7, 11))
            bg_buyers = rng.choice(20, size=n_b, replace=False)
            bg_qtys = rng.multinomial(tot_wk, np.ones(n_b) / float(n_b))
            for idx_b, q_b in enumerate(bg_qtys):
                if q_b > 0:
                    orders_clean.append({
                        "week": wk,
                        "order_id": f"CLN-{ep}-{wk}-{idx_b}",
                        "buyer_id": f"REG-{int(bg_buyers[idx_b])}",
                        "qty": float(q_b),
                    })
        split_res = detect_iterative_buyer_split(orders_clean, baseline, current_week=2, window_weeks=3)
        assert split_res.conservation_delta == 0.0
        if split_res.detected:
            false_positives += 1

    assert false_positives == 0


def test_detect_split_edge_cases_and_validation() -> None:
    assert detect_iterative_buyer_split([], 10.0).detected is False
    assert detect_iterative_buyer_split(
        [{"week": 0, "order_id": "o1", "buyer_id": "A", "qty": 0.0}], 10.0
    ).detected is False
    assert detect_iterative_buyer_split(
        [{"week": 0, "order_id": "o1", "buyer_id": "A", "qty": 50.0}], 10.0, current_week=10, window_weeks=3
    ).detected is False

    # Duplicate order_id lines are aggregated onto the same order
    dup = [
        {"week": 2, "order_id": "same-ord", "buyer_id": "A", "qty": 30.0},
        {"week": 2, "order_id": "same-ord", "buyer_id": "A", "qty": 30.0},
        {"week": 2, "order_id": "bg", "buyer_id": "B", "qty": 10.0},
    ]
    res_dup = detect_iterative_buyer_split(dup, 10.0, current_week=2)
    assert res_dup.detected is False

    # Buyer exceeding single_step_cap is skipped by split detector (caught by single-step concentration)
    single_big = [
        {"week": 1, "order_id": "o1", "buyer_id": "A", "qty": 90.0},
        {"week": 1, "order_id": "o2", "buyer_id": "B", "qty": 10.0},
        {"week": 2, "order_id": "o3", "buyer_id": "A", "qty": 10.0},
        {"week": 2, "order_id": "o4", "buyer_id": "B", "qty": 90.0},
    ]
    assert detect_iterative_buyer_split(single_big, 50.0, current_week=2).detected is False

    with pytest.raises(ValueError):
        detect_iterative_buyer_split([], 10.0, window_weeks=0)
    with pytest.raises(ValueError):
        detect_iterative_buyer_split([], 10.0, single_step_cap=0.0)
    with pytest.raises(ValueError):
        detect_iterative_buyer_split([{"week": 0, "order_id": "", "buyer_id": "A", "qty": 5.0}], 10.0)


def test_classify_demand_spike_partitions() -> None:
    assert classify_demand_spike(None, has_granularity=False) == "unavailable"
    conc_whale = compute_buyer_concentration({"B-1": 80.0, "B-2": 20.0})
    assert classify_demand_spike(conc_whale, has_granularity=False, iterative_split=True) == "unavailable"
    assert classify_demand_spike(conc_whale, has_granularity=True) == "concentrated"

    conc_diff = compute_buyer_concentration({f"B-{i}": 10.0 for i in range(10)})
    assert classify_demand_spike(conc_diff, has_granularity=True, median_prev_n_buyers=4.0) == "diffuse"
    assert classify_demand_spike(conc_diff, has_granularity=True, iterative_split=True, median_prev_n_buyers=4.0) == "concentrated"

    conc_amb = compute_buyer_concentration({"B-1": 35.0, "B-2": 30.0, "B-3": 20.0, "B-4": 15.0})
    assert classify_demand_spike(conc_amb, has_granularity=True, median_prev_n_buyers=4.0) == "ambiguous"


@given(tau=st.floats(min_value=0.0, max_value=1e4, allow_nan=False, allow_infinity=False))
@settings(max_examples=80, deadline=None)
def test_entropic_shrinkage_gain_monotonicity(tau: float) -> None:
    g1 = entropic_shrinkage_gain(tau)
    g2 = entropic_shrinkage_gain(tau + 0.5)
    assert 0.0 <= g2 <= g1 <= 1.0
    assert math.isclose(entropic_shrinkage_gain(0.0), 1.0, rel_tol=1e-12)
    assert entropic_shrinkage_gain(math.inf) == 0.0


def test_entropic_temperature_and_transport_demand_residual() -> None:
    with pytest.raises(ValueError):
        entropic_shrinkage_gain(-0.1)
    with pytest.raises(ValueError):
        entropic_shrinkage_gain(float("nan"))
    with pytest.raises(ValueError):
        entropic_temperature_for_spike("bad", n_eff_entropy=2.0)

    # Stockout contact-wall censoring: sold=0 while on_hand_end=0 keeps causal baseline
    step_cens = transport_demand_residual(0.0, 25.0, on_hand_end=0.0, spike_class="unavailable")
    assert step_cens.censored_at_stockout is True
    assert step_cens.filtered_demand == 25.0

    # Real downward demand shift when inventory remains > 0 is not censored
    step_down = transport_demand_residual(12.0, 25.0, on_hand_end=8.0, spike_class="unavailable")
    assert step_down.censored_at_stockout is False
    assert step_down.filtered_demand == 12.0

    # Concentrated upward spike contracts completely to baseline
    step_conc = transport_demand_residual(150.0, 25.0, on_hand_end=10.0, spike_class="concentrated", n_eff_entropy=1.2)
    assert step_conc.shrinkage_gain == 0.0
    assert step_conc.filtered_demand == 25.0

    # Diffuse surge passes full residual when surge_ratio >= 1/0.3
    step_diff = transport_demand_residual(
        90.0, 25.0, on_hand_end=10.0, spike_class="diffuse", n_eff_entropy=16.0, median_prev_n_buyers=4.0
    )
    assert step_diff.shrinkage_gain == 1.0
    assert step_diff.filtered_demand == 90.0

    step_diff_mod = transport_demand_residual(
        90.0, 25.0, on_hand_end=10.0, spike_class="diffuse", n_eff_entropy=12.0, median_prev_n_buyers=4.0
    )
    assert 0.95 < step_diff_mod.shrinkage_gain < 1.0

    # Ambiguous spike contracts moderately
    step_amb = transport_demand_residual(
        80.0, 25.0, on_hand_end=10.0, spike_class="ambiguous", n_eff_entropy=3.5, median_prev_n_buyers=3.0
    )
    assert 0.2 < step_amb.shrinkage_gain < 0.9
    assert 25.0 < step_amb.filtered_demand < 80.0


def test_estimate_causal_lead_time_and_paced_replenishment() -> None:
    empty = estimate_causal_lead_time(2.0, [])
    assert empty.effective_lead_periods == 2.0
    assert empty.residual_std == 0.0

    one = estimate_causal_lead_time(2.0, [4.0], residual_gain=0.5)
    assert math.isclose(one.mean_residual, 2.0)
    assert one.residual_std == 0.0
    assert math.isclose(one.effective_lead_periods, 3.0)

    multi = estimate_causal_lead_time(2.0, [2.0, 4.0, 5.0], residual_gain=0.6)
    assert multi.n_observations == 3
    assert multi.effective_lead_periods > 2.0
    assert multi.residual_std > 0.0

    with pytest.raises(ValueError):
        estimate_causal_lead_time(2.0, [], residual_gain=1.2)

    # Normal ROP trigger and dead-zone trigger
    q_deadzone = paced_replenishment_order(
        inventory_position=70.0,
        on_hand=0.0,
        reorder_point=60.0,
        target_level=110.0,
        baseline_demand_rate=20.0,
        promised_lead_periods=2.0,
    )
    assert q_deadzone > 0.0

    q_healthy = paced_replenishment_order(
        inventory_position=70.0,
        on_hand=35.0,
        reorder_point=60.0,
        target_level=110.0,
        baseline_demand_rate=20.0,
        promised_lead_periods=2.0,
    )
    assert q_healthy == 0.0

    with pytest.raises(ValueError):
        paced_replenishment_order(
            inventory_position=float("nan"),
            on_hand=0.0,
            reorder_point=10.0,
            target_level=20.0,
            baseline_demand_rate=5.0,
            promised_lead_periods=2.0,
        )
    with pytest.raises(ValueError):
        paced_replenishment_order(
            inventory_position=10.0,
            on_hand=0.0,
            reorder_point=20.0,
            target_level=30.0,
            baseline_demand_rate=5.0,
            promised_lead_periods=2.0,
            gap_gain=1.5,
        )


def test_simworld_determinism_and_cost_improvement_seed_20261100() -> None:
    world = generate_world(seed=20261100, n_skus=8, n_suppliers=2, weeks=32)

    def _run_entropic() -> float:
        state = initial_state(world)
        outcomes = []
        series: dict[int, list[float]] = {i: [] for i in range(len(world.skus))}
        placed: dict[int, list[tuple[int, int]]] = {i: [] for i in range(len(world.skus))}
        lt_res: dict[int, list[float]] = {s_i: [] for s_i in range(len(world.suppliers))}

        for wk in range(world.weeks):
            if outcomes:
                t_obs = wk - 1
                for i, sku in enumerate(world.skus):
                    for t_pl, t_arr in placed[i]:
                        if t_arr == t_obs:
                            lt_res[sku.supplier_idx].append(float(t_arr - t_pl))
                    hist = series[i]
                    base = float(np.median(hist[-8:])) if hist else float(outcomes[-1].sold[i])
                    step = transport_demand_residual(
                        float(outcomes[-1].sold[i]),
                        base,
                        on_hand_end=float(outcomes[-1].on_hand_end[i]),
                        spike_class="unavailable",
                    )
                    series[i].append(step.filtered_demand)

            orders: dict[str, float] = {}
            if wk >= 6:
                for i, sku in enumerate(world.skus):
                    sup = world.suppliers[sku.supplier_idx]
                    lt_sum = estimate_causal_lead_time(float(sup.promised_lead_weeks), lt_res[sku.supplier_idx])
                    fc = forecast_demand(series[i], method="ses")
                    inp = fc.to_engine_inputs(periods_per_year=WEEKS_PER_YEAR)
                    hold = max(0.25 * sku.unit_cost, 1e-6)
                    if fc.is_intermittent:
                        pol = periodic_review_rs(
                            inp["annual_demand"], inp["mean_demand_per_period"], inp["demand_std_per_period"],
                            hold, 75.0, lt_sum.effective_lead_periods, 1.0, 0.95,
                        )
                        target = float(pol.order_up_to_level)
                        rop = inp["mean_demand_per_period"] * lt_sum.effective_lead_periods + pol.safety_stock.safety_stock
                    else:
                        pol = continuous_review_sq(
                            inp["annual_demand"], inp["mean_demand_per_period"], inp["demand_std_per_period"],
                            hold, 75.0, lt_sum.effective_lead_periods, 0.95,
                        )
                        rop = float(pol.reorder_point)
                        target = rop + float(pol.order_quantity)
                    in_pipe = sum(q for s_idx, _, q in state.in_transit if s_idx == i)
                    pos = float(state.on_hand[i]) + float(in_pipe)
                    b_rate = float(np.median(series[i][-8:]))
                    qty = paced_replenishment_order(
                        inventory_position=pos,
                        on_hand=float(state.on_hand[i]),
                        reorder_point=rop,
                        target_level=max(rop, target),
                        baseline_demand_rate=b_rate,
                        promised_lead_periods=float(sup.promised_lead_weeks),
                    )
                    if qty > 0.0:
                        orders[sku.sku] = qty
                        placed[i].append((wk, wk + int(world.real_lead_weeks[i, wk])))
            state, out = advance(world, state, orders)
            outcomes.append(out)
        return score_run(world, outcomes).total_cost

    c1 = _run_entropic()
    c2 = _run_entropic()
    assert c1 == c2

    st_nv = initial_state(world)
    outs_nv = []
    for wk in range(world.weeks):
        ords_nv = apply_policy(world, st_nv, naive_policy(world, outs_nv)) if wk >= 6 else {}
        st_nv, out_nv = advance(world, st_nv, ords_nv)
        outs_nv.append(out_nv)
    floor_cost = score_run(world, outs_nv).total_cost
    assert c1 < floor_cost
