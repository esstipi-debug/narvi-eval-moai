"""Buyer-entropy demand residual transport, anti-split detector, and causal lead-time observer.

Separates physical inventory conservation from demand-forecast residual shrinkage:
1. Demand spikes are partitioned via buyer-share concentration (HHI and Shannon entropy)
   and a causal sliding-window accumulator that catches split invoices below single-step caps.
2. Positive demand residuals over the causal baseline are contracted continuously via the
   Gaussian Schrodinger-bridge gain ``gamma(tau) = (sqrt(4 + tau^2) - tau) / 2``, while
   unilateral stockout censoring (``on_hand_end <= 0``) prevents stockouts from depressing
   future demand estimates.
3. Realized supplier lead-time residuals are accumulated strictly causally from arrived orders.
4. Replenishment pacing avoids the lost-sales dead zone ``(rop, target)`` without throttling
   physical shelf recovery.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

VALID_SPIKE_CLASSES = frozenset({"concentrated", "diffuse", "ambiguous", "unavailable"})


@dataclass(frozen=True)
class ConcentrationMetrics:
    """Buyer concentration and entropy decomposition for a single period."""

    total_qty: float
    n_buyers: int
    mean_per_buyer: float
    hhi: float
    n_eff_hhi: float
    shannon_entropy: float
    n_eff_entropy: float
    top1_share: float
    top3_share: float
    conservation_delta: float


@dataclass(frozen=True)
class SplitDetectionResult:
    """Result of the causal sliding-window anti-split accumulator."""

    detected: bool
    culprit_buyer: str | None
    culprit_orders: int
    culprit_window_qty: float
    window_total_qty: float
    window_excess_qty: float
    max_single_order_share: float
    window_share: float
    excess_share: float
    conservation_delta: float


@dataclass(frozen=True)
class FilteredDemandStep:
    """Filtered demand observation after stockout-wall check and entropic residual transport."""

    filtered_demand: float
    raw_sales: float
    baseline_causal: float
    censored_at_stockout: bool
    entropic_tau: float
    shrinkage_gain: float
    spike_class: str


@dataclass(frozen=True)
class LeadTimeResidualSummary:
    """Causal supplier lead-time summary combining promised lead with arrived residuals."""

    promised_lead_periods: float
    effective_lead_periods: float
    mean_residual: float
    residual_std: float
    n_observations: int
    residual_gain: float


def _validate_positive_finite(value: float, name: str) -> float:
    val = float(value)
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError(f"{name} must be finite and > 0, got {value!r}")
    return val


def _validate_non_negative_finite(value: float, name: str) -> float:
    val = float(value)
    if not math.isfinite(val) or val < 0.0:
        raise ValueError(f"{name} must be finite and >= 0, got {value!r}")
    return val


def _extract_positive_buyer_qtys(buyer_qtys: Mapping[str, float]) -> list[float]:
    if not buyer_qtys:
        raise ValueError("buyer_qtys cannot be empty")
    positives: list[float] = []
    for buyer, raw_qty in buyer_qtys.items():
        if not isinstance(buyer, str) or not buyer.strip():
            raise ValueError(f"invalid buyer key: {buyer!r}")
        qty = _validate_non_negative_finite(raw_qty, f"qty[{buyer!r}]")
        if qty > 0.0:
            positives.append(qty)
    if not positives:
        raise ValueError("at least one positive buyer quantity is required")
    return positives


def compute_buyer_concentration(
    buyer_qtys: Mapping[str, float],
    *,
    expected_total: float | None = None,
) -> ConcentrationMetrics:
    """Compute HHI, Shannon entropy, effective buyer counts, and conservation delta."""
    positives = _extract_positive_buyer_qtys(buyer_qtys)
    total_qty = math.fsum(positives)
    if total_qty <= 0.0:
        raise ValueError("total quantity must be positive")

    target_total = total_qty if expected_total is None else _validate_non_negative_finite(
        expected_total, "expected_total"
    )
    conservation_delta = abs(total_qty - target_total)
    n_buyers = len(positives)
    shares = sorted((q / total_qty for q in positives), reverse=True)

    raw_hhi = math.fsum(s * s for s in shares)
    hhi = min(1.0, max(1.0 / n_buyers, raw_hhi))
    n_eff_hhi = 1.0 / hhi
    shannon_entropy = max(0.0, -math.fsum(s * math.log(s) for s in shares))
    n_eff_entropy = min(float(n_buyers), max(1.0, math.exp(shannon_entropy)))

    return ConcentrationMetrics(
        total_qty=total_qty,
        n_buyers=n_buyers,
        mean_per_buyer=total_qty / n_buyers,
        hhi=hhi,
        n_eff_hhi=n_eff_hhi,
        shannon_entropy=shannon_entropy,
        n_eff_entropy=n_eff_entropy,
        top1_share=shares[0],
        top3_share=min(1.0, math.fsum(shares[:3])),
        conservation_delta=conservation_delta,
    )


def _empty_split_result(
    *,
    window_total_qty: float = 0.0,
    window_excess_qty: float = 0.0,
    conservation_delta: float = 0.0,
) -> SplitDetectionResult:
    return SplitDetectionResult(
        detected=False,
        culprit_buyer=None,
        culprit_orders=0,
        culprit_window_qty=0.0,
        window_total_qty=window_total_qty,
        window_excess_qty=window_excess_qty,
        max_single_order_share=0.0,
        window_share=0.0,
        excess_share=0.0,
        conservation_delta=conservation_delta,
    )


def _parse_window_orders(
    window_orders: Sequence[Mapping[str, Any]],
) -> list[tuple[int, str, str, float]]:
    parsed: list[tuple[int, str, str, float]] = []
    for row in window_orders:
        wk = int(row["week"])
        oid = str(row["order_id"]).strip()
        bid = str(row["buyer_id"]).strip()
        if not oid or not bid:
            raise ValueError("order_id and buyer_id must be non-empty")
        qty = _validate_non_negative_finite(row["qty"], "order qty")
        if qty > 0.0:
            parsed.append((wk, oid, bid, qty))
    return parsed


def _aggregate_window_orders(
    in_win: Sequence[tuple[int, str, str, float]],
) -> tuple[dict[int, float], dict[str, dict[str, tuple[int, float]]]]:
    week_totals: dict[int, float] = defaultdict(float)
    buyer_orders: dict[str, dict[str, tuple[int, float]]] = defaultdict(dict)
    for wk, oid, bid, qty in in_win:
        week_totals[wk] += qty
        if oid in buyer_orders[bid]:
            prev_wk, prev_qty = buyer_orders[bid][oid]
            buyer_orders[bid][oid] = (prev_wk, prev_qty + qty)
        else:
            buyer_orders[bid][oid] = (wk, qty)
    return week_totals, buyer_orders


def _evaluate_buyer_split(
    bid: str,
    orders_map: Mapping[str, tuple[int, float]],
    week_totals: Mapping[int, float],
    *,
    window_total: float,
    window_excess: float,
    baseline_weekly: float,
    single_step_cap: float,
    cumulative_share_threshold: float,
    excess_ratio_floor: float,
    conservation_delta: float,
) -> SplitDetectionResult | None:
    n_orders = len(orders_map)
    if n_orders < 2:
        return None
    max_single_share = max(
        qty / week_totals[wk]
        for wk, qty in orders_map.values()
        if week_totals[wk] > 0.0
    )
    if max_single_share >= single_step_cap:
        return None

    cum_qty = math.fsum(qty for _, qty in orders_map.values())
    w_share = cum_qty / window_total if window_total > 0.0 else 0.0
    ex_share = cum_qty / window_excess if window_excess > 0.0 else 0.0

    cond_total = w_share >= cumulative_share_threshold
    cond_excess = (
        window_excess > 0.0
        and ex_share >= cumulative_share_threshold
        and cum_qty > excess_ratio_floor * baseline_weekly
    )
    if not (cond_total or cond_excess):
        return None

    return SplitDetectionResult(
        detected=True,
        culprit_buyer=bid,
        culprit_orders=n_orders,
        culprit_window_qty=cum_qty,
        window_total_qty=window_total,
        window_excess_qty=window_excess,
        max_single_order_share=max_single_share,
        window_share=w_share,
        excess_share=ex_share,
        conservation_delta=conservation_delta,
    )


def detect_iterative_buyer_split(
    window_orders: Sequence[Mapping[str, Any]],
    baseline_weekly: float,
    *,
    current_week: int | None = None,
    window_weeks: int = 3,
    single_step_cap: float = 0.60,
    cumulative_share_threshold: float = 0.50,
    excess_ratio_floor: float = 1.5,
) -> SplitDetectionResult:
    """Detect causal split-order accumulation across [t_cur - window_weeks + 1, t_cur]."""
    if window_weeks < 1:
        raise ValueError("window_weeks must be >= 1")
    baseline = _validate_non_negative_finite(baseline_weekly, "baseline_weekly")
    if not (0.0 < single_step_cap <= 1.0) or not (0.0 < cumulative_share_threshold <= 1.0):
        raise ValueError("thresholds must lie in (0, 1]")
    _validate_non_negative_finite(excess_ratio_floor, "excess_ratio_floor")

    parsed = _parse_window_orders(window_orders) if window_orders else []
    if not parsed:
        return _empty_split_result()

    t_cur = max(wk for wk, _, _, _ in parsed) if current_week is None else int(current_week)
    t_start = t_cur - window_weeks + 1
    in_win = [item for item in parsed if t_start <= item[0] <= t_cur]
    if not in_win:
        return _empty_split_result()

    week_totals, buyer_orders = _aggregate_window_orders(in_win)
    window_total = math.fsum(week_totals.values())
    buyer_sum_all = math.fsum(
        qty for omap in buyer_orders.values() for _, qty in omap.values()
    )
    conservation_delta = abs(window_total - buyer_sum_all)
    window_excess = max(0.0, window_total - window_weeks * baseline)

    best: SplitDetectionResult | None = None
    for bid in sorted(buyer_orders.keys()):
        cand = _evaluate_buyer_split(
            bid,
            buyer_orders[bid],
            week_totals,
            window_total=window_total,
            window_excess=window_excess,
            baseline_weekly=baseline,
            single_step_cap=single_step_cap,
            cumulative_share_threshold=cumulative_share_threshold,
            excess_ratio_floor=excess_ratio_floor,
            conservation_delta=conservation_delta,
        )
        if cand is not None and (best is None or cand.culprit_window_qty > best.culprit_window_qty):
            best = cand

    if best is not None:
        return best
    return _empty_split_result(
        window_total_qty=window_total,
        window_excess_qty=window_excess,
        conservation_delta=conservation_delta,
    )


def classify_demand_spike(
    metrics: ConcentrationMetrics | None,
    *,
    has_granularity: bool,
    iterative_split: bool = False,
    median_prev_n_buyers: float = 0.0,
) -> str:
    """Classify a demand spike into concentrated, diffuse, ambiguous, or unavailable."""
    prev_buyers = _validate_non_negative_finite(median_prev_n_buyers, "median_prev_n_buyers")
    if not has_granularity or metrics is None:
        return "unavailable"
    if metrics.n_eff_hhi <= 2.0 or metrics.top1_share >= 0.60 or iterative_split:
        return "concentrated"
    denom = max(prev_buyers, 1.0)
    buyer_surge = metrics.n_buyers / denom
    if metrics.n_eff_hhi >= 5.0 and metrics.top1_share < 0.25 and buyer_surge >= 1.5:
        return "diffuse"
    return "ambiguous"


def entropic_shrinkage_gain(tau: float) -> float:
    """Barycentric gain from Gaussian Schrodinger-bridge coupling: (sqrt(4 + tau^2) - tau) / 2."""
    val = float(tau)
    if math.isnan(val) or val < 0.0:
        raise ValueError(f"tau must be >= 0 or +inf, got {tau!r}")
    if val == 0.0:
        return 1.0
    if math.isinf(val) or val >= 1e5:
        return 0.0
    return 0.5 * (math.sqrt(4.0 + val * val) - val)


def entropic_temperature_for_spike(
    spike_class: str,
    *,
    n_eff_entropy: float,
    median_prev_n_buyers: float = 1.0,
) -> float:
    """Map buyer-entropy effective count and spike class to entropic temperature tau >= 0."""
    if spike_class not in VALID_SPIKE_CLASSES:
        raise ValueError(f"unknown spike_class {spike_class!r}; expected {sorted(VALID_SPIKE_CLASSES)}")
    neff = _validate_positive_finite(n_eff_entropy, "n_eff_entropy")
    prev_nb = _validate_positive_finite(median_prev_n_buyers, "median_prev_n_buyers")

    if spike_class == "concentrated":
        return math.inf
    if spike_class == "diffuse":
        surge_ratio = neff / max(prev_nb, 1.0)
        return max(0.0, 1.0 / max(surge_ratio, 1e-3) - 0.3)
    if spike_class == "ambiguous":
        return 2.0 / max(neff - 1.0, 0.1)
    return 0.0


def transport_demand_residual(
    observed_sales: float,
    baseline_causal: float,
    *,
    on_hand_end: float,
    spike_class: str = "unavailable",
    n_eff_entropy: float = 1.0,
    median_prev_n_buyers: float = 1.0,
) -> FilteredDemandStep:
    """Transport positive demand residuals via buyer entropy while censoring stockout hits."""
    raw = _validate_non_negative_finite(observed_sales, "observed_sales")
    base = _validate_non_negative_finite(baseline_causal, "baseline_causal")
    oh = _validate_non_negative_finite(on_hand_end, "on_hand_end")

    censored = oh <= 0.0 and raw < base
    effective_obs = base if censored else raw
    tau = entropic_temperature_for_spike(
        spike_class,
        n_eff_entropy=n_eff_entropy,
        median_prev_n_buyers=median_prev_n_buyers,
    )
    gamma = entropic_shrinkage_gain(tau)

    if effective_obs > base:
        filtered = base + gamma * (effective_obs - base)
    else:
        filtered = effective_obs

    return FilteredDemandStep(
        filtered_demand=filtered,
        raw_sales=raw,
        baseline_causal=base,
        censored_at_stockout=censored,
        entropic_tau=tau,
        shrinkage_gain=gamma,
        spike_class=spike_class,
    )


def estimate_causal_lead_time(
    promised_lead_periods: float,
    observed_receipt_leads: Sequence[float],
    *,
    residual_gain: float = 0.60,
) -> LeadTimeResidualSummary:
    """Combine promised supplier lead time with causal residuals from arrived orders only."""
    promised = _validate_positive_finite(promised_lead_periods, "promised_lead_periods")
    gain = _validate_non_negative_finite(residual_gain, "residual_gain")
    if gain > 1.0:
        raise ValueError(f"residual_gain must lie in [0, 1], got {residual_gain!r}")

    obs = [_validate_non_negative_finite(x, "observed_receipt_lead") for x in observed_receipt_leads]
    n = len(obs)
    if n == 0:
        return LeadTimeResidualSummary(
            promised_lead_periods=promised,
            effective_lead_periods=promised,
            mean_residual=0.0,
            residual_std=0.0,
            n_observations=0,
            residual_gain=gain,
        )

    residuals = [x - promised for x in obs]
    mean_r = math.fsum(residuals) / n
    if n >= 2:
        var_r = math.fsum((r - mean_r) ** 2 for r in residuals) / (n - 1)
        std_r = math.sqrt(max(0.0, var_r))
    else:
        std_r = 0.0
    effective = max(0.0, promised + gain * mean_r)

    return LeadTimeResidualSummary(
        promised_lead_periods=promised,
        effective_lead_periods=effective,
        mean_residual=mean_r,
        residual_std=std_r,
        n_observations=n,
        residual_gain=gain,
    )


def paced_replenishment_order(
    *,
    inventory_position: float,
    on_hand: float,
    reorder_point: float,
    target_level: float,
    baseline_demand_rate: float,
    promised_lead_periods: float,
    gap_gain: float = 0.65,
    cap_multiplier: float = 1.35,
) -> float:
    """Compute weekly replenishment order without lost-sales dead-zone stalling."""
    pos = float(inventory_position)
    oh = _validate_non_negative_finite(on_hand, "on_hand")
    rop = float(reorder_point)
    target = float(target_level)
    if not (math.isfinite(pos) and math.isfinite(rop) and math.isfinite(target)):
        raise ValueError("inventory_position, reorder_point, and target_level must be finite")

    b_raw = _validate_non_negative_finite(baseline_demand_rate, "baseline_demand_rate")
    lt = _validate_positive_finite(promised_lead_periods, "promised_lead_periods")
    gain = _validate_positive_finite(gap_gain, "gap_gain")
    if gain > 1.0:
        raise ValueError(f"gap_gain must lie in (0, 1], got {gap_gain!r}")
    cap_mult = _validate_positive_finite(cap_multiplier, "cap_multiplier")

    b_rate = max(b_raw, 1.0)
    trigger = pos <= rop or (pos < target - 0.5 * b_rate and oh <= b_rate)
    if not trigger or target <= pos:
        return 0.0

    raw_gap = target - pos
    weekly_cap = cap_mult * b_rate * (1.0 + 0.4 * lt)
    return min(gain * raw_gap, weekly_cap)
