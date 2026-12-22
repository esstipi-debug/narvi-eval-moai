"""Coupled commercial & supply-chain simulation world (additive SimWorld extension).

Simulates price-elastic demand, competitor stockout spillover, intra-category
substitution, basket complementarity, FIFO perishable aging/disposal, and
30-day Omnibus discount-reference enforcement without modifying ``world.py``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np

from src.commercial_ledger import CommercialLedger, OverrideTransaction, reconcile_with_cost_to_serve
from src.cost_to_serve import SegmentActivity, ServiceCostRates


@dataclass(frozen=True)
class CommercialSku:
    sku: str
    unit_cost: float
    list_price: float
    elasticity: float
    shelf_life_weeks: int | None
    disposal_cost: float
    fulfillment_cost: float
    substitute_idx: int | None
    complement_idx: int | None
    category: str


@dataclass(frozen=True)
class CommercialWorld:
    seed: int
    weeks: int
    skus: tuple[CommercialSku, ...]
    base_demand: np.ndarray        # (n_skus, weeks)
    comp_oos: np.ndarray           # (n_skus, weeks) bool/0-1
    comp_price: np.ndarray         # (n_skus, weeks)
    initial_on_hand: np.ndarray    # (n_skus,)
    lead_weeks: np.ndarray         # (n_skus, weeks) int


@dataclass(frozen=True)
class ObservableWeek:
    """Observable weekly history handed to non-oracle policies (NO ``lost`` or ``demanded``)."""

    week: int
    prices: np.ndarray
    sold: np.ndarray
    on_hand_end: np.ndarray
    ordered: np.ndarray
    comp_oos: np.ndarray
    comp_price: np.ndarray


@dataclass(frozen=True)
class CommercialDecision:
    prices: np.ndarray
    orders: np.ndarray
    announced_discounts: np.ndarray = field(default_factory=lambda: np.zeros(0))
    override_expedite_units: np.ndarray = field(default_factory=lambda: np.zeros(0))


@dataclass(frozen=True)
class CommercialWeekOutcome:
    week: int
    prices: np.ndarray
    demanded: np.ndarray
    sold: np.ndarray
    lost: np.ndarray
    expired: np.ndarray
    on_hand_end: np.ndarray
    ordered: np.ndarray
    revenue: float
    procurement_cost: float
    fulfillment_cost: float
    holding_cost: float
    disposal_cost: float
    fixed_order_cost: float
    override_surcharge: float
    net_profit: float
    omnibus_violations: int


@dataclass(frozen=True)
class CommercialRunResult:
    seed: int
    policy_name: str
    outcomes: tuple[CommercialWeekOutcome, ...]
    total_profit: float
    total_revenue: float
    total_cost: float
    ending_unsold_value: float
    total_spoiled_value: float
    omnibus_violations: int
    margin_conservation_errors: int


def _build_catalog(rng: np.random.Generator) -> tuple[tuple[CommercialSku, ...], np.ndarray]:
    specs = [
        # (cost, price, eps, shelf_life_weeks, disposal, sub_idx, comp_idx, cat, init_oh_mult)
        (12.0, 32.0, -2.1, 3, 2.5, None, None, "Perishable", 15.0),
        (15.0, 38.0, -1.9, 3, 3.0, None, None, "Perishable", 14.0),
        (14.0, 34.0, -1.6, None, 0.0, None, None, "DurableCore", 5.5),
        (18.0, 42.0, -1.5, None, 0.0, None, None, "DurableCore", 5.5),
        (16.0, 40.0, -2.0, None, 0.0, 5, None, "SubsPair", 6.5),
        (17.0, 42.0, -2.0, None, 0.0, 4, None, "SubsPair", 6.5),
        (20.0, 48.0, -0.7, None, 0.0, None, 7, "Headroom", 7.0),
        (10.0, 26.0, -0.6, None, 0.0, None, 6, "Headroom", 7.0),
    ]
    skus: list[CommercialSku] = []
    init_mults = np.zeros(len(specs), dtype=float)
    for i, (cost, price, eps, sl, disp, sub_i, comp_i, cat, mult) in enumerate(specs):
        c = round(cost * float(rng.uniform(0.92, 1.08)), 2)
        p = round(price * float(rng.uniform(0.95, 1.05)), 2)
        skus.append(CommercialSku(
            sku=f"CSKU-{100 + i}", unit_cost=c, list_price=p, elasticity=eps,
            shelf_life_weeks=sl, disposal_cost=disp, fulfillment_cost=1.5,
            substitute_idx=sub_i, complement_idx=comp_i, category=cat,
        ))
        init_mults[i] = mult
    return tuple(skus), init_mults


def generate_commercial_world(*, seed: int, n_skus: int = 8, weeks: int = 26) -> CommercialWorld:
    """Generate a deterministic 8-SKU commercial world over ``weeks`` periods."""
    if n_skus != 8:
        raise ValueError("generate_commercial_world supports canonical 8-SKU heterogeneous portfolio")
    rng = np.random.default_rng(seed)
    skus, init_mults = _build_catalog(rng)

    t_axis = np.arange(weeks, dtype=float)
    base_demand = np.zeros((n_skus, weeks), dtype=float)
    comp_oos = np.zeros((n_skus, weeks), dtype=float)
    comp_price = np.zeros((n_skus, weeks), dtype=float)
    lead_weeks = np.ones((n_skus, weeks), dtype=int)

    for i, s in enumerate(skus):
        lvl = float(rng.uniform(14.0, 24.0))
        seasonal = 1.0 + 0.15 * np.sin(2.0 * np.pi * t_axis / 13.0 + rng.uniform(0, 2.0))
        noise = rng.uniform(0.90, 1.10, size=weeks)
        base_demand[i] = np.maximum(2.0, lvl * seasonal * noise)

        oos = 0
        for w in range(weeks):
            if oos == 0 and rng.random() < 0.16:
                oos = 1
            elif oos == 1 and rng.random() < 0.45:
                oos = 0
            comp_oos[i, w] = float(oos)
            comp_price[i, w] = round(s.list_price * float(rng.uniform(0.94, 1.08)), 2)
        lead_weeks[i] = rng.choice([1, 2], size=weeks, p=[0.7, 0.3])

    initial_on_hand = np.round(base_demand[:, 0] * init_mults, 1)
    return CommercialWorld(
        seed=seed, weeks=weeks, skus=skus, base_demand=base_demand, comp_oos=comp_oos,
        comp_price=comp_price, initial_on_hand=initial_on_hand, lead_weeks=lead_weeks,
    )


def _realize_demand(world: CommercialWorld, w: int, prices: np.ndarray, on_hand_start: np.ndarray) -> np.ndarray:
    n = len(world.skus)
    demanded = np.zeros(n, dtype=float)
    promo_flags = np.array([prices[i] < world.skus[i].list_price * 0.95 for i in range(n)], dtype=bool)
    for i, s in enumerate(world.skus):
        p_ratio = max(0.2, float(prices[i]) / s.list_price)
        d = float(world.base_demand[i, w]) * (p_ratio ** s.elasticity)
        if world.comp_oos[i, w] > 0.5:
            d *= 1.30
        if s.substitute_idx is not None and promo_flags[s.substitute_idx]:
            d *= 0.70
        if s.complement_idx is not None and on_hand_start[s.complement_idx] > 0.0:
            d *= 1.10
        demanded[i] = max(0.0, d)
    return demanded


def _consume_fifo(cohorts: list[list[float]], qty: float) -> tuple[float, float, float]:
    remaining_need = qty
    sold = 0.0
    for c in cohorts:
        if remaining_need <= 0.0:
            break
        take = min(c[0], remaining_need)
        c[0] -= take
        sold += take
        remaining_need -= take
    expired = 0.0
    kept: list[list[float]] = []
    for q_rem, ttl in cohorts:
        if q_rem <= 1e-9:
            continue
        if ttl is None:
            kept.append([q_rem, None])
        else:
            new_ttl = ttl - 1
            if new_ttl <= 0:
                expired += q_rem
            else:
                kept.append([q_rem, new_ttl])
    cohorts[:] = kept
    return sold, expired, sum(c[0] for c in cohorts)


def _check_omnibus(prices: np.ndarray, announced: np.ndarray, own_hist: list[list[float]], market: str) -> int:
    if market != "eu" or announced.size == 0:
        return 0
    viol = 0
    for i, disc_pct in enumerate(announced):
        if disc_pct <= 0.0:
            continue
        window = own_hist[i][-4:]
        if not window:
            viol += 1
            continue
        prior_low = min(window)
        computed = round(100.0 * (1.0 - float(prices[i]) / prior_low), 2)
        if abs(computed - float(disc_pct)) > 0.5:
            viol += 1
    return viol


def _receive_arrivals(
    cohorts: list[list[list[float]]],
    in_transit: list[tuple[int, int, float]],
    skus: tuple[CommercialSku, ...],
    week: int,
) -> tuple[list[tuple[int, int, float]], np.ndarray]:
    for idx, arr, qty in in_transit:
        if arr == week and qty > 0:
            cohorts[idx].append([qty, skus[idx].shelf_life_weeks])
    remaining = [(idx, arr, qty) for idx, arr, qty in in_transit if arr > week]
    on_hand_start = np.array([sum(c[0] for c in cohorts[i]) for i in range(len(skus))], dtype=float)
    return remaining, on_hand_start


def _record_week_override(
    ledger: CommercialLedger, world: CommercialWorld, week: int, expedite: np.ndarray
) -> float:
    ovr = float(np.sum(expedite) * 3.0)
    if ovr > 0.0:
        ledger.record_override(OverrideTransaction(
            transaction_id=f"SIM-{world.seed}-W{week}",
            timestamp_iso=f"2026-01-{(week % 28) + 1:02d}T00:00:00Z",
            sku="PORTFOLIO",
            units=max(1.0, float(np.sum(expedite))),
            requester_cost_center="COMMERCIAL_SIM",
            operational_credit_center="LOGISTICS_FREIGHT_EXPEDITE",
            standard_freight_cost=0.0,
            expedited_freight_cost=ovr,
        ))
    return ovr


def _step_week_simulation(
    world: CommercialWorld,
    w: int,
    cohorts: list[list[list[float]]],
    in_transit: list[tuple[int, int, float]],
    own_hist: list[list[float]],
    dec: CommercialDecision,
    ledger: CommercialLedger,
    *,
    market: str,
    order_cost: float,
    holding_rate: float,
    mutate_hidden_lost: bool,
    on_hand_start: np.ndarray,
) -> tuple[CommercialWeekOutcome, ObservableWeek, float]:
    n = len(world.skus)
    prices = np.maximum(0.01, np.asarray(dec.prices, dtype=float))
    orders = np.maximum(0.0, np.asarray(dec.orders, dtype=float))
    announced = np.asarray(dec.announced_discounts, dtype=float) if dec.announced_discounts.size else np.zeros(n)
    expedite = np.asarray(dec.override_expedite_units, dtype=float) if dec.override_expedite_units.size else np.zeros(n)
    omnibus_v = _check_omnibus(prices, announced, own_hist, market)
    demanded = _realize_demand(world, w, prices, on_hand_start)
    sold, expired, on_hand_end = np.zeros(n, dtype=float), np.zeros(n, dtype=float), np.zeros(n, dtype=float)
    for i in range(n):
        sold[i], expired[i], on_hand_end[i] = _consume_fifo(cohorts[i], float(demanded[i]))
        if orders[i] > 0.0:
            in_transit.append((i, w + int(world.lead_weeks[i, w]), float(orders[i])))
        own_hist[i].append(float(prices[i]))
    rev = float(np.sum(sold * prices))
    proc = float(sum(orders[i] * world.skus[i].unit_cost for i in range(n)))
    ful = float(sum(sold[i] * world.skus[i].fulfillment_cost for i in range(n)))
    hold = float(sum(on_hand_end[i] * world.skus[i].unit_cost * holding_rate / 52.0 for i in range(n)))
    disp = float(sum(expired[i] * world.skus[i].disposal_cost for i in range(n)))
    fixed = float(order_cost * int(np.sum(orders > 0.0)))
    ovr = _record_week_override(ledger, world, w, expedite)
    w_cost = proc + ful + hold + disp + fixed + ovr
    recorded_lost = np.full(n, 9999.0) if mutate_hidden_lost else np.maximum(0.0, demanded - sold)
    outcome = CommercialWeekOutcome(
        week=w, prices=prices, demanded=demanded, sold=sold, lost=recorded_lost, expired=expired,
        on_hand_end=on_hand_end, ordered=orders, revenue=rev, procurement_cost=proc,
        fulfillment_cost=ful, holding_cost=hold, disposal_cost=disp, fixed_order_cost=fixed,
        override_surcharge=ovr, net_profit=rev - w_cost, omnibus_violations=omnibus_v,
    )
    obs = ObservableWeek(
        week=w, prices=prices.copy(), sold=sold.copy(), on_hand_end=on_hand_end.copy(),
        ordered=orders.copy(), comp_oos=world.comp_oos[:, w].copy(), comp_price=world.comp_price[:, w].copy(),
    )
    spoiled_val = float(sum(expired[i] * world.skus[i].unit_cost for i in range(n)))
    return outcome, obs, spoiled_val


def _reconcile_sim_ledger(
    world: CommercialWorld, outcomes: list[CommercialWeekOutcome], ledger: CommercialLedger
) -> int:
    total_rev = float(sum(o.revenue for o in outcomes))
    act = SegmentActivity(
        segment="COMMERCIAL_SIM",
        revenue=total_rev,
        units=float(sum(o.sold.sum() for o in outcomes)),
        orders=float(world.weeks),
        cogs=float(sum(o.procurement_cost for o in outcomes)),
        outbound_freight=float(sum(o.fulfillment_cost for o in outcomes)),
        overhead=float(sum(o.holding_cost + o.disposal_cost + o.fixed_order_cost for o in outcomes)),
    )
    rec = reconcile_with_cost_to_serve(act, ServiceCostRates(), ledger, "COMMERCIAL_SIM")
    return 0 if (ledger.is_balanced() and rec.is_margin_conserved) else 1


def simulate_commercial_policy(
    world: CommercialWorld,
    policy_fn: Callable[[CommercialWorld, list[ObservableWeek], np.ndarray, list[tuple[int, int, float]], list[list[float]]], CommercialDecision],
    *,
    policy_name: str = "policy",
    market: str = "eu",
    order_cost: float = 75.0,
    holding_rate: float = 0.25,
    mutate_hidden_lost: bool = False,
) -> CommercialRunResult:
    """Execute one policy deterministically across ``world.weeks``."""
    cohorts: list[list[list[float]]] = [
        [[float(world.initial_on_hand[i]), s.shelf_life_weeks]] for i, s in enumerate(world.skus)
    ]
    in_transit: list[tuple[int, int, float]] = []
    obs_history: list[ObservableWeek] = []
    own_hist: list[list[float]] = [[s.list_price] for s in world.skus]
    outcomes: list[CommercialWeekOutcome] = []
    ledger = CommercialLedger()

    total_rev, total_cost, total_spoiled_val, total_omnibus = 0.0, 0.0, 0.0, 0
    for w in range(world.weeks):
        in_transit, on_hand_start = _receive_arrivals(cohorts, in_transit, world.skus, w)
        dec = policy_fn(world, obs_history, on_hand_start.copy(), list(in_transit), [list(h) for h in own_hist])
        outcome, obs, spoiled_w = _step_week_simulation(
            world, w, cohorts, in_transit, own_hist, dec, ledger,
            market=market, order_cost=order_cost, holding_rate=holding_rate,
            mutate_hidden_lost=mutate_hidden_lost, on_hand_start=on_hand_start,
        )
        outcomes.append(outcome)
        obs_history.append(obs)
        total_rev += outcome.revenue
        total_cost += outcome.revenue - outcome.net_profit
        total_spoiled_val += spoiled_w
        total_omnibus += outcome.omnibus_violations

    ending_val = float(sum(sum(c[0] for c in cohorts[i]) * world.skus[i].unit_cost for i in range(len(world.skus))))
    return CommercialRunResult(
        seed=world.seed, policy_name=policy_name, outcomes=tuple(outcomes),
        total_profit=total_rev - total_cost, total_revenue=total_rev, total_cost=total_cost,
        ending_unsold_value=ending_val, total_spoiled_value=total_spoiled_val,
        omnibus_violations=total_omnibus, margin_conservation_errors=_reconcile_sim_ledger(world, outcomes, ledger),
    )
