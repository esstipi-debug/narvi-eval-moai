"""Strictly causal Decision-Focused Learning (DFL) forecasting and policy module.

Implements two deployable, deterministic inventory-policy lanes that optimize
directly against SimWorld's asymmetric economic costs (shortage penalty vs.
holding, fixed order cost, and finite-cycle working-capital risk):

1. ``plan_dfl_pinball``: Asymmetric quantile forecasting over the empirical
   risk-period distribution (combining damped local trend, empirical residuals,
   and strictly causal supplier delivery-slippage inference from past
   ``ordered`` vs ``received`` observations), solved against
   ``src.quantile_forecasting.pinball_loss`` at each SKU's economic critical
   fractile, plus finite-cycle fixed-order-cost batching.
2. ``plan_dfl_erm``: Direct Decision-Loss Empirical Risk Minimization
   (surrogate SPO) over strictly past observable rolling weeks ``[0..week-1]``,
   minimizing realized historical economic cost (procurement + holding +
   observable shortage proxy + fixed order cost - salvage + shrinkage toward the
   analytical newsvendor/EOQ prior) via vectorized regularized grid search and
   bounded ``scipy.optimize.minimize``.

Every call passes through the Safe-Staging (LAW_4) gate using
``nosilo_core.guided.verify_guided`` and fails closed into an empty
``escalated`` Policy and a ``BLOCKING_GUIDED`` outcome on invalid/corrupt inputs.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

import numpy as np
from scipy.optimize import minimize

from nosilo_core.guided import (
    EscalationPacket,
    ExecutionOption,
    GuidedOutcome,
    HandoffPacket,
    Residual,
    as_escalation,
    as_executed,
    as_handoff,
    as_options,
    verify_guided,
)
from src.cost_trained_policy import (
    DEFAULT_CAPITAL_HAZARD_RATE as _DEFAULT_CAPITAL_HAZARD_RATE,
)
from src.cost_trained_policy import (
    size_cost_trained_pinball,
    uncensor_stockout_series,
)
from src.simworld.runners import BLOCKING_GUIDED, WEEKS_PER_YEAR, Policy
from src.simworld.world import WeekOutcome, World

__all__ = [
    "BLOCKING_GUIDED",
    "plan_dfl_erm",
    "plan_dfl_pinball",
]

# Conservative Bayesian prior pseudo-observations for supplier delivery slippage
# (in weeks above promised lead time) before live receipts accumulate.
_PRIOR_SLIPPAGE_WEEKS = (0.0, 0.0, 0.0, 1.0, 2.0)
# Bounded ERM search ranges around the analytical newsvendor/EOQ prior.
_ERM_ROP_BOUNDS = (0.75, 1.35)
_ERM_BATCH_BOUNDS = (0.65, 1.45)


def _fail_closed(reason: str) -> tuple[Policy, GuidedOutcome]:
    """Return an empty escalated Policy and a verified BLOCKING_GUIDED outcome."""
    packet = EscalationPacket(
        reason=reason,
        route_to="inventory_ops",
        recommendation=(
            "Inspect and repair invalid or non-finite catalog/history inputs "
            "before releasing replenishment orders."
        ),
    )
    guided = as_escalation(summary=f"Safe-staging blocked: {reason}", packet=packet, confidence=0.0)
    issues = verify_guided(guided)
    if issues:  # pragma: no cover - defensive invariant
        raise RuntimeError(f"LAW_4 escalation failed verify_guided: {issues}")
    policy = Policy(
        reorder_point={},
        order_up_to={},
        announced=True,
        note=reason,
        status="escalated",
    )
    return policy, guided


def _needs_data_outcome(week: int, note: str) -> tuple[Policy, GuidedOutcome]:
    """Return a non-ordering handoff when zero observable weeks exist."""
    packet = HandoffPacket(
        title="Collect initial weekly sales history",
        steps=[
            "Observe at least 1 closed week of sales and ending stock before ordering.",
            "Re-run the replenishment planner once initial history is recorded.",
        ],
        risk_if_skipped="Releasing orders with zero historical observations risks arbitrary overstock.",
    )
    guided = as_handoff(summary=note, packets=[packet], confidence=0.10)
    issues = verify_guided(guided)
    if issues:
        return _fail_closed(f"LAW_4 handoff verification failed: {'; '.join(issues)}")
    policy = Policy(
        reorder_point={},
        order_up_to={},
        announced=True,
        note=f"{note} (week={week})",
        status="needs_data",
    )
    return policy, guided


def _is_valid_finite_float(value: object, *, strictly_positive: bool = False) -> bool:
    if isinstance(value, bool):
        return False
    try:
        v = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    if not math.isfinite(v):
        return False
    return v > 0.0 if strictly_positive else v >= 0.0


def _validate_and_extract(
    world: World,
    outcomes: Sequence[WeekOutcome],
    week: int,
    order_cost: float,
    holding_rate: float,
    shortage_penalty_rate: float,
    replan_every: int,
    weeks_remaining: float | None,
) -> tuple[dict[str, np.ndarray] | None, str | None, list[WeekOutcome]]:
    """Validate scalar, catalog, and strictly causal past outcomes (< week)."""
    if isinstance(week, bool) or not isinstance(week, (int, np.integer)) or int(week) < 0:
        return None, f"invalid replan week: {week!r}", []
    week_int = int(week)

    if isinstance(replan_every, bool) or not isinstance(replan_every, (int, np.integer)) or int(replan_every) < 1:
        return None, f"invalid replan_every: {replan_every!r}", []

    if not _is_valid_finite_float(order_cost):
        return None, f"invalid order_cost: {order_cost!r}", []
    if not _is_valid_finite_float(holding_rate, strictly_positive=True):
        return None, f"invalid holding_rate (must be > 0 and finite): {holding_rate!r}", []
    if not _is_valid_finite_float(shortage_penalty_rate):
        return None, f"invalid shortage_penalty_rate: {shortage_penalty_rate!r}", []
    if weeks_remaining is not None and not _is_valid_finite_float(weeks_remaining):
        return None, f"invalid weeks_remaining: {weeks_remaining!r}", []

    if world is None or not getattr(world, "skus", None) or not getattr(world, "suppliers", None):
        return None, "world must define non-empty skus and suppliers", []

    n_skus = len(world.skus)
    n_sup = len(world.suppliers)
    seen_ids: set[str] = set()
    for s in world.skus:
        try:
            sku_id = s.sku
            unit_cost = s.unit_cost
            price = s.price
            sup_idx = s.supplier_idx
        except AttributeError:
            return None, "malformed sku object in world.skus", []
        if not isinstance(sku_id, str) or not sku_id.strip():
            return None, f"invalid sku identifier: {sku_id!r}", []
        if sku_id in seen_ids:
            return None, f"duplicate sku identifier: {sku_id!r}", []
        seen_ids.add(sku_id)
        if not _is_valid_finite_float(unit_cost, strictly_positive=True):
            return None, f"invalid unit_cost for {sku_id}: {unit_cost!r}", []
        if not _is_valid_finite_float(price):
            return None, f"invalid price for {sku_id}: {price!r}", []
        if isinstance(sup_idx, bool) or not isinstance(sup_idx, (int, np.integer)):
            return None, f"invalid supplier_idx for {sku_id}: {sup_idx!r}", []
        if not (0 <= int(sup_idx) < n_sup):
            return None, f"invalid supplier_idx for {sku_id}: {sup_idx!r}", []

    for sup in world.suppliers:
        try:
            sup_name = sup.name
            promised_lw = sup.promised_lead_weeks
        except AttributeError:
            return None, "malformed supplier object in world.suppliers", []
        if not _is_valid_finite_float(promised_lw):
            return None, f"invalid promised_lead_weeks for {sup_name}: {promised_lw!r}", []

    # Strictly causal slice: inspect ONLY outcomes[:week] with o.week < week.
    if outcomes is None:
        return None, "outcomes cannot be None", []
    try:
        sliced = list(outcomes[:week_int])
    except TypeError:
        return None, "outcomes is not sliceable", []

    past_raw: list[WeekOutcome] = []
    for o in sliced:
        wk_val = getattr(o, "week", None)
        if isinstance(wk_val, bool) or not isinstance(wk_val, (int, np.integer)):
            return None, f"invalid outcome week: {wk_val!r}", []
        wk_int = int(wk_val)
        if wk_int < 0:
            return None, f"negative outcome week: {wk_int!r}", []
        if wk_int < week_int:
            past_raw.append(o)

    past = sorted(past_raw, key=lambda o: int(o.week))

    if not past:
        return {"empty": np.array([1.0])}, None, []

    sold_rows: list[np.ndarray] = []
    oh_rows: list[np.ndarray] = []
    ord_rows: list[np.ndarray] = []
    rec_rows: list[np.ndarray] = []

    for o in past:
        wk_lbl = getattr(o, "week", "?")
        for field_name, target_list in (
            ("sold", sold_rows),
            ("on_hand_end", oh_rows),
            ("ordered", ord_rows),
            ("received", rec_rows),
        ):
            try:
                arr = np.asarray(getattr(o, field_name), dtype=float)
            except (AttributeError, TypeError, ValueError):
                return None, f"corrupt outcome field {field_name} at week {wk_lbl}", []
            if arr.shape != (n_skus,):
                return None, f"outcome week {wk_lbl} {field_name} shape mismatch: {arr.shape}", []
            if not np.all(np.isfinite(arr)) or np.any(arr < 0.0):
                return None, f"non-finite or negative value in outcome week {wk_lbl} {field_name}", []
            target_list.append(arr)

    mats = {
        "sold": np.stack(sold_rows, axis=1),
        "on_hand_end": np.stack(oh_rows, axis=1),
        "ordered": np.stack(ord_rows, axis=1),
        "received": np.stack(rec_rows, axis=1),
    }
    return mats, None, past


def _uncensor_series(sold_row: np.ndarray, oh_row: np.ndarray, uncensor: bool) -> np.ndarray:
    """Delegate observable on_hand_end <= 0 uncensoring to cost_trained_policy."""
    mask = (oh_row <= 0.0) if uncensor else None
    y_clean, _ = uncensor_stockout_series(sold_row, mask)
    return y_clean


def _infer_supplier_slippage(
    world: World,
    past: Sequence[WeekOutcome],
    week: int,
) -> tuple[list[list[float]], list[list[float]]]:
    """Infer strictly causal supplier delivery slippage from past ordered vs received.

    Matches receipts against open orders using exact-quantity matching first (to
    preserve order timing when distinct quantities cross in transit) and FIFO
    fallback otherwise. Also records right-censored slippage lower bounds for
    open orders whose elapsed age already exceeds ``promised_lead_weeks``.
    """
    n_sup = len(world.suppliers)
    completed_slips: list[list[float]] = [[] for _ in range(n_sup)]
    censored_slips: list[list[float]] = [[] for _ in range(n_sup)]

    for i, sku in enumerate(world.skus):
        sup_idx = int(sku.supplier_idx)
        promised = float(world.suppliers[sup_idx].promised_lead_weeks)
        open_orders: list[list[float]] = []  # [order_week, remaining_qty]

        for o in past:
            t_cur = int(o.week)
            rec = float(o.received[i])
            if rec > 1e-9 and open_orders:
                matched_exact = False
                for idx, (t_ord, q_rem) in enumerate(open_orders):
                    if abs(q_rem - rec) <= 1e-4:
                        slip = max(0.0, float(t_cur - t_ord) - promised)
                        completed_slips[sup_idx].append(slip)
                        open_orders.pop(idx)
                        matched_exact = True
                        break
                if not matched_exact:
                    rem = rec
                    while rem > 1e-9 and open_orders:
                        t_ord, q_rem = open_orders[0]
                        take = min(rem, q_rem)
                        slip = max(0.0, float(t_cur - t_ord) - promised)
                        completed_slips[sup_idx].append(slip)
                        if q_rem - take <= 1e-6:
                            open_orders.pop(0)
                        else:
                            open_orders[0][1] = q_rem - take
                        rem -= take

            ord_qty = float(o.ordered[i])
            if ord_qty > 1e-9:
                open_orders.append([float(t_cur), ord_qty])

        for t_ord, _ in open_orders:
            min_slip = float(week - t_ord) - promised
            if min_slip > 0.0:
                censored_slips[sup_idx].append(min_slip)

    return completed_slips, censored_slips


def _effective_hazard_rate(weeks_remaining: float | None) -> float:
    if weeks_remaining is None:
        return _DEFAULT_CAPITAL_HAZARD_RATE
    # Smoothly tighten capital hazard only when remaining horizon is finite and shorter than 20w
    return max(_DEFAULT_CAPITAL_HAZARD_RATE, 1.0 / max(float(weeks_remaining), 1.0))


def _pinball_policy_for_sku(
    unit_cost: float,
    price: float,
    promised_lead: float,
    y: np.ndarray,
    obs_slips: Sequence[float],
    cens_slips: Sequence[float],
    *,
    order_cost: float,
    holding_rate: float,
    shortage_penalty_rate: float,
    weeks_remaining: float | None,
    use_pinball_refine: bool = True,
    use_price_fractile: bool = True,
    use_slippage_model: bool = True,
    use_capital_hazard: bool = True,
) -> tuple[float, float, float]:
    """Delegate asymmetric pinball policy sizing to ``src.cost_trained_policy``."""
    eff_hazard = _effective_hazard_rate(weeks_remaining)
    lead_slips: list[float] | None = (
        list(_PRIOR_SLIPPAGE_WEEKS) + list(obs_slips) + list(cens_slips)
        if use_slippage_model
        else None
    )
    review_period = 1.0 if use_slippage_model else 0.0
    res = size_cost_trained_pinball(
        y,
        unit_cost=unit_cost,
        unit_price=price,
        lead_time_periods=promised_lead,
        review_period=review_period,
        order_cost=order_cost,
        holding_rate=holding_rate,
        shortage_penalty_rate=shortage_penalty_rate,
        capital_hazard_rate=eff_hazard,
        periods_per_year=WEEKS_PER_YEAR,
        lead_slippages=lead_slips,
        stocked_out_mask=None,
        weeks_remaining=None,
        use_price_fractile=use_price_fractile,
        use_capital_hazard=use_capital_hazard,
        use_pinball_refine=use_pinball_refine,
    )
    return res.reorder_point, res.order_quantity, res.demand_forecast


def _apply_horizon_cap(
    rop: float,
    oup: float,
    level: float,
    weeks_remaining: float | None,
) -> tuple[float, float]:
    """Optional explicit remaining-horizon cap when caller passes weeks_remaining."""
    if weeks_remaining is None:
        return rop, oup
    rem_demand = max(0.0, float(level) * float(weeks_remaining))
    capped_rop = min(rop, rem_demand)
    capped_oup = max(capped_rop, min(oup, rem_demand))
    return capped_rop, capped_oup


def _erm_policy_for_sku(
    world: World,
    past: Sequence[WeekOutcome],
    sku_idx: int,
    y_full: np.ndarray,
    slips_all: list[list[float]],
    cens_all: list[list[float]],
    *,
    replan_every: int,
    order_cost: float,
    holding_rate: float,
    shortage_penalty_rate: float,
    weeks_remaining: float | None,
) -> tuple[float, float, float]:
    """Direct Decision-Loss ERM (surrogate SPO) over past observable weeks [0..week-1]."""
    sku = world.skus[sku_idx]
    sup_idx = int(sku.supplier_idx)
    promised = float(world.suppliers[sup_idx].promised_lead_weeks)
    slips_i = slips_all[sup_idx]
    cens_i = cens_all[sup_idx]

    r_now, q_now, level_now = _pinball_policy_for_sku(
        float(sku.unit_cost),
        float(sku.price),
        promised,
        y_full,
        slips_i,
        cens_i,
        order_cost=order_cost,
        holding_rate=holding_rate,
        shortage_penalty_rate=shortage_penalty_rate,
        weeks_remaining=weeks_remaining,
        use_pinball_refine=False,
    )
    n = int(y_full.size)
    if r_now <= 0.0 or n < 8:
        rop_c, oup_c = _apply_horizon_cap(r_now, r_now + q_now, level_now, weeks_remaining)
        return rop_c, oup_c, level_now

    # Precompute causal historical analytical priors at past replan ticks t < n.
    priors_r = np.zeros(n, dtype=float)
    priors_q = np.zeros(n, dtype=float)
    r_t, q_t = r_now, q_now
    for t in range(4, n):
        if t == 4 or t % replan_every == 0:
            r_t, q_t, _ = _pinball_policy_for_sku(
                float(sku.unit_cost),
                float(sku.price),
                promised,
                y_full[:t],
                slips_i,
                cens_i,
                order_cost=order_cost,
                holding_rate=holding_rate,
                shortage_penalty_rate=shortage_penalty_rate,
                weeks_remaining=None,
                use_pinball_refine=False,
            )
        priors_r[t] = r_t
        priors_q[t] = q_t

    all_slips = list(_PRIOR_SLIPPAGE_WEEKS) + list(slips_i) + list(cens_i)
    sl_hi = int(round(float(np.quantile(all_slips, 0.85))))
    sl_mid = int(round(float(np.mean(all_slips))))
    lead_modes = ((0, 0.55), (1, 0.30), (2, 0.15))

    unit_cost = float(sku.unit_cost)
    h_w = unit_cost * holding_rate / WEEKS_PER_YEAR
    p_short = float(sku.price) * shortage_penalty_rate
    salvage_frac = 0.90

    init_oh = max(
        0.0,
        float(past[0].on_hand_end[sku_idx]) + float(past[0].sold[sku_idx]) - float(past[0].received[sku_idx]),
    )
    start_t = 4
    oh_warm = init_oh
    for t in range(start_t):
        oh_warm = max(0.0, oh_warm - min(oh_warm, float(y_full[t])))

    n_eval = n - start_t
    avg_wk_cost = max(1.0, float(np.mean(y_full)) * unit_cost)
    reg_coeff = (6.0 / float(max(1, n_eval))) * avg_wk_cost * float(n_eval)
    promised_int = int(round(promised))
    max_w = n + promised_int + max(sl_hi, sl_mid) + 4
    rem_weeks = np.maximum(1.0, float(n) - np.arange(n, dtype=float))
    priors_q_safe = np.maximum(priors_q / max(level_now, 1e-3), 1.0)
    mode_weights = np.array([w for _, w in lead_modes], dtype=float)
    n_modes = len(lead_modes)
    lead_sched = np.array(
        [
            [
                max(
                    1,
                    promised_int
                    if mode == 0
                    else (promised_int + (sl_hi if (t % 3 == 0) else 0) if mode == 1 else promised_int + sl_mid),
                )
                for t in range(n)
            ]
            for mode, _ in lead_modes
        ],
        dtype=int,
    )

    def _rollout_loss_vec(m_rops: np.ndarray, m_bats: np.ndarray) -> np.ndarray:
        k_cnt = len(m_rops)
        # Single-point fast scalar path for scipy.optimize.minimize (zero 2D array overhead)
        if k_cnt == 1:
            mr = float(m_rops[0])
            mb = float(m_bats[0])
            total_s = 0.0
            for m_idx in range(n_modes):
                oh_s = oh_warm
                in_tr_s = 0.0
                buf = [0.0] * max_w
                cost_s = 0.0
                sched = lead_sched[m_idx]
                for t in range(start_t, n):
                    rec_s = buf[t]
                    in_tr_s -= rec_s
                    avail_s = oh_s + rec_s
                    pos_s = avail_s + in_tr_s
                    rop_t = mr * float(priors_r[t])
                    if pos_s <= rop_t:
                        oup_t = rop_t + mb * float(priors_q[t])
                        ord_q = oup_t - pos_s
                        if ord_q > 1e-9:
                            buf[t + int(sched[t])] += ord_q
                            in_tr_s += ord_q
                            cover_w = max(1.0, mb * float(priors_q_safe[t]))
                            frac = min(1.0, float(rem_weeks[t]) / cover_w)
                            cost_s += ord_q * unit_cost + order_cost * frac
                    y_t = float(y_full[t])
                    sold_s = avail_s if avail_s < y_t else y_t
                    short_s = y_t - sold_s
                    oh_s = avail_s - sold_s
                    cost_s += oh_s * h_w + short_s * p_short
                cost_s -= salvage_frac * unit_cost * (oh_s + in_tr_s)
                total_s += float(mode_weights[m_idx]) * cost_s
            reg_s = reg_coeff * ((mr - 1.0) ** 2 + (mb - 1.0) ** 2)
            return np.array([total_s + reg_s], dtype=float)

        # Batched vectorized evaluation over (n_modes, k_cnt) for grid search
        mr_b = np.broadcast_to(m_rops[None, :], (n_modes, k_cnt))
        mb_b = np.broadcast_to(m_bats[None, :], (n_modes, k_cnt))
        oh = np.full((n_modes, k_cnt), oh_warm, dtype=float)
        arr_buf = np.zeros((n_modes, k_cnt, max_w), dtype=float)
        in_tr = np.zeros((n_modes, k_cnt), dtype=float)
        cost_m = np.zeros((n_modes, k_cnt), dtype=float)
        mode_idx = np.arange(n_modes, dtype=int)[:, None]
        k_idx = np.arange(k_cnt, dtype=int)[None, :]

        for t in range(start_t, n):
            rec = arr_buf[:, :, t]
            in_tr = in_tr - rec
            avail = oh + rec
            pos = avail + in_tr

            rop_t = mr_b * priors_r[t]
            oup_t = rop_t + mb_b * priors_q[t]
            ord_qty = np.where(pos <= rop_t, np.maximum(0.0, oup_t - pos), 0.0)
            has_ord = ord_qty > 1e-9

            if np.any(has_ord):
                arr_t = t + lead_sched[:, t][:, None]
                np.add.at(arr_buf, (mode_idx, k_idx, arr_t), ord_qty)
                in_tr = in_tr + ord_qty
                cover_w = np.maximum(1.0, mb_b * priors_q_safe[t])
                frac_in_win = np.minimum(1.0, rem_weeks[t] / cover_w)
                cost_m += ord_qty * unit_cost + np.where(has_ord, order_cost * frac_in_win, 0.0)

            y_t = float(y_full[t])
            sold_t = np.minimum(avail, y_t)
            short_t = np.maximum(0.0, y_t - avail)
            oh = avail - sold_t
            cost_m += oh * h_w + short_t * p_short

        cost_m -= salvage_frac * unit_cost * (oh + in_tr)
        total = mode_weights @ cost_m
        reg = reg_coeff * ((m_rops - 1.0) ** 2 + (m_bats - 1.0) ** 2)
        return total + reg

    mr_grid = np.linspace(_ERM_ROP_BOUNDS[0], _ERM_ROP_BOUNDS[1], 7)
    mb_grid = np.linspace(_ERM_BATCH_BOUNDS[0], _ERM_BATCH_BOUNDS[1], 7)
    g_r, g_b = np.meshgrid(mr_grid, mb_grid)
    vals = _rollout_loss_vec(g_r.ravel(), g_b.ravel())
    best_idx = int(np.argmin(vals))
    x0 = np.array([float(g_r.ravel()[best_idx]), float(g_b.ravel()[best_idx])], dtype=float)

    def _scalar_obj(x: np.ndarray) -> float:
        mr = float(np.clip(x[0], _ERM_ROP_BOUNDS[0], _ERM_ROP_BOUNDS[1]))
        mb = float(np.clip(x[1], _ERM_BATCH_BOUNDS[0], _ERM_BATCH_BOUNDS[1]))
        return float(_rollout_loss_vec(np.array([mr]), np.array([mb]))[0])

    opt = minimize(
        _scalar_obj,
        x0=x0,
        method="Nelder-Mead",
        bounds=[_ERM_ROP_BOUNDS, _ERM_BATCH_BOUNDS],
        options={"maxfev": 20, "xatol": 0.01, "fatol": 2.0},
    )
    mr_opt = float(np.clip(opt.x[0], _ERM_ROP_BOUNDS[0], _ERM_ROP_BOUNDS[1]))
    mb_opt = float(np.clip(opt.x[1], _ERM_BATCH_BOUNDS[0], _ERM_BATCH_BOUNDS[1]))

    r_fin = max(0.0, mr_opt * r_now)
    s_fin = max(r_fin, r_fin + mb_opt * q_now)
    rop_c, oup_c = _apply_horizon_cap(r_fin, s_fin, level_now, weeks_remaining)
    return rop_c, oup_c, level_now


def _build_guided_and_finalize(
    world: World,
    n_obs: int,
    completed_slips: list[list[float]],
    rop: dict[str, float],
    oup: dict[str, float],
    forecast: dict[str, float],
    lane_name: str,
    uncensor: bool,
    week: int,
    *,
    min_periods: int = 1,
    provisional_fallback: bool = False,
) -> tuple[Policy, GuidedOutcome]:
    """Verify policy targets + GuidedOutcome (LAW_4 gate) before returning."""
    for s in world.skus:
        if s.sku not in rop or s.sku not in oup:
            return _fail_closed(f"missing policy target for {s.sku}")
        r_val = float(rop[s.sku])
        u_val = float(oup[s.sku])
        f_val = float(forecast.get(s.sku, 0.0))
        if not (math.isfinite(r_val) and math.isfinite(u_val) and math.isfinite(f_val)):
            return _fail_closed(f"non-finite policy target produced for {s.sku}")
        if r_val < 0.0 or u_val < r_val or f_val < 0.0:
            return _fail_closed(
                f"invalid policy ordering for {s.sku}: rop={r_val}, oup={u_val}"
            )

    n_completed = sum(len(v) for v in completed_slips)
    conf = min(0.95, 0.50 + 0.35 * min(1.0, float(n_obs) / 12.0) + (0.10 if n_completed > 0 else 0.0))
    residuals: list[Residual] = []
    if provisional_fallback:
        conf = min(conf, 0.55)
        residuals.append(
            Residual(
                description=(
                    f"History shorter than min_periods={min_periods} ({n_obs} weeks); "
                    "provisional cover applied without safety buffer or batch."
                ),
                risk_if_skipped="Provisional cover matches mean risk-period demand only.",
            )
        )
    elif n_completed == 0:
        residuals.append(
            Residual(
                description="Supplier delivery slippage not yet observed from completed receipts; conservative prior applied.",
                risk_if_skipped="Promised lead time may understate true transit variability.",
            )
        )

    summary = (
        f"{lane_name}(week={week}, uncensor={uncensor}): staged policy for "
        f"{len(world.skus)} SKUs over {n_obs} causal week(s)."
    )
    if n_obs < 4:
        opts = [
            ExecutionOption(
                label=f"{lane_name}_prior_shrunk",
                summary="Apply shrunk short-history policy with conservative lead-time buffer.",
                score=round(conf, 4),
                recommended=True,
                action="apply_policy",
                tradeoffs="Limited history (<4 weeks); relies on Bayesian dispersion prior.",
            ),
            ExecutionOption(
                label="hold_orders_until_week4",
                summary="Defer replenishment until 4 weekly observations accumulate.",
                score=round(max(0.1, conf - 0.15), 4),
                recommended=False,
                action="hold_orders",
                tradeoffs="Zero procurement spend now, higher short-term stockout risk.",
            ),
        ]
        guided = as_options(summary=summary, options=opts, confidence=conf, residuals=residuals)
    else:
        guided = as_executed(summary=summary, confidence=conf, residuals=residuals)

    issues = verify_guided(guided)
    if issues:
        return _fail_closed(f"LAW_4 GuidedOutcome verification failed: {'; '.join(issues)}")

    announced = bool(residuals) or guided.status in BLOCKING_GUIDED
    policy = Policy(
        reorder_point=rop,
        order_up_to=oup,
        announced=announced,
        note=summary,
        status="ok",
        forecast=forecast,
    )
    return policy, guided


def _run_lane(
    world: World,
    outcomes: Sequence[WeekOutcome],
    week: int,
    *,
    mode: str,
    uncensor: bool,
    order_cost: float,
    holding_rate: float,
    shortage_penalty_rate: float,
    replan_every: int,
    weeks_remaining: float | None,
    use_price_fractile: bool = True,
    use_slippage_model: bool = True,
    use_capital_hazard: bool = True,
    min_periods: int = 1,
) -> tuple[Policy, GuidedOutcome]:
    for flag_name, flag_val in (
        ("uncensor", uncensor),
        ("use_price_fractile", use_price_fractile),
        ("use_slippage_model", use_slippage_model),
        ("use_capital_hazard", use_capital_hazard),
    ):
        if not isinstance(flag_val, (bool, np.bool_)):
            return _fail_closed(f"invalid boolean flag {flag_name}: {flag_val!r}")
    if isinstance(min_periods, bool) or not isinstance(min_periods, (int, np.integer)) or int(min_periods) < 1:
        return _fail_closed(f"invalid min_periods (must be int >= 1): {min_periods!r}")
    min_periods_int = int(min_periods)

    mats, err, past = _validate_and_extract(
        world,
        outcomes,
        week,
        order_cost,
        holding_rate,
        shortage_penalty_rate,
        replan_every,
        weeks_remaining,
    )
    if err is not None or mats is None:
        return _fail_closed(err or "validation failure")

    if "empty" in mats:
        return _needs_data_outcome(int(week), "No strictly past weeks available to size replenishment policy.")

    sold_mat = mats["sold"]
    oh_mat = mats["on_hand_end"]
    if mode == "pinball" and not use_slippage_model:
        completed_slips = [[] for _ in world.suppliers]
        censored_slips = [[] for _ in world.suppliers]
    else:
        completed_slips, censored_slips = _infer_supplier_slippage(world, past, int(week))

    rop: dict[str, float] = {}
    oup: dict[str, float] = {}
    forecast: dict[str, float] = {}
    provisional_fallback = mode == "pinball" and len(past) < min_periods_int

    for i, sku in enumerate(world.skus):
        y_i = _uncensor_series(sold_mat[i], oh_mat[i], uncensor=bool(uncensor))
        if mode == "pinball":
            sup_idx = int(sku.supplier_idx)
            promised = float(world.suppliers[sup_idx].promised_lead_weeks)
            if provisional_fallback:
                mean_y = max(0.0, float(np.mean(y_i)))
                cover = mean_y * (promised + 1.0)
                r_fin, u_fin = _apply_horizon_cap(cover, cover, mean_y, weeks_remaining)
                level = mean_y
            else:
                r_val, q_batch, level = _pinball_policy_for_sku(
                    float(sku.unit_cost),
                    float(sku.price),
                    promised,
                    y_i,
                    completed_slips[sup_idx],
                    censored_slips[sup_idx],
                    order_cost=float(order_cost),
                    holding_rate=float(holding_rate),
                    shortage_penalty_rate=float(shortage_penalty_rate),
                    weeks_remaining=weeks_remaining,
                    use_pinball_refine=True,
                    use_price_fractile=bool(use_price_fractile),
                    use_slippage_model=bool(use_slippage_model),
                    use_capital_hazard=bool(use_capital_hazard),
                )
                r_fin, u_fin = _apply_horizon_cap(r_val, r_val + q_batch, level, weeks_remaining)
        else:
            r_fin, u_fin, level = _erm_policy_for_sku(
                world,
                past,
                i,
                y_i,
                completed_slips,
                censored_slips,
                replan_every=int(replan_every),
                order_cost=float(order_cost),
                holding_rate=float(holding_rate),
                shortage_penalty_rate=float(shortage_penalty_rate),
                weeks_remaining=weeks_remaining,
            )
        rop[sku.sku] = float(r_fin)
        oup[sku.sku] = float(u_fin)
        forecast[sku.sku] = float(level)

    lane_name = "dfl_pinball" if mode == "pinball" else "dfl_erm"
    return _build_guided_and_finalize(
        world,
        len(past),
        completed_slips,
        rop,
        oup,
        forecast,
        lane_name,
        bool(uncensor),
        int(week),
        min_periods=min_periods_int,
        provisional_fallback=provisional_fallback,
    )


def plan_dfl_pinball(
    world: World,
    outcomes: Sequence[WeekOutcome],
    week: int,
    *,
    uncensor: bool = False,
    order_cost: float = 75.0,
    holding_rate: float = 0.25,
    shortage_penalty_rate: float = 1.0,
    replan_every: int = 4,
    weeks_remaining: float | None = None,
    use_price_fractile: bool = True,
    use_slippage_model: bool = True,
    use_capital_hazard: bool = True,
    min_periods: int = 1,
) -> tuple[Policy, GuidedOutcome]:
    """Asymmetric pinball-loss quantile forecast & economic policy per SKU."""
    return _run_lane(
        world,
        outcomes,
        week,
        mode="pinball",
        uncensor=uncensor,
        order_cost=order_cost,
        holding_rate=holding_rate,
        shortage_penalty_rate=shortage_penalty_rate,
        replan_every=replan_every,
        weeks_remaining=weeks_remaining,
        use_price_fractile=use_price_fractile,
        use_slippage_model=use_slippage_model,
        use_capital_hazard=use_capital_hazard,
        min_periods=min_periods,
    )


def plan_dfl_erm(
    world: World,
    outcomes: Sequence[WeekOutcome],
    week: int,
    *,
    uncensor: bool = False,
    order_cost: float = 75.0,
    holding_rate: float = 0.25,
    shortage_penalty_rate: float = 1.0,
    replan_every: int = 4,
    weeks_remaining: float | None = None,
) -> tuple[Policy, GuidedOutcome]:
    """Direct Decision-Loss ERM (surrogate SPO) over strictly past rolling weeks."""
    return _run_lane(
        world,
        outcomes,
        week,
        mode="erm",
        uncensor=uncensor,
        order_cost=order_cost,
        holding_rate=holding_rate,
        shortage_penalty_rate=shortage_penalty_rate,
        replan_every=replan_every,
        weeks_remaining=weeks_remaining,
    )
