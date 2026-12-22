"""25-world counterfactual commercial benchmark & policies (additive SimWorld scorer)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
from scipy import stats

from src.simworld.commercial_world import (
    CommercialDecision,
    CommercialRunResult,
    CommercialWorld,
    ObservableWeek,
    generate_commercial_world,
    simulate_commercial_policy,
)
from src.slv_gate import evaluate_slv_gate, filter_censored_price_points


@dataclass(frozen=True)
class CommercialBenchmarkSummary:
    seeds: tuple[int, ...]
    mean_profit_reactive: float
    mean_profit_naive_promo: float
    mean_profit_candidate: float
    mean_profit_oracle: float
    delta_vs_reactive: float
    p_vs_reactive: float
    delta_vs_naive_promo: float
    p_vs_naive_promo: float
    mde_80_power_vs_reactive: float
    mean_capture: float
    ending_unsold_and_spoiled_reactive: float
    ending_unsold_and_spoiled_candidate: float
    total_omnibus_violations_candidate: int
    total_omnibus_violations_naive: int
    total_margin_conservation_errors: int


def _avg_sold(obs: list[ObservableWeek], idx: int, lookback: int = 4) -> float:
    if not obs:
        return 14.0
    win = obs[-lookback:]
    return max(2.0, float(np.mean([o.sold[idx] for o in win])))


def _pipeline_by_sku(n: int, in_transit: list[tuple[int, int, float]]) -> np.ndarray:
    pipe = np.zeros(n, dtype=float)
    for idx, _arr, qty in in_transit:
        pipe[idx] += qty
    return pipe


def reactive_rop_static_price(
    world: CommercialWorld, obs: list[ObservableWeek], on_hand: np.ndarray,
    in_transit: list[tuple[int, int, float]], own_hist: list[list[float]],
) -> CommercialDecision:
    del own_hist
    n = len(world.skus)
    pipe = _pipeline_by_sku(n, in_transit)
    prices = np.array([s.list_price for s in world.skus], dtype=float)
    orders = np.zeros(n, dtype=float)
    for i, _s in enumerate(world.skus):
        avg = _avg_sold(obs, i)
        pos = on_hand[i] + pipe[i]
        if pos <= 3.0 * avg:
            orders[i] = max(0.0, 5.0 * avg - pos)
    return CommercialDecision(prices=prices, orders=orders)


def naive_revenue_promo(
    world: CommercialWorld, obs: list[ObservableWeek], on_hand: np.ndarray,
    in_transit: list[tuple[int, int, float]], own_hist: list[list[float]],
) -> CommercialDecision:
    """Anti-baseline: discounts aggressively without SLV, Omnibus, or cannibalization gates."""
    del own_hist
    n = len(world.skus)
    pipe = _pipeline_by_sku(n, in_transit)
    prices = np.array([s.list_price for s in world.skus], dtype=float)
    announced = np.zeros(n, dtype=float)
    orders = np.zeros(n, dtype=float)
    for i, s in enumerate(world.skus):
        avg = _avg_sold(obs, i)
        if on_hand[i] > 3.5 * avg:
            prices[i] = round(s.list_price * 0.70, 2)
            announced[i] = 30.0
        pos = on_hand[i] + pipe[i]
        if pos <= 3.0 * avg:
            orders[i] = max(0.0, 5.5 * avg - pos)
    return CommercialDecision(prices=prices, orders=orders, announced_discounts=announced)


def pre_commercial_playbook_policy(
    world: CommercialWorld, obs: list[ObservableWeek], on_hand: np.ndarray,
    in_transit: list[tuple[int, int, float]], own_hist: list[list[float]],
) -> CommercialDecision:
    """Candidate policy applying SLV gate, Omnibus 30d reference, censoring filter, and basket guard."""
    n = len(world.skus)
    w_now = len(obs)
    pipe = _pipeline_by_sku(n, in_transit)
    prices = np.array([s.list_price for s in world.skus], dtype=float)
    announced = np.zeros(n, dtype=float)
    orders = np.zeros(n, dtype=float)

    sub_discounted: set[int] = set()
    for i, s in enumerate(world.skus):
        if obs:
            c_res = filter_censored_price_points(
                [o.prices[i] for o in obs], [o.sold[i] for o in obs], [o.on_hand_end[i] for o in obs]
            )
            daily_d = float(np.mean(c_res.quantities) / 7.0) if c_res.quantities else _avg_sold(obs, i) / 7.0
        else:
            daily_d = _avg_sold(obs, i) / 7.0

        prior_low = min(own_hist[i][-4:]) if own_hist[i] else s.list_price
        sl_days = float(s.shelf_life_weeks * 7) if s.shelf_life_weeks is not None else None
        promo_cand = round(s.list_price * 0.72, 2)
        slv = evaluate_slv_gate(
            sku=s.sku, on_hand=float(on_hand[i]), daily_bau_demand=max(0.1, daily_d),
            current_price=s.list_price, promo_price=promo_cand, unit_cost=s.unit_cost,
            promo_window_days=7.0, elasticity=s.elasticity, fulfillment_cost_per_unit=s.fulfillment_cost,
            disposal_cost_per_unit=s.disposal_cost, season_horizon_days=84.0, shelf_life_days=sl_days,
        )
        sub_blocked = s.substitute_idx is not None and s.substitute_idx in sub_discounted
        if slv.passed and not sub_blocked and on_hand[i] > daily_d * 14.0:
            prices[i] = promo_cand
            announced[i] = round(100.0 * (1.0 - promo_cand / prior_low), 2) if promo_cand < prior_low else 0.0
            sub_discounted.add(i)
        elif w_now < world.weeks and obs and obs[-1].comp_oos[i] > 0.5 and on_hand[i] >= daily_d * 10.0 and s.elasticity > -1.0:
            prices[i] = round(s.list_price * 1.08, 2)

        weekly_d = daily_d * 7.0
        cover_cap = float(s.shelf_life_weeks * weekly_d * 0.8) if s.shelf_life_weeks else 3.2 * weekly_d
        rop = 1.8 * weekly_d if s.shelf_life_weeks else 2.2 * weekly_d
        pos = on_hand[i] + pipe[i]
        if pos <= rop and (world.weeks - w_now) >= 2:
            orders[i] = max(0.0, min(cover_cap, 3.0 * weekly_d) - pos)

    return CommercialDecision(prices=prices, orders=orders, announced_discounts=announced)


_ORACLE_CACHE: dict[tuple[int, int, float], tuple[np.ndarray, np.ndarray]] = {}


def _expected_week_demand(
    world: CommercialWorld, idx: int, w: int, price: float, *, assume_complement: bool
) -> float:
    s = world.skus[idx]
    d = float(world.base_demand[idx, w]) * (max(0.2, price / s.list_price) ** s.elasticity)
    if world.comp_oos[idx, w] > 0.5:
        d *= 1.30
    if assume_complement and s.complement_idx is not None:
        d *= 1.10
    return max(0.0, d)


def _best_perishable_clear_price(
    world: CommercialWorld, idx: int, clear_horizon: int, holding_rate: float
) -> float:
    s = world.skus[idx]
    h_week = s.unit_cost * holding_rate / 52.0
    best_p, best_val = s.list_price, -1e18
    for mult in (0.55, 0.62, 0.72, 0.85, 1.00):
        cand_p = round(s.list_price * mult, 2)
        rem_init = float(world.initial_on_hand[idx])
        sold_total, hold_total = 0.0, 0.0
        for w in range(clear_horizon):
            d_w = _expected_week_demand(world, idx, w, cand_p, assume_complement=False)
            take = min(rem_init, d_w)
            rem_init -= take
            sold_total += take
            if w < clear_horizon - 1:
                hold_total += rem_init * h_week
        val = sold_total * (cand_p - s.fulfillment_cost) - hold_total - rem_init * s.disposal_cost
        if val > best_val:
            best_val, best_p = val, cand_p
    return best_p


def _choose_oracle_prices(world: CommercialWorld, holding_rate: float = 0.25) -> np.ndarray:
    n, weeks = len(world.skus), world.weeks
    prices = np.zeros((n, weeks), dtype=float)
    for i, s in enumerate(world.skus):
        mults = (0.96, 1.00, 1.08, 1.15) if s.substitute_idx is not None else (0.65, 0.72, 0.85, 1.00, 1.08, 1.15)
        assume_comp = s.complement_idx is not None
        start_w = 0
        if s.shelf_life_weeks is not None:
            clear_h = min(s.shelf_life_weeks, weeks)
            prices[i, :clear_h] = _best_perishable_clear_price(world, i, clear_h, holding_rate)
            start_w = clear_h
        for w in range(start_w, weeks):
            best_p, best_m = s.list_price, -1e18
            for mult in mults:
                cand_p = round(s.list_price * mult, 2)
                d_w = _expected_week_demand(world, i, w, cand_p, assume_complement=assume_comp)
                margin_w = (cand_p - s.unit_cost - s.fulfillment_cost) * d_w
                if margin_w > best_m:
                    best_m, best_p = margin_w, cand_p
            prices[i, w] = best_p
    return prices


def _residual_demand_and_arrivals(
    world: CommercialWorld, idx: int, sku_prices: np.ndarray
) -> tuple[np.ndarray, dict[int, int]]:
    s = world.skus[idx]
    weeks = world.weeks
    assume_comp = s.complement_idx is not None
    d = np.array(
        [_expected_week_demand(world, idx, w, float(sku_prices[w]), assume_complement=assume_comp) for w in range(weeks)],
        dtype=float,
    )
    rem = np.zeros(weeks, dtype=float)
    init_left, init_ttl = float(world.initial_on_hand[idx]), s.shelf_life_weeks
    for w in range(weeks):
        take = min(init_left, d[w]) if (init_ttl is None or w < init_ttl) else 0.0
        init_left = max(0.0, init_left - take) if (init_ttl is None or w < init_ttl - 1) else 0.0
        rem[w] = max(0.0, d[w] - take)
    arr_map: dict[int, int] = {}
    for t in range(weeks):
        arr = t + int(world.lead_weeks[idx, t])
        if arr < weeks:
            arr_map[arr] = t
    return rem, arr_map


def _solve_sku_dp(
    world: CommercialWorld,
    idx: int,
    sku_prices: np.ndarray,
    *,
    order_cost: float = 75.0,
    holding_rate: float = 0.25,
) -> np.ndarray:
    s, weeks = world.skus[idx], world.weeks
    rem, arrival_to_order = _residual_demand_and_arrivals(world, idx, sku_prices)
    h_week = s.unit_cost * holding_rate / 52.0
    dp = [0.0] * (weeks + 1)
    choice: list[tuple[str, int]] = [("skip", weeks)] * weeks
    for w in range(weeks - 1, -1, -1):
        best_val, best_act = dp[w + 1], ("skip", w + 1)
        if w in arrival_to_order:
            max_b = min(weeks - 1, w + s.shelf_life_weeks - 1) if s.shelf_life_weeks else weeks - 1
            q_acc = rev_acc = hold_acc = 0.0
            for b in range(w, max_b + 1):
                r_b = float(rem[b])
                q_acc += r_b
                rev_acc += r_b * (float(sku_prices[b]) - s.fulfillment_cost)
                hold_acc += r_b * float(b - w) * h_week
                if q_acc > 1e-9:
                    val = rev_acc - (q_acc * s.unit_cost + order_cost + hold_acc) + dp[b + 1]
                    if val > best_val:
                        best_val, best_act = val, ("order", b)
        dp[w], choice[w] = best_val, best_act

    orders = np.zeros(weeks, dtype=float)
    w = 0
    while w < weeks:
        act, nxt = choice[w]
        if act == "order":
            orders[arrival_to_order[w]] = float(np.sum(rem[w : nxt + 1]))
            w = nxt + 1
        else:
            w = nxt
    return orders


def _oracle_plan_for_world(world: CommercialWorld) -> tuple[np.ndarray, np.ndarray]:
    key = (world.seed, world.weeks, round(float(world.initial_on_hand[0]), 4))
    cached = _ORACLE_CACHE.get(key)
    if cached is not None:
        return cached
    prices = _choose_oracle_prices(world)
    orders = np.vstack([_solve_sku_dp(world, i, prices[i]) for i in range(len(world.skus))])
    _ORACLE_CACHE[key] = (prices, orders)
    return prices, orders


def clairvoyant_commercial_oracle(
    world: CommercialWorld, obs: list[ObservableWeek], on_hand: np.ndarray,
    in_transit: list[tuple[int, int, float]], own_hist: list[list[float]],
) -> CommercialDecision:
    """Privileged full-horizon Wagner-Whitin DP ceiling policy."""
    del on_hand, in_transit
    n = len(world.skus)
    w_now = len(obs)
    prices_mat, orders_mat = _oracle_plan_for_world(world)
    prices = prices_mat[:, w_now].copy()
    orders = orders_mat[:, w_now].copy()
    announced = np.zeros(n, dtype=float)
    for i in range(n):
        prior_low = min(own_hist[i][-4:]) if own_hist[i] else world.skus[i].list_price
        if prices[i] < prior_low:
            announced[i] = round(100.0 * (1.0 - float(prices[i]) / prior_low), 2)
    return CommercialDecision(prices=prices, orders=orders, announced_discounts=announced)


def _compute_paired_stats(
    seeds: Sequence[int],
    res_react: list[CommercialRunResult],
    res_naive: list[CommercialRunResult],
    res_cand: list[CommercialRunResult],
    res_oracle: list[CommercialRunResult],
) -> tuple[float, float, float, float, float, float, float, float, float, float]:
    p_r = np.array([r.total_profit for r in res_react], dtype=float)
    p_n = np.array([r.total_profit for r in res_naive], dtype=float)
    p_c = np.array([r.total_profit for r in res_cand], dtype=float)
    p_o = np.array([r.total_profit for r in res_oracle], dtype=float)

    _t_cr, pv_cr = stats.ttest_rel(p_c, p_r)
    _t_cn, pv_cn = stats.ttest_rel(p_c, p_n)
    sd_diff = float(np.std(p_c - p_r, ddof=1)) if len(seeds) > 1 else 0.0
    mde_80 = (2.802 * sd_diff / np.sqrt(len(seeds))) if len(seeds) > 1 else 0.0

    captures = []
    for c_i, r_i, o_i in zip(p_c, p_r, p_o):
        denom = o_i - r_i
        if denom > 1e-6:
            cap = (c_i - r_i) / denom
            if cap > 1.0 + 1e-9:
                raise AssertionError(f"oracle ceiling exceeded (capture={cap:.4f}); check for data leakage")
            captures.append(cap)

    return (
        float(np.mean(p_r)), float(np.mean(p_n)), float(np.mean(p_c)), float(np.mean(p_o)),
        float(np.mean(p_c - p_r)), float(pv_cr), float(np.mean(p_c - p_n)), float(pv_cn),
        float(mde_80), float(np.mean(captures)) if captures else 0.0,
    )


def run_commercial_benchmark(
    seeds: Sequence[int] = tuple(range(1000, 1025)),
    *,
    weeks: int = 26,
) -> CommercialBenchmarkSummary:
    """Run all 4 policies across ``seeds`` and compute paired counterfactual statistics."""
    res_react: list[CommercialRunResult] = []
    res_naive: list[CommercialRunResult] = []
    res_cand: list[CommercialRunResult] = []
    res_oracle: list[CommercialRunResult] = []

    for seed in seeds:
        w = generate_commercial_world(seed=seed, weeks=weeks)
        res_react.append(simulate_commercial_policy(w, reactive_rop_static_price, policy_name="reactive"))
        res_naive.append(simulate_commercial_policy(w, naive_revenue_promo, policy_name="naive_promo"))
        res_cand.append(simulate_commercial_policy(w, pre_commercial_playbook_policy, policy_name="candidate"))
        res_oracle.append(simulate_commercial_policy(w, clairvoyant_commercial_oracle, policy_name="oracle"))

    m_r, m_n, m_c, m_o, d_cr, pv_cr, d_cn, pv_cn, mde_80, mean_cap = _compute_paired_stats(
        seeds, res_react, res_naive, res_cand, res_oracle
    )
    return CommercialBenchmarkSummary(
        seeds=tuple(seeds),
        mean_profit_reactive=m_r, mean_profit_naive_promo=m_n,
        mean_profit_candidate=m_c, mean_profit_oracle=m_o,
        delta_vs_reactive=d_cr, p_vs_reactive=pv_cr,
        delta_vs_naive_promo=d_cn, p_vs_naive_promo=pv_cn,
        mde_80_power_vs_reactive=mde_80, mean_capture=mean_cap,
        ending_unsold_and_spoiled_reactive=float(np.mean([r.ending_unsold_value + r.total_spoiled_value for r in res_react])),
        ending_unsold_and_spoiled_candidate=float(np.mean([r.ending_unsold_value + r.total_spoiled_value for r in res_cand])),
        total_omnibus_violations_candidate=sum(r.omnibus_violations for r in res_cand),
        total_omnibus_violations_naive=sum(r.omnibus_violations for r in res_naive),
        total_margin_conservation_errors=sum(r.margin_conservation_errors for r in res_cand),
    )
