"""Deterministic Stock Lifetime Value (SLV) opportunity-cost & censoring gate.

Guards commercial promo/markdown decisions against short-sighted discounting that
cannibalizes full-lifecycle inventory profit:

1. **Observable censoring filter** (:func:`filter_censored_price_points`): drops
   price/quantity observations where ``on_hand_end <= 0`` BEFORE elasticity OLS
   regression, never reading ``lost_sales`` (per ``KERN_VENTAS_CENSURADAS.md``).
2. **Stock Lifetime Value gate** (:func:`evaluate_slv_gate`): compares short-term
   promo marginal profit + remaining-stock BAU profit + terminal salvage/disposal
   against holding BAU price over ``H_eff = min(effective_shelf_life, days_to_end_date,
   season_horizon_days)``.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass

from src.perishables import effective_shelf_life
from src.sop_engine.demand_plan import price_cut_lift_ratio

_DAYS_PER_YEAR = 365.0
_SLV_CAVEAT = (
    "Single-cycle deterministic sunk-cost SLV over remaining horizon H_eff={h_eff:.1f}d; "
    "within-horizon replenishment and consumer forward-buying are not modeled."
)


@dataclass(frozen=True)
class CensoredPriceFilterResult:
    """Clean (non-stockout-censored) price/quantity points ready for elasticity OLS."""

    prices: tuple[float, ...]
    quantities: tuple[float, ...]
    n_total: int
    n_censored_excluded: int
    n_invalid_excluded: int
    clean_fraction: float


@dataclass(frozen=True)
class SlvGateResult:
    """Lifecycle opportunity-cost comparison for a proposed discount or clearance."""

    sku: str
    passed: bool
    reason: str
    effective_horizon_days: float
    promo_window_days: float
    slv_bau_usd: float
    slv_promo_usd: float
    slv_delta_usd: float
    opportunity_cost_ratio: float | None
    expected_promo_units: float
    expected_remaining_bau_units: float
    expected_terminal_units_bau: float
    expected_terminal_units_promo: float
    mandatory_override: bool
    caveat: str


def filter_censored_price_points(
    prices: Iterable[float],
    quantities: Iterable[float],
    on_hand_end: Iterable[float],
) -> CensoredPriceFilterResult:
    """Exclude stockout-censored periods (``on_hand_end <= 0``) prior to OLS fitting."""
    p_list = [float(x) for x in prices]
    q_list = [float(x) for x in quantities]
    inv_list = [float(x) for x in on_hand_end]
    if not (len(p_list) == len(q_list) == len(inv_list)):
        raise ValueError("prices, quantities, and on_hand_end must have equal length")

    clean_p: list[float] = []
    clean_q: list[float] = []
    n_censored, n_invalid = 0, 0
    for p, q, inv in zip(p_list, q_list, inv_list):
        if not math.isfinite(inv) or inv <= 0.0:
            n_censored += 1
        elif not (math.isfinite(p) and math.isfinite(q)) or p <= 0.0 or q <= 0.0:
            n_invalid += 1
        else:
            clean_p.append(p)
            clean_q.append(q)

    n_total = len(p_list)
    clean_fraction = (len(clean_p) / n_total) if n_total > 0 else 0.0
    return CensoredPriceFilterResult(
        prices=tuple(clean_p),
        quantities=tuple(clean_q),
        n_total=n_total,
        n_censored_excluded=n_censored,
        n_invalid_excluded=n_invalid,
        clean_fraction=clean_fraction,
    )


def compute_effective_horizon_days(
    *,
    season_horizon_days: float = 90.0,
    shelf_life_days: float | None = None,
    channel_gating_pct: float = 0.0,
    transit_lead_time_days: float = 0.0,
    days_to_end_date: float | None = None,
) -> float:
    """Resolve binding selling horizon across season, shelf life, and discontinuation."""
    if not math.isfinite(season_horizon_days) or season_horizon_days < 0.0:
        raise ValueError("season_horizon_days must be finite and >= 0")
    bounds = [float(season_horizon_days)]
    if shelf_life_days is not None:
        bounds.append(
            effective_shelf_life(
                total_shelf_life_days=float(shelf_life_days),
                channel_gating_pct=float(channel_gating_pct),
                transit_lead_time_days=float(transit_lead_time_days),
            )
        )
    if days_to_end_date is not None:
        bounds.append(max(0.0, float(days_to_end_date)))
    return max(0.0, float(min(bounds)))


def _segment_holding(q_start: float, rate: float, duration: float, h_day: float) -> float:
    if q_start <= 0.0 or duration <= 0.0 or h_day <= 0.0:
        return 0.0
    if rate <= 0.0:
        return q_start * duration * h_day
    t_clear = min(duration, q_start / rate)
    q_end = max(0.0, q_start - rate * t_clear)
    return 0.5 * (q_start + q_end) * t_clear * h_day


def _resolve_promo_demand(
    daily_bau_demand: float,
    current_price: float,
    promo_price: float,
    elasticity: float | None,
    promo_daily_demand: float | None,
) -> float:
    if promo_daily_demand is not None:
        val = float(promo_daily_demand)
        if not math.isfinite(val) or val < 0.0:
            raise ValueError("promo_daily_demand must be finite and >= 0")
        return val
    if elasticity is not None and math.isfinite(elasticity) and elasticity < 0.0:
        lift = price_cut_lift_ratio(current_price, promo_price, float(elasticity))
        return max(0.0, daily_bau_demand * (1.0 + lift))
    return daily_bau_demand


def _validate_slv_inputs(
    on_hand: float,
    daily_bau_demand: float,
    current_price: float,
    promo_price: float,
    unit_cost: float,
    promo_window_days: float,
) -> None:
    checks = (
        ("on_hand", on_hand, 0.0, True),
        ("daily_bau_demand", daily_bau_demand, 0.0, True),
        ("current_price", current_price, 0.0, False),
        ("promo_price", promo_price, 0.0, False),
        ("unit_cost", unit_cost, 0.0, True),
        ("promo_window_days", promo_window_days, 0.0, False),
    )
    for name, val, floor, inclusive in checks:
        if not math.isfinite(val) or (val < floor if inclusive else val <= floor):
            op = ">=" if inclusive else ">"
            raise ValueError(f"{name} must be finite and {op} {floor}, got {val!r}")


def _slv_trajectories(
    on_hand: float,
    d_bau: float,
    d_promo: float,
    h_eff: float,
    h_p: float,
    m_bau: float,
    m_promo: float,
    v_term: float,
    h_day: float,
) -> tuple[float, float, float, float, float, float]:
    q_bau = min(on_hand, d_bau * h_eff)
    q_rem_bau = max(0.0, on_hand - q_bau)
    hold_bau = _segment_holding(on_hand, d_bau, h_eff, h_day)
    slv_bau = q_bau * m_bau - hold_bau + q_rem_bau * v_term

    q_p = min(on_hand, d_promo * h_p)
    q_after = max(0.0, on_hand - q_p)
    hold_p1 = _segment_holding(on_hand, d_promo, h_p, h_day)
    h_rest = max(0.0, h_eff - h_p)
    q_rest_bau = min(q_after, d_bau * h_rest)
    q_rem_promo = max(0.0, q_after - q_rest_bau)
    hold_p2 = _segment_holding(q_after, d_bau, h_rest, h_day)
    slv_promo = q_p * m_promo + q_rest_bau * m_bau - (hold_p1 + hold_p2) + q_rem_promo * v_term
    return slv_bau, slv_promo, q_p, q_rest_bau, q_rem_bau, q_rem_promo


def evaluate_slv_gate(
    *,
    sku: str,
    on_hand: float,
    daily_bau_demand: float,
    current_price: float,
    promo_price: float,
    unit_cost: float,
    promo_window_days: float,
    elasticity: float | None = None,
    promo_daily_demand: float | None = None,
    fulfillment_cost_per_unit: float = 0.0,
    annual_holding_rate: float = 0.25,
    salvage_unit_value: float = 0.0,
    disposal_cost_per_unit: float = 0.0,
    season_horizon_days: float = 90.0,
    shelf_life_days: float | None = None,
    channel_gating_pct: float = 0.0,
    transit_lead_time_days: float = 0.0,
    days_to_end_date: float | None = None,
    is_dead_stock: bool = False,
) -> SlvGateResult:
    """Evaluate whether discounting beats holding BAU price over the remaining lifecycle."""
    _validate_slv_inputs(on_hand, daily_bau_demand, current_price, promo_price, unit_cost, promo_window_days)
    h_eff = compute_effective_horizon_days(
        season_horizon_days=season_horizon_days, shelf_life_days=shelf_life_days,
        channel_gating_pct=channel_gating_pct, transit_lead_time_days=transit_lead_time_days,
        days_to_end_date=days_to_end_date,
    )
    h_p = min(float(promo_window_days), h_eff)
    d_promo = _resolve_promo_demand(daily_bau_demand, current_price, promo_price, elasticity, promo_daily_demand)
    slv_bau, slv_promo, q_p, q_rest, q_rem_bau, q_rem_p = _slv_trajectories(
        on_hand, daily_bau_demand, d_promo, h_eff, h_p,
        current_price - fulfillment_cost_per_unit, promo_price - fulfillment_cost_per_unit,
        salvage_unit_value - disposal_cost_per_unit, unit_cost * annual_holding_rate / _DAYS_PER_YEAR,
    )
    slv_delta = slv_promo - slv_bau
    opp_ratio = ((slv_bau - slv_promo) / slv_bau) if slv_bau > 0.0 else None
    mandatory_override = bool(is_dead_stock and slv_delta >= 0.0)
    passed = (slv_delta > 0.0) or mandatory_override
    verdict = "passed" if passed else "blocked"
    verb = "beats" if passed else "does not beat"
    reason = f"SLV gate {verdict}: promo SLV {slv_promo:.2f} {verb} BAU SLV {slv_bau:.2f} (delta {slv_delta:+.2f} over {h_eff:.1f}d)."
    return SlvGateResult(
        sku=sku, passed=passed, reason=reason, effective_horizon_days=h_eff, promo_window_days=h_p,
        slv_bau_usd=slv_bau, slv_promo_usd=slv_promo, slv_delta_usd=slv_delta, opportunity_cost_ratio=opp_ratio,
        expected_promo_units=q_p, expected_remaining_bau_units=q_rest, expected_terminal_units_bau=q_rem_bau,
        expected_terminal_units_promo=q_rem_p, mandatory_override=mandatory_override,
        caveat=_SLV_CAVEAT.format(h_eff=h_eff),
    )
