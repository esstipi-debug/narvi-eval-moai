"""Right-censored lead-time survival & order-crossover control (Candidate #1 v3).

Implements the pre-registered deterministic estimator
``2026-12-01-candidato1-v3-lost-sales-cola-pesada-preregistro.md`` combining:
1. ERP timestamp hygiene and competing-risks heavy-tail zombie guards (explicit
   cancel filtering plus dimensionless ``max(3.5 * median, 1.75 * p95)`` cap).
2. Fail-closed activation gate (``open_po_frac >= 0.15`` or
   ``empirical_crossover_rate > 0.15`` over the causal lookback window).
3. Discrete Kaplan-Meier right-censored survival estimation with Efron tail closure,
   mapped to Robinson-Bradley-Thomas (2001) conditional effective lead time ``L_eff``.
4. Autocorrelation-adjusted Tong Wang (arXiv:2611.36852v1, Prop. 3 / Eq. 11)
   damped order-up-to policy explicitly scoped to ``regime='lost_sales'``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

import numpy as np
from scipy.special import ndtr, ndtri

DEFAULT_WINDOW = 80
DEFAULT_MIN_CLOSED = 12
DEFAULT_ACTIVATION_THRESHOLD = 0.15
DEFAULT_ZOMBIE_MEDIAN_MULT = 3.5
DEFAULT_ZOMBIE_P95_MULT = 1.75
_CANCELED_STATUSES = frozenset({"canceled", "cancelled", "unavailable"})
_SUPPORTED_REGIMES = frozenset({"lost_sales"})
_BISECTION_STEPS = 54  # 2^-54 < 1e-16 relative accuracy for exact scale invariance


@dataclass(frozen=True)
class PurchaseOrderObservation:
    """Single purchase-order record used for causal lead-time survival estimation."""

    placed_period: float | None
    delivered_period: float | None = None
    qty: float = 0.0
    status: str | None = None


@dataclass(frozen=True)
class PipelineLot:
    """Open replenishment lot in transit with its causal placement period."""

    placed_period: float
    qty: float


@dataclass(frozen=True)
class SurvivalLeadTimeResult:
    """Right-censored survival and order-crossover summary at ``current_period``."""

    active: bool
    n_window: int
    n_closed: int
    n_open: int
    n_zombie_dropped: int
    open_po_frac: float
    empirical_crossover_rate: float
    autocorr_r1: float
    closed_mean: float
    closed_std: float
    marg_mean: float
    eff_mean: float
    eff_std: float
    pmf_marginal: tuple[float, ...]
    pmf_effective: tuple[float, ...]
    theta: tuple[float, ...]
    chi: float
    kappa: float


@dataclass(frozen=True)
class DampedOrderDecision:
    """Output order decision from ``damped_crossover_order``."""

    order_qty: float
    used_survival_policy: bool
    weighted_position: float
    base_stock_effective: float
    target_weighted: float
    kappa: float
    chi: float


def kaplan_meier_pmf(
    obs_times: Sequence[int] | np.ndarray,
    events: Sequence[int] | np.ndarray,
    max_lead_time: int,
) -> np.ndarray:
    """Compute discrete Kaplan-Meier PMF over ``0..max_lead_time`` with Efron tail closure."""
    if max_lead_time < 1:
        raise ValueError("max_lead_time must be >= 1")
    obs = np.asarray(obs_times, dtype=int)
    ev = np.asarray(events, dtype=int)
    if obs.shape != ev.shape:
        raise ValueError("obs_times and events must have identical shape")
    if len(obs) == 0 or int(np.sum(ev)) == 0:
        pmf = np.zeros(max_lead_time + 1, dtype=float)
        pmf[min(2, max_lead_time)] = 1.0
        return pmf

    obs_c = np.clip(obs, 1, max_lead_time)
    cnt_all = np.bincount(obs_c, minlength=max_lead_time + 1).astype(float)
    cnt_ev = np.bincount(obs_c, weights=ev, minlength=max_lead_time + 1).astype(float)
    n_risk = np.cumsum(cnt_all[::-1])[::-1]

    haz = np.where(n_risk > 0.0, cnt_ev / np.maximum(n_risk, 1.0), 0.0)
    haz = np.clip(haz, 0.0, 1.0)
    surv = np.ones(max_lead_time + 1, dtype=float)
    surv[1:] = np.cumprod(1.0 - haz[1:])

    pmf = np.zeros(max_lead_time + 1, dtype=float)
    pmf[1] = max(0.0, 1.0 - surv[1])
    if max_lead_time >= 2:
        pmf[2:] = np.maximum(0.0, surv[1:-1] - surv[2:])
    # Efron tail closure assigns unresolved survival probability to the longest observed horizon.
    tail_idx = min(max_lead_time, max(1, int(obs_c.max())))
    pmf[tail_idx] += max(0.0, 1.0 - float(pmf.sum()))
    total = float(pmf.sum())
    return pmf / total if total > 0.0 else pmf


def _causal_autocorr_r1(closed_lead_times: np.ndarray) -> float:
    if len(closed_lead_times) < 8:
        return 0.0
    x = closed_lead_times.astype(float)
    c0 = x[:-1] - float(x[:-1].mean())
    c1 = x[1:] - float(x[1:].mean())
    denom = math.sqrt(float(np.dot(c0, c0)) * float(np.dot(c1, c1)))
    if denom <= 1e-12:
        return 0.0
    return float(np.clip(np.dot(c0, c1) / denom, -1.0, 1.0))


def _empirical_crossover_rate(placed: np.ndarray, arrived: np.ndarray) -> float:
    n = len(placed)
    if n < 2:
        return 0.0
    order = np.argsort(placed, kind="mergesort")
    p_s = placed[order]
    a_s = arrived[order]
    suf_min = np.minimum.accumulate(a_s[::-1])[::-1]
    overtaken = 0
    pairs = 0
    j = 0
    for i in range(n - 1):
        while j < n and p_s[j] <= p_s[i]:
            j += 1
        if j >= n:
            break
        pairs += 1
        if float(suf_min[j]) < float(a_s[i]) - 1e-9:
            overtaken += 1
    return overtaken / max(1, pairs)


def _tong_wang_params(pmf: np.ndarray, autocorr_r1: float) -> tuple[np.ndarray, float, float]:
    max_l = len(pmf) - 1
    surv_ge = np.cumsum(pmf[::-1])[::-1]
    theta = np.ones(max_l + 1, dtype=float)
    for k in range(1, max_l + 1):
        sk = float(surv_ge[k])
        if sk > 1e-12:
            theta[k] = float(np.dot(pmf[k:], surv_ge[: max_l - k + 1]) / sk)
    chi_iid = float(np.dot(1.0 - theta[1:], surv_ge[1:]))

    # Dampen overtaking probability when positive AR(1) persistence synchronizes consecutive orders.
    rho_eff = 1.0 - float(np.clip(autocorr_r1, 0.0, 0.95))
    theta[1:] = 1.0 - rho_eff * (1.0 - theta[1:])
    chi = rho_eff * chi_iid
    kappa = (1.0 + chi) / (1.0 + 2.0 * chi)
    return theta, chi, kappa


def _effective_pmf_from_km(
    placed: np.ndarray,
    arrived: np.ndarray,
    events: np.ndarray,
    current_period: float,
    pmf_marg: np.ndarray,
    max_l: int,
) -> np.ndarray:
    vals = np.arange(max_l + 1, dtype=float)
    cond_expected = np.zeros(max_l + 1, dtype=float)
    for age in range(1, max_l + 1):
        tail_prob = float(pmf_marg[age:].sum())
        if tail_prob > 1e-12:
            cond_expected[age] = float(np.dot(vals[age:], pmf_marg[age:]) / tail_prob)
        else:
            cond_expected[age] = float(age)

    ages = np.clip(np.rint(current_period - placed), 1, max_l).astype(int)
    expected_arrival = np.where(events == 1, arrived, placed + cond_expected[ages])
    order = np.argsort(placed, kind="mergesort")
    p_sorted = placed[order]
    a_sorted = np.sort(expected_arrival[order])
    l_eff = np.clip(np.rint(a_sorted - p_sorted).astype(int), 1, max_l)
    counts = np.bincount(l_eff, minlength=max_l + 1).astype(float)
    total = float(counts.sum())
    return counts / total if total > 0.0 else pmf_marg.copy()


def _extract_causal_window(
    orders: Sequence[PurchaseOrderObservation],
    current_period: float,
    window: int,
) -> list[tuple[float, float, int]]:
    causal_rows: list[tuple[float, float, int]] = []
    for po in orders:
        if po.placed_period is None or not math.isfinite(po.placed_period) or po.placed_period > current_period:
            continue
        is_explicit_cancel = (po.status or "").strip().lower() in _CANCELED_STATUSES
        del_p = po.delivered_period
        if del_p is not None and math.isfinite(del_p) and del_p <= current_period:
            if del_p >= po.placed_period:
                causal_rows.append((float(po.placed_period), float(del_p), 1))
        elif not is_explicit_cancel:
            causal_rows.append((float(po.placed_period), float(current_period), 0))
    causal_rows.sort(key=lambda r: r[0])
    return causal_rows[-window:]


def _apply_heavy_tail_zombie_guard(
    recent: list[tuple[float, float, int]],
    current_period: float,
    zombie_median_mult: float,
    zombie_p95_mult: float,
) -> tuple[list[tuple[float, float, int]], int]:
    closed_lts = [max(1, int(round(arr - pl))) for (pl, arr, ev) in recent if ev == 1]
    if not closed_lts:
        return recent, 0
    med = float(np.median(closed_lts))
    p95 = float(np.quantile(closed_lts, 0.95))
    zombie_cap = max(zombie_median_mult * med, zombie_p95_mult * p95)
    filtered: list[tuple[float, float, int]] = []
    n_dropped = 0
    for pl, arr, ev in recent:
        if ev == 0 and zombie_cap > 0.0 and (current_period - pl) > zombie_cap:
            n_dropped += 1
            continue
        filtered.append((pl, arr, ev))
    return filtered, n_dropped


def estimate_survival_lead_time(
    orders: Sequence[PurchaseOrderObservation],
    current_period: float,
    *,
    window: int = DEFAULT_WINDOW,
    min_closed: int = DEFAULT_MIN_CLOSED,
    activation_threshold: float = DEFAULT_ACTIVATION_THRESHOLD,
    zombie_median_mult: float = DEFAULT_ZOMBIE_MEDIAN_MULT,
    zombie_p95_mult: float = DEFAULT_ZOMBIE_P95_MULT,
) -> SurvivalLeadTimeResult:
    """Estimate right-censored KM survival, ``L_eff`` PMF, and damped Tong Wang weights.

    Strictly causal: inspects only ``placed_period <= current_period`` and treats open POs
    using competing-risks heavy-tail zombie cap ``max(3.5*median, 1.75*p95)``.
    """
    if window < 1 or min_closed < 1:
        raise ValueError("window and min_closed must be >= 1")
    if not math.isfinite(current_period):
        raise ValueError("current_period must be finite")

    recent = _extract_causal_window(orders, current_period, window)
    filtered, n_zombie_dropped = _apply_heavy_tail_zombie_guard(
        recent, current_period, zombie_median_mult, zombie_p95_mult
    )

    n_win = len(filtered)
    n_closed = sum(1 for (_, _, ev) in filtered if ev == 1)
    n_open = n_win - n_closed
    open_frac = (n_open / n_win) if n_win > 0 else 0.0

    closed_arr = np.array([max(1, int(round(arr - pl))) for (pl, arr, ev) in filtered if ev == 1], dtype=int)
    closed_pl = np.array([pl for (pl, _, ev) in filtered if ev == 1], dtype=float)
    closed_ar = np.array([arr for (_, arr, ev) in filtered if ev == 1], dtype=float)

    closed_mean = float(closed_arr.mean()) if n_closed > 0 else 0.0
    closed_std = float(closed_arr.std(ddof=1)) if n_closed >= 2 else 0.0
    cross_rate = _empirical_crossover_rate(closed_pl, closed_ar)
    r1 = _causal_autocorr_r1(closed_arr)
    active = (n_closed >= min_closed) and (
        open_frac >= activation_threshold or cross_rate > activation_threshold
    )

    if n_win == 0 or n_closed == 0:
        default_pmf = (0.0, 1.0)
        return SurvivalLeadTimeResult(
            active=False, n_window=n_win, n_closed=n_closed, n_open=n_open,
            n_zombie_dropped=n_zombie_dropped, open_po_frac=open_frac,
            empirical_crossover_rate=cross_rate, autocorr_r1=r1,
            closed_mean=closed_mean, closed_std=closed_std,
            marg_mean=closed_mean, eff_mean=closed_mean, eff_std=closed_std,
            pmf_marginal=default_pmf, pmf_effective=default_pmf,
            theta=(1.0, 1.0), chi=0.0, kappa=1.0,
        )

    placed = np.array([r[0] for r in filtered], dtype=float)
    arrived = np.array([r[1] for r in filtered], dtype=float)
    events = np.array([r[2] for r in filtered], dtype=int)
    obs_times = np.maximum(1, np.rint(arrived - placed).astype(int))
    max_l = max(1, int(obs_times.max()))

    pmf_marg = kaplan_meier_pmf(obs_times, events, max_l)
    pmf_eff = _effective_pmf_from_km(placed, arrived, events, current_period, pmf_marg, max_l)
    theta, chi, kappa = _tong_wang_params(pmf_marg, r1)

    vals = np.arange(max_l + 1, dtype=float)
    marg_mean = float(np.dot(vals, pmf_marg))
    eff_mean = float(np.dot(vals, pmf_eff))
    eff_var = float(np.dot(((vals - eff_mean) ** 2), pmf_eff))

    return SurvivalLeadTimeResult(
        active=active, n_window=n_win, n_closed=n_closed, n_open=n_open,
        n_zombie_dropped=n_zombie_dropped, open_po_frac=open_frac,
        empirical_crossover_rate=cross_rate, autocorr_r1=r1,
        closed_mean=closed_mean, closed_std=closed_std,
        marg_mean=marg_mean, eff_mean=eff_mean, eff_std=math.sqrt(max(0.0, eff_var)),
        pmf_marginal=tuple(float(x) for x in pmf_marg),
        pmf_effective=tuple(float(x) for x in pmf_eff),
        theta=tuple(float(x) for x in theta), chi=chi, kappa=kappa,
    )


def _mixture_quantile(pmf: np.ndarray, mu_d: float, sd_d: float, cr: float) -> float:
    if mu_d <= 0.0 and sd_d <= 0.0:
        return 0.0
    nz = np.where(pmf > 1e-12)[0]
    nz = nz[nz >= 1]
    if len(nz) == 0:
        return max(0.0, mu_d + float(ndtri(cr)) * sd_d)
    p = pmf[nz]
    p = p / float(p.sum())
    m = mu_d * (nz.astype(float) + 1.0)
    s = np.maximum(sd_d * np.sqrt(nz.astype(float) + 1.0), 1e-12)
    lo = 0.0
    z_hi = max(6.0, float(ndtri(min(0.999999, max(0.5, cr)))) + 1.0)
    hi = float(np.max(m + z_hi * s))
    if hi <= 0.0:
        return 0.0
    for _ in range(_BISECTION_STEPS):
        mid = 0.5 * (lo + hi)
        if float(np.dot(p, ndtr((mid - m) / s))) < cr:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def _fallback_order_decision(
    on_hand: float,
    causal_lots: list[PipelineLot],
    demand_mean: float,
    demand_std: float,
    critical_ratio: float,
    survival: SurvivalLeadTimeResult,
    remaining_periods: float | None,
    fallback_lead_mean: float,
    fallback_lead_std: float,
) -> DampedOrderDecision:
    mu_l = survival.closed_mean if survival.n_closed > 0 else float(fallback_lead_mean)
    sd_l = survival.closed_std if survival.n_closed >= 2 else float(fallback_lead_std)
    raw_pos = float(on_hand) + sum(lot.qty for lot in causal_lots)
    if remaining_periods is not None and remaining_periods <= mu_l:
        return DampedOrderDecision(0.0, False, raw_pos, 0.0, 0.0, 1.0, 0.0)
    tau = mu_l + 1.0 if remaining_periods is None else min(float(remaining_periods), mu_l + 1.0)
    sig_x = math.sqrt(max(0.0, tau * (demand_std**2) + (sd_l**2) * (demand_mean**2)))
    s_star = max(0.0, demand_mean * tau + float(ndtri(critical_ratio)) * sig_x)
    if remaining_periods is not None:
        s_star = min(s_star, demand_mean * float(remaining_periods))
    return DampedOrderDecision(
        order_qty=max(0.0, s_star - raw_pos), used_survival_policy=False,
        weighted_position=raw_pos, base_stock_effective=s_star,
        target_weighted=s_star, kappa=1.0, chi=0.0,
    )


def damped_crossover_order(
    on_hand: float,
    pipeline_orders: Sequence[PipelineLot],
    current_period: float,
    demand_mean: float,
    demand_std: float,
    critical_ratio: float,
    survival: SurvivalLeadTimeResult,
    *,
    regime: str = "lost_sales",
    remaining_periods: float | None = None,
    fallback_lead_mean: float = 1.0,
    fallback_lead_std: float = 0.0,
) -> DampedOrderDecision:
    """Compute damped order quantity under explicit ``lost_sales`` survival control."""
    if regime not in _SUPPORTED_REGIMES:
        raise ValueError(f"unsupported regime {regime!r}; survival crossover policy is scoped to 'lost_sales'")
    if demand_mean < 0.0 or demand_std < 0.0:
        raise ValueError("demand_mean and demand_std must be >= 0")
    if not (0.0 < critical_ratio < 1.0):
        raise ValueError("critical_ratio must be strictly in (0, 1)")

    causal_lots = [
        lot for lot in pipeline_orders if lot.qty > 0.0 and lot.placed_period <= current_period
    ]

    if not survival.active:
        return _fallback_order_decision(
            on_hand, causal_lots, demand_mean, demand_std, critical_ratio,
            survival, remaining_periods, fallback_lead_mean, fallback_lead_std,
        )

    theta = survival.theta
    max_idx = len(theta) - 1
    weighted_pipe = sum(
        theta[max(1, min(max_idx, int(round(current_period - lot.placed_period))))] * lot.qty
        for lot in causal_lots
    )
    weighted_pos = float(on_hand) + weighted_pipe

    if remaining_periods is not None and remaining_periods <= survival.eff_mean:
        return DampedOrderDecision(0.0, True, weighted_pos, 0.0, 0.0, survival.kappa, survival.chi)

    pmf_eff = np.asarray(survival.pmf_effective, dtype=float)
    s_eff = _mixture_quantile(pmf_eff, demand_mean, demand_std, critical_ratio)
    if remaining_periods is not None:
        s_eff = min(s_eff, demand_mean * float(remaining_periods))

    # Steady-state alignment preserves target net inventory under damped weighted position.
    s_tw = s_eff + demand_mean * (1.0 / survival.kappa - 1.0 - survival.chi)
    q_order = max(0.0, survival.kappa * (s_tw - weighted_pos))
    return DampedOrderDecision(
        order_qty=q_order, used_survival_policy=True, weighted_position=weighted_pos,
        base_stock_effective=s_eff, target_weighted=s_tw, kappa=survival.kappa, chi=survival.chi,
    )
