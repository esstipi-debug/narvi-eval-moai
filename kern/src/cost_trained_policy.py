"""Pure cost-trained (Decision-Focused Learning) inventory sizing kernel.

Provides distribution-free asymmetric pinball-loss policy sizing directly
against economic shortage cost, holding cost, fixed order cost, and optional
working-capital hazard / finite-horizon caps.

This module is pure analytical domain math (stdlib, numpy, and
``src.quantile_forecasting.pinball_loss`` only) with zero coupling to
``src.simworld``, ``jobs``, ``scm_agent``, or ``nosilo_core``.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from src.quantile_forecasting import pinball_loss

__all__ = [
    "DEFAULT_CAPITAL_HAZARD_RATE",
    "CostTrainedPolicyResult",
    "forecast_level_trend_residuals",
    "size_cost_trained_pinball",
    "uncensor_stockout_series",
]

DEFAULT_CAPITAL_HAZARD_RATE = 0.05


@dataclass(frozen=True)
class CostTrainedPolicyResult:
    """Sized economic policy and forecast statistics for one SKU."""

    reorder_point: float
    order_quantity: float
    order_up_to: float
    safety_stock: float
    demand_forecast: float
    demand_std: float
    critical_fractile: float
    method: str
    uncensored_periods: int
    z_factor: float


def _require_finite_float(value: object, name: str, *, strictly_positive: bool = False) -> float:
    if isinstance(value, (bool, np.bool_)):
        raise ValueError(f"{name} must be a numeric float, got bool {value!r}")
    try:
        v = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a valid finite number, got {value!r}") from exc
    if not math.isfinite(v):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if strictly_positive and v <= 0.0:
        raise ValueError(f"{name} must be strictly positive (> 0), got {v!r}")
    if not strictly_positive and v < 0.0:
        raise ValueError(f"{name} must be non-negative (>= 0), got {v!r}")
    return v


def _validate_series(y: Sequence[float] | np.ndarray) -> np.ndarray:
    try:
        arr = np.asarray(y, dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError("demand series y must be numeric") from exc
    if arr.ndim != 1 or arr.size == 0:
        raise ValueError(f"demand series y must be a non-empty 1D array, got shape {arr.shape}")
    if not np.all(np.isfinite(arr)):
        raise ValueError("demand series y cannot contain NaN or infinite values")
    if np.any(arr < 0.0):
        raise ValueError("demand series y cannot contain negative values")
    return arr.astype(float, copy=True)


def uncensor_stockout_series(
    y: Sequence[float] | np.ndarray,
    stocked_out_mask: Sequence[bool] | np.ndarray | None,
) -> tuple[np.ndarray, int]:
    """Apply ONLY the observable stockout uncensoring rule (on_hand_end <= 0).

    Stocked-out periods are lifted to ``max(sold, mean of non-stockout periods)``.
    If all periods stocked out (no clean reference mean exists), the series is
    returned unchanged with ``uncensored_periods = 0``.
    """
    arr = _validate_series(y)
    if stocked_out_mask is None:
        return arr, 0

    try:
        mask = np.asarray(stocked_out_mask, dtype=bool)
    except (TypeError, ValueError) as exc:
        raise ValueError("stocked_out_mask must be convertible to a boolean array") from exc
    if mask.shape != arr.shape:
        raise ValueError(
            f"stocked_out_mask shape {mask.shape} does not match series shape {arr.shape}"
        )

    clean = ~mask
    if not (np.any(mask) and np.any(clean)):
        return arr, 0

    clean_mean = float(np.mean(arr[clean]))
    uncensored = arr.copy()
    uncensored[mask] = np.maximum(arr[mask], clean_mean)
    n_lifted = int(np.count_nonzero(uncensored > arr))
    return uncensored, n_lifted


def forecast_level_trend_residuals(y: np.ndarray) -> tuple[float, float, np.ndarray]:
    """Causal damped local linear trend + recency-weighted level and residuals."""
    n = int(y.size)
    if n < 6:
        weights = np.exp(0.15 * (np.arange(n, dtype=float) - float(n - 1)))
        weights /= weights.sum()
        level = max(0.0, float(np.sum(weights * y)))
        res = y - float(np.mean(y))
        if n < 2 or float(np.std(res)) < 1e-6:
            if level > 0.0:
                res = np.array([-0.25 * level, -0.10 * level, 0.0, 0.10 * level, 0.25 * level], dtype=float)
            else:
                res = np.zeros(5, dtype=float)
        return level, 0.0, res

    idx = np.arange(n, dtype=float)
    tc = idx - float(n - 1) / 2.0
    denom = float(np.sum(tc**2)) + 3.5 * float(n)
    slope = float(np.sum(tc * (y - float(np.mean(y)))) / denom) if denom > 0.0 else 0.0
    res = y - (float(np.mean(y)) + slope * tc)

    weights = np.exp(0.15 * (idx - float(n - 1)))
    weights /= weights.sum()
    level_end = max(0.0, float(np.sum(weights * (y - slope * (idx - float(n - 1))))))
    if float(np.std(res)) < 1e-6 and level_end > 0.0:
        res = np.array([-0.15 * level_end, -0.05 * level_end, 0.0, 0.05 * level_end, 0.15 * level_end])
    return level_end, slope, res


def _build_risk_samples(
    level: float,
    slope: float,
    res: np.ndarray,
    lead_time_periods: float,
    review_period: float,
    lead_slippages: Sequence[float] | np.ndarray | None,
) -> tuple[np.ndarray, float, float]:
    """Build deterministic empirical risk-period distribution and summary moments."""
    r_grid = np.quantile(res, np.linspace(0.05, 0.95, 11))
    base_risk = float(lead_time_periods) + float(review_period)

    if lead_slippages is not None:
        try:
            slips_arr = np.asarray(list(lead_slippages), dtype=float)
        except (TypeError, ValueError) as exc:
            raise ValueError("lead_slippages must be a finite non-negative numeric sequence") from exc
        if slips_arr.size > 0:
            if not np.all(np.isfinite(slips_arr)) or np.any(slips_arr < 0.0):
                raise ValueError("lead_slippages cannot contain negative or non-finite values")
            taus = np.maximum(1, np.rint(base_risk + slips_arr).astype(int))
        else:
            taus = np.array([max(1, int(round(base_risk)))], dtype=int)
    else:
        taus = np.array([max(1, int(round(base_risk)))], dtype=int)

    max_tau = int(taus.max())
    k_steps = np.arange(1, max_tau + 1, dtype=float)
    weekly_proj = np.maximum(0.0, level + slope * np.minimum(k_steps, 4.0) * 0.7)
    cum_means = np.cumsum(weekly_proj)
    mean_taus = cum_means[taus - 1]
    scales = np.sqrt(taus.astype(float))
    samples = np.maximum(0.0, mean_taus[:, None] + scales[:, None] * r_grid[None, :]).ravel()

    mean_risk = float(np.mean(mean_taus))
    std_risk = float(np.std(samples, ddof=0)) if samples.size > 1 else 0.0
    return samples, mean_risk, std_risk


def size_cost_trained_pinball(
    y: Sequence[float] | np.ndarray,
    *,
    unit_cost: float,
    unit_price: float,
    lead_time_periods: float,
    review_period: float = 1.0,
    order_cost: float = 75.0,
    holding_rate: float = 0.25,
    shortage_penalty_rate: float = 1.0,
    capital_hazard_rate: float = DEFAULT_CAPITAL_HAZARD_RATE,
    periods_per_year: float = 52.0,
    lead_slippages: Sequence[float] | np.ndarray | None = None,
    stocked_out_mask: Sequence[bool] | np.ndarray | None = None,
    weeks_remaining: float | None = None,
    use_price_fractile: bool = True,
    use_capital_hazard: bool = True,
    use_pinball_refine: bool = True,
) -> CostTrainedPolicyResult:
    """Size an economic (s, Q) / (s, S) policy via asymmetric pinball loss."""
    u_cost = _require_finite_float(unit_cost, "unit_cost", strictly_positive=True)
    u_price = _require_finite_float(unit_price, "unit_price")
    lead = _require_finite_float(lead_time_periods, "lead_time_periods")
    rev = _require_finite_float(review_period, "review_period")
    k_ord = _require_finite_float(order_cost, "order_cost")
    h_rate = _require_finite_float(holding_rate, "holding_rate", strictly_positive=True)
    short_rate = _require_finite_float(shortage_penalty_rate, "shortage_penalty_rate")
    cap_haz = _require_finite_float(capital_hazard_rate, "capital_hazard_rate")
    ppy = _require_finite_float(periods_per_year, "periods_per_year", strictly_positive=True)
    rem_weeks: float | None = None
    if weeks_remaining is not None:
        rem_weeks = _require_finite_float(weeks_remaining, "weeks_remaining")

    for b_name, b_val in (
        ("use_price_fractile", use_price_fractile),
        ("use_capital_hazard", use_capital_hazard),
        ("use_pinball_refine", use_pinball_refine),
    ):
        if not isinstance(b_val, (bool, np.bool_)):
            raise ValueError(f"{b_name} must be a boolean, got {b_val!r}")

    y_clean, n_uncensored = uncensor_stockout_series(y, stocked_out_mask)
    method = "dfl_pinball_censura" if n_uncensored > 0 else "dfl_pinball"

    h_w = u_cost * h_rate / ppy
    if use_capital_hazard:
        hazard = cap_haz if rem_weeks is None else max(cap_haz, 1.0 / max(rem_weeks, 1.0))
        h_eff = h_w + hazard * u_cost
        co = 3.0 * h_eff
    else:
        h_eff = h_w
        co = h_eff

    level, slope, res = forecast_level_trend_residuals(y_clean)
    res_std = float(np.std(res, ddof=1)) if res.size > 1 else 0.0

    if use_price_fractile:
        cu = max(0.0, u_price * short_rate - u_cost)
        if cu <= 0.0:
            return CostTrainedPolicyResult(
                reorder_point=0.0,
                order_quantity=0.0,
                order_up_to=0.0,
                safety_stock=0.0,
                demand_forecast=max(0.0, level),
                demand_std=max(0.0, res_std),
                critical_fractile=0.0,
                method=method,
                uncensored_periods=n_uncensored,
                z_factor=0.0,
            )
        q_crit = float(np.clip(cu / (cu + co), 0.02, 0.99))
    else:
        q_crit = 0.95

    if level <= 0.0 and float(np.max(y_clean)) <= 0.0:
        return CostTrainedPolicyResult(
            reorder_point=0.0,
            order_quantity=0.0,
            order_up_to=0.0,
            safety_stock=0.0,
            demand_forecast=0.0,
            demand_std=0.0,
            critical_fractile=q_crit,
            method=method,
            uncensored_periods=n_uncensored,
            z_factor=0.0,
        )

    samples, mean_risk, std_risk = _build_risk_samples(
        level, slope, res, lead, rev, lead_slippages
    )
    q_val = float(np.quantile(samples, q_crit))
    best_r = q_val

    if use_pinball_refine and samples.size > 0 and float(np.max(samples)) > 0.0:
        lo_q = max(0.01, q_crit - 0.04)
        hi_q = min(0.99, q_crit + 0.04)
        cands = np.unique(np.quantile(samples, np.linspace(lo_q, hi_q, 9)))
        best_loss = pinball_loss(samples, q_val, q_crit)
        for cand in cands:
            c_val = float(cand)
            loss = pinball_loss(samples, c_val, q_crit)
            if loss < best_loss:
                best_loss = loss
                best_r = c_val

    if k_ord <= 0.0 or level <= 0.0 or h_eff <= 0.0:
        q_batch = 0.0
    else:
        q_batch = float(math.sqrt(2.0 * k_ord * max(level, 1e-9) / max(h_eff, 1e-9)))

    rop = max(0.0, best_r)
    q_batch = max(0.0, q_batch)
    oup = rop + q_batch
    level_out = max(0.0, level)

    if rem_weeks is not None:
        rem_demand = max(0.0, level_out * rem_weeks)
        rop = min(rop, rem_demand)
        oup = max(rop, min(oup, rem_demand))
        q_batch = max(0.0, oup - rop)

    ss = max(0.0, rop - level_out * lead)
    z_fac = ((rop - mean_risk) / std_risk) if std_risk > 1e-12 else 0.0

    return CostTrainedPolicyResult(
        reorder_point=float(rop),
        order_quantity=float(q_batch),
        order_up_to=float(oup),
        safety_stock=float(ss),
        demand_forecast=float(level_out),
        demand_std=max(0.0, float(res_std)),
        critical_fractile=float(q_crit),
        method=method,
        uncensored_periods=n_uncensored,
        z_factor=float(z_fac),
    )
