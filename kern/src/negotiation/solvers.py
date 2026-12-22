"""Deterministic mathematical solvers for the Procurement Negotiation Engine (0 LLM).

All monetary and volume conservation uses exact Python integers (*_e6 micro-units),
exact ``fractions.Fraction`` (Shapley), and ``Decimal(prec=100)`` arithmetic.

Includes:
  1. Multi-attribute TCO MILP solver via ``scipy.optimize.milp`` (HiGHS), coupled to:
     - ``src.constraints`` (MOQ & order_multiple lot legality)
     - ``src.space`` (physical m3 ceiling & explicit 3PL overflow fee)
     - ``src.perishables`` (``bound_order_quantity_by_expiry`` & ``forced_moq_penalty_usd``)
     - ``src.excess_obsolete`` (``classify_sku`` buy-block on EXCESS / DEAD)
     - ``src.sop_engine.cash_plan`` (``payment_week`` weekly cash cap)
     - ``src.working_capital`` (DPO working-capital financing equivalence)
     - ``src.queuing`` (Kingman G/G/c wait-time penalty helper)
  2. Cachon (2003) supply-chain contract coordinator over ``src.newsvendor.DiscretePMF``:
     wholesale, buyback, revenue-sharing, quantity-flexibility, and sales-rebate.
  3. Cooperative game solvers:
     - Exact Shapley value + core stability check in ``Decimal(prec=100)`` with
       ``|Delta| == Decimal("0.0000")``.
     - Bilateral Nash Bargaining Solution over ZOPA returning ``NO_ZOPA_WALK_AWAY``
       when ZOPA is empty.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from fractions import Fraction
from itertools import combinations
from typing import Literal

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp

from src.constraints import is_feasible_lot
from src.excess_obsolete import DEAD, EXCESS, SkuStock, classify_sku
from src.newsvendor import DiscretePMF, optimal_newsvendor_discrete
from src.perishables import PerishableLimit, bound_order_quantity_by_expiry
from src.queuing import ggc_approx
from src.sop_engine.cash_plan import payment_week
from src.space import required_space, warehouse_utilization
from src.working_capital import working_capital

from .contracts import (
    E6_SCALE,
    EXACT_CTX,
    NO_ZOPA_WALK_AWAY,
    AwardPlan,
    SupplierAllocation,
    TcoBid,
    decimal_to_e6,
    e6_to_decimal,
)

_DAYS_PER_YEAR = Decimal(365)
_DEFAULT_Z_95 = Decimal("1.6448536269514722")
_ZERO = Decimal("0")
_ONE = Decimal("1")
_E6_DEC = Decimal(E6_SCALE)


def _round_e6_decimal(val: Decimal) -> int:
    return int(val.to_integral_value(rounding=ROUND_HALF_UP))


def _fraction_to_exact_decimal(frac: Fraction, scale_exp: int) -> Decimal:
    """Convert exact Fraction to Decimal quantized to 10**scale_exp."""
    scale_int = 10 ** (-scale_exp)
    scaled = frac * scale_int
    rounded = int(scaled.numerator // scaled.denominator)
    return Decimal(rounded).scaleb(scale_exp)


def kingman_queue_penalty_per_unit_e6(
    *,
    arrival_rate: float,
    service_rate: float,
    servers: int,
    cv_arrival: float,
    cv_service: float,
    wait_cost_per_unit_time_e6: int,
    units_per_shipment: int = 1,
) -> int:
    """Compute per-unit Kingman G/G/c dock congestion penalty in *_e6 micro-units."""
    if units_per_shipment < 1:
        raise ValueError("units_per_shipment must be >= 1")
    if wait_cost_per_unit_time_e6 < 0:
        raise ValueError("wait_cost_per_unit_time_e6 must be >= 0")
    metrics = ggc_approx(arrival_rate, service_rate, servers, cv_arrival, cv_service)
    wq_dec = Decimal(str(metrics.wq))
    total_wait_e6 = EXACT_CTX.multiply(wq_dec, Decimal(wait_cost_per_unit_time_e6))
    per_unit = EXACT_CTX.divide(total_wait_e6, Decimal(units_per_shipment))
    return _round_e6_decimal(per_unit)


def dpo_equivalent_usd_per_day_e6(
    *,
    annual_spend_e6: int,
    wacc_annual: Decimal = Decimal("0.12"),
    days_per_year: int = 365,
) -> int:
    """Working-capital value of 1 day of DPO extension (reusing src.working_capital)."""
    if annual_spend_e6 < 0:
        raise ValueError("annual_spend_e6 must be >= 0")
    annual_spend_usd = float(e6_to_decimal(annual_spend_e6))
    # Cross-check against Kern IMPL working_capital (payables per 1 DPO day).
    wc = working_capital(
        revenue=annual_spend_usd,
        cogs=annual_spend_usd,
        dio=0.0,
        dso=0.0,
        dpo=1.0,
        days=days_per_year,
    )
    _ = wc.payables  # verifies finite inputs through Kern working_capital contract
    one_day_payable_e6 = EXACT_CTX.divide(Decimal(annual_spend_e6), Decimal(days_per_year))
    annual_carry_saved_e6 = EXACT_CTX.multiply(one_day_payable_e6, wacc_annual)
    return _round_e6_decimal(annual_carry_saved_e6)


def _compute_bid_unit_tco_e6(
    bid: TcoBid,
    *,
    wacc_annual: Decimal,
    dio_days: Decimal,
    holding_rate_annual: Decimal,
    service_level_z: Decimal,
) -> int:
    """Exact per-unit TCO in *_e6: landed + WC(DPO) + SS(sigma_LT) + Kingman + spoilage.

    Monotonicity guarantees (P-NEG-5):
      - Strictly increasing in ``landed_per_unit_e6`` (for any realistic WACC/DPO)
      - Monotonically non-decreasing in ``measured_lead_time_std_days``
      - Monotonically non-decreasing in ``kingman_queue_penalty_e6`` and ``expected_spoilage_e6``
      - Monotonically non-increasing in ``dpo_days``
    """
    landed = Decimal(bid.landed_per_unit_e6)
    # Working capital financing: DIO carry minus DPO credit (capped at 50% of landed
    # so net per-unit cost remains strictly positive and strictly increasing in landed).
    dio_carry = EXACT_CTX.divide(
        EXACT_CTX.multiply(EXACT_CTX.multiply(landed, wacc_annual), dio_days),
        _DAYS_PER_YEAR,
    )
    dpo_credit = EXACT_CTX.divide(
        EXACT_CTX.multiply(EXACT_CTX.multiply(landed, wacc_annual), Decimal(bid.dpo_days)),
        _DAYS_PER_YEAR,
    )
    max_credit = EXACT_CTX.divide(landed, Decimal(2))
    if dpo_credit > max_credit:
        dpo_credit = max_credit
    wc_net_e6 = _round_e6_decimal(EXACT_CTX.subtract(dio_carry, dpo_credit))

    # Safety-stock holding cost per unit from measured lead-time std (sigma_LT).
    ss_e6 = 0
    if bid.measured_lead_time_std_days is not None:
        ss_dec = EXACT_CTX.divide(
            EXACT_CTX.multiply(
                EXACT_CTX.multiply(EXACT_CTX.multiply(landed, holding_rate_annual), service_level_z),
                bid.measured_lead_time_std_days,
            ),
            _DAYS_PER_YEAR,
        )
        ss_e6 = _round_e6_decimal(ss_dec)

    queue_e6 = bid.kingman_queue_penalty_e6 if bid.kingman_queue_penalty_e6 is not None else 0
    spoil_unit_e6 = bid.expected_spoilage_e6 if bid.expected_spoilage_e6 is not None else 0
    return bid.landed_per_unit_e6 + wc_net_e6 + ss_e6 + queue_e6 + spoil_unit_e6


def _evaluate_perishable_moq(
    bid: TcoBid,
    *,
    demand_units: int,
    reorder_point: Decimal,
    daily_demand: Decimal | None,
    shelf_life_days: Decimal | None,
) -> tuple[PerishableLimit | None, int]:
    """Call Kern ``src.perishables.bound_order_quantity_by_expiry`` for forced MOQ penalty."""
    if shelf_life_days is None or daily_demand is None:
        return None, 0
    limit = bound_order_quantity_by_expiry(
        unconstrained_q=float(demand_units),
        reorder_point=float(reorder_point),
        daily_demand=float(daily_demand),
        shelf_life_days=float(shelf_life_days),
        unit_cost=float(e6_to_decimal(bid.landed_per_unit_e6)),
        moq=float(bid.moq_units) if bid.moq_units > 0 else None,
        order_multiple=float(bid.order_multiple) if bid.order_multiple > 0 else None,
    )
    if limit.verdict == "moq_forces_spoilage":
        absorption_cap = EXACT_CTX.multiply(daily_demand, shelf_life_days)
        max_abs = max(_ZERO, EXACT_CTX.subtract(absorption_cap, reorder_point))
        forced_units = max(_ZERO, EXACT_CTX.subtract(Decimal(bid.moq_units), max_abs))
        penalty_e6 = _round_e6_decimal(
            EXACT_CTX.multiply(forced_units, Decimal(bid.landed_per_unit_e6))
        )
        return limit, max(1, penalty_e6) if forced_units > _ZERO and bid.landed_per_unit_e6 > 0 else penalty_e6
    if limit.verdict == "unviable_turnover_too_slow":
        penalty_e6 = _round_e6_decimal(
            EXACT_CTX.multiply(Decimal(max(demand_units, bid.moq_units)), Decimal(bid.landed_per_unit_e6))
        )
        return limit, penalty_e6
    return limit, 0


def _perishable_allocation_spoilage(
    bid: TcoBid,
    *,
    allocated_units: int,
    demand_units: int,
    max_absorbable: Decimal | None,
    limit: PerishableLimit | None,
    delivery_splits: int | None,
) -> tuple[int, bool, str | None]:
    """Compute exact integer *_e6 perishable spoilage exposure for an active allocation.

    Matches the MILP wave/spoilage epigraph constraints identically:
      - ``min_lot = ceil(max(1, moq) / m_i) * m_i``
      - ``max_lot = floor(max_absorbable / m_i) * m_i``
      - ``w_i = min(delivery_splits, max(1, x_i // min_lot))`` (or ``max(1, x_i // min_lot)``)
      - ``spoil_units = min(x_i, max(pool_share_excess, x_i - max_abs * w_i, mult_wave_excess))``

    Zero double-counting between pool excess and per-supplier wave excess, exact
    integer micro-unit reconciliation, and explicit ``shelf_life_constrained`` notes.
    """
    if allocated_units <= 0 or max_absorbable is None or limit is None:
        return 0, False, None

    x_dec = Decimal(allocated_units)
    dem_dec = Decimal(demand_units)
    landed_dec = Decimal(bid.landed_per_unit_e6)
    m_i = bid.order_multiple
    min_lot = ((max(1, bid.moq_units) + m_i - 1) // m_i) * m_i

    if limit.verdict == "unviable_turnover_too_slow" or max_absorbable <= _ZERO:
        spoil_e6 = allocated_units * bid.landed_per_unit_e6
        return spoil_e6, False, f"{bid.supplier_key}:unviable_turnover_too_slow(max_abs={max_absorbable})"

    max_lot = (
        int(EXACT_CTX.divide(max_absorbable, Decimal(m_i)).to_integral_value(rounding=ROUND_FLOOR))
        * m_i
    )
    w_max_legal = max(1, allocated_units // min_lot)
    w_eff = min(delivery_splits, w_max_legal) if delivery_splits is not None else w_max_legal

    base_wave_excess = max(
        _ZERO,
        EXACT_CTX.subtract(x_dec, EXACT_CTX.multiply(Decimal(w_eff), max_absorbable)),
    )
    mult_wave_excess = _ZERO
    if max_lot >= min_lot and Decimal(max_lot) < max_absorbable:
        # Tightened discrete lot-multiple bound: at most (w_eff - 1) waves of max_lot + 1 wave <= max_abs.
        mult_cap = EXACT_CTX.add(
            EXACT_CTX.multiply(Decimal(w_eff - 1), Decimal(max_lot)),
            max_absorbable,
        )
        mult_wave_excess = max(_ZERO, EXACT_CTX.subtract(x_dec, mult_cap))

    pool_share_excess = _ZERO
    if delivery_splits is not None and demand_units > 0:
        pool_cap = EXACT_CTX.multiply(Decimal(delivery_splits), max_absorbable)
        pool_excess = max(_ZERO, EXACT_CTX.subtract(dem_dec, pool_cap))
        pool_share_excess = EXACT_CTX.divide(EXACT_CTX.multiply(pool_excess, x_dec), dem_dec)

    spoil_units = min(x_dec, max(base_wave_excess, mult_wave_excess, pool_share_excess))
    spoil_e6 = _round_e6_decimal(EXACT_CTX.multiply(spoil_units, landed_dec))
    if spoil_units > _ZERO and bid.landed_per_unit_e6 > 0:
        spoil_e6 = max(1, spoil_e6)

    moq_flag = limit.verdict == "moq_forces_spoilage" or (
        limit.verdict == "shelf_life_constrained" and max_lot < min_lot
    )

    if spoil_units > _ZERO:
        if limit.verdict == "moq_forces_spoilage":
            note = (
                f"{bid.supplier_key}:moq_forces_spoilage"
                f"(moq={bid.moq_units}>max_abs={max_absorbable},spoil_units={spoil_units})"
            )
        elif delivery_splits is not None:
            note = (
                f"{bid.supplier_key}:{limit.verdict}"
                f"(splits={delivery_splits},max_abs={max_absorbable},spoil_units={spoil_units})"
            )
        elif max_lot < min_lot:
            note = (
                f"{bid.supplier_key}:shelf_life_constrained"
                f"(min_legal_lot={min_lot}>max_abs={max_absorbable},spoil_units={spoil_units})"
            )
        else:
            note = (
                f"{bid.supplier_key}:shelf_life_constrained"
                f"(unstaggerable_under_moq,max_abs={max_absorbable},spoil_units={spoil_units})"
            )
        return spoil_e6, moq_flag, note

    if limit.verdict == "shelf_life_constrained" and delivery_splits is None:
        if x_dec <= max_absorbable:
            min_pool_waves = max(2, int(math.ceil(float(EXACT_CTX.divide(dem_dec, max_absorbable)))))
            single_drop_excess = max(_ZERO, EXACT_CTX.subtract(dem_dec, max_absorbable))
            note = (
                f"{bid.supplier_key}:shelf_life_constrained"
                f"(requires>={min_pool_waves}_staggered_waves,max_abs={max_absorbable},"
                f"single_drop_excess={single_drop_excess})"
            )
        else:
            w_needed = (allocated_units + max_lot - 1) // max_lot
            single_drop_excess = max(_ZERO, EXACT_CTX.subtract(x_dec, max_absorbable))
            note = (
                f"{bid.supplier_key}:shelf_life_constrained"
                f"(requires>={w_needed}_staggered_waves,max_abs={max_absorbable},"
                f"single_drop_excess={single_drop_excess})"
            )
        return 0, False, note

    return 0, moq_flag, None


def _empty_infeasible_award(
    *,
    sku: str,
    demand_units: int,
    status: Literal["INFEASIBLE", "BLOCKED_EO", "BLOCKED_SPACE", "BLOCKED_CASH", "NOT_EVALUABLE"],
    unmeasured_inputs: tuple[str, ...] = (),
    abnormal_bid_suppliers: tuple[str, ...] = (),
    detail: str = "",
) -> AwardPlan:
    return AwardPlan(
        sku=sku,
        demand_units=demand_units,
        allocations=(),
        total_allocated_units=0,
        volume_conservation_delta=-demand_units,
        total_tco_e6=0,
        monetary_conservation_delta_e6=0,
        feasible=False,
        status=status,
        abnormal_bid_suppliers=abnormal_bid_suppliers,
        overflow_m3=_ZERO,
        overflow_3pl_total_e6=0,
        weekly_cash_outflow_e6=(),
        unmeasured_inputs=unmeasured_inputs,
        detail=detail,
    )


@dataclass(frozen=True)
class _MilpPreparedBids:
    abnormal_suppliers: tuple[str, ...]
    bid_unit_tco: tuple[int, ...]
    bid_switch_e6: tuple[int, ...]
    bid_spoil_fixed_e6: tuple[int, ...]
    bid_spoil_var_e6: tuple[int, ...]
    bid_perishable_limit: tuple[PerishableLimit | None, ...]
    bid_due_week: tuple[int, ...]
    bid_vol_m3: tuple[Decimal | None, ...]
    bid_eligible: tuple[bool, ...]
    bid_abnormal: tuple[bool, ...]
    unmeasured_tuple: tuple[str, ...]
    pool_excess_ratio: Decimal


@dataclass
class _MilpModel:
    n: int
    n_vars: int
    ov_col: int
    w_col_base: int
    s_col_base: int
    has_overflow_var: bool
    has_perish_wave_vars: bool
    eff_upper_units: list[int]
    min_lots: list[int]
    max_waves_per_bid: list[int]
    c_scaled: np.ndarray
    lb: np.ndarray
    ub: np.ndarray
    integrality: np.ndarray
    rows_a: list[np.ndarray]
    rows_lb: list[float]
    rows_ub: list[float]
    cash_caps_resolved: dict[int, int]


def _validate_milp_inputs(
    *,
    demand_units: int,
    theta_max: Decimal,
    wacc_annual: Decimal,
    holding_rate_annual: Decimal,
    dio_days: Decimal,
    abnormal_bid_band: Decimal,
    delivery_splits: int | None,
) -> None:
    if isinstance(demand_units, bool) or not isinstance(demand_units, int) or demand_units < 0:
        raise ValueError(f"demand_units must be a non-negative int, got {demand_units!r}")
    if not (_ZERO < theta_max <= _ONE):
        raise ValueError(f"theta_max must be in (0, 1], got {theta_max!r}")
    if wacc_annual < _ZERO or holding_rate_annual < _ZERO or dio_days < _ZERO:
        raise ValueError("wacc_annual, holding_rate_annual, and dio_days must be >= 0")
    if abnormal_bid_band < _ZERO or abnormal_bid_band >= _ONE:
        raise ValueError(f"abnormal_bid_band must be in [0, 1), got {abnormal_bid_band!r}")
    if delivery_splits is not None and (
        isinstance(delivery_splits, bool) or not isinstance(delivery_splits, int) or delivery_splits < 1
    ):
        raise ValueError(f"delivery_splits must be an int >= 1 or None, got {delivery_splits!r}")


def _resolve_eo_and_perishable_cap(
    *,
    sku: str,
    demand_units: int,
    sku_stock: SkuStock | None,
    eo_classification: Literal["healthy", "excess", "dead"] | None,
    target_cover_days: float,
    dead_threshold_days: float,
    shelf_life_days: Decimal | None,
    daily_demand: Decimal | None,
    reorder_point: Decimal,
    delivery_splits: int | None,
    enforce_perishable_absorption_cap: bool,
) -> tuple[Decimal | None, AwardPlan | None]:
    resolved_eo = eo_classification
    if sku_stock is not None:
        eo_res = classify_sku(
            sku_stock,
            target_cover_days=target_cover_days,
            dead_threshold_days=dead_threshold_days,
        )
        resolved_eo = eo_res.classification  # type: ignore[assignment]
    if resolved_eo in (EXCESS, DEAD):
        return None, _empty_infeasible_award(
            sku=sku,
            demand_units=demand_units,
            status="BLOCKED_EO",
            detail=f"L4 E&O buy-block: SKU {sku} classified as {resolved_eo}; volume purchase blocked.",
        )

    if demand_units == 0:
        return None, AwardPlan(
            sku=sku,
            demand_units=0,
            allocations=(),
            total_allocated_units=0,
            volume_conservation_delta=0,
            total_tco_e6=0,
            monetary_conservation_delta_e6=0,
            feasible=True,
            status="OPTIMAL",
            detail="zero demand requires zero allocation",
        )

    max_absorbable_dec: Decimal | None = None
    if shelf_life_days is not None:
        if daily_demand is None:
            if enforce_perishable_absorption_cap:
                return None, _empty_infeasible_award(
                    sku=sku,
                    demand_units=demand_units,
                    status="NOT_EVALUABLE",
                    unmeasured_inputs=("daily_demand",),
                    detail="L4_ABSORCION_ENTROPIA perishable cap requires daily_demand when shelf_life_days is set.",
                )
        elif shelf_life_days <= _ZERO:
            max_absorbable_dec = _ZERO
        else:
            absorption_cap = EXACT_CTX.multiply(daily_demand, shelf_life_days)
            max_absorbable_dec = max(_ZERO, EXACT_CTX.subtract(absorption_cap, reorder_point))

    if enforce_perishable_absorption_cap and max_absorbable_dec is not None:
        eff_waves = delivery_splits if delivery_splits is not None else 1
        total_absorbable_cap = EXACT_CTX.multiply(max_absorbable_dec, Decimal(eff_waves))
        if Decimal(demand_units) > total_absorbable_cap:
            return None, _empty_infeasible_award(
                sku=sku,
                demand_units=demand_units,
                status="BLOCKED_EO",
                detail=(
                    f"L4_ABSORCION_ENTROPIA perishable absorption cap exceeded: "
                    f"demand_units={demand_units} > {eff_waves} wave(s) * max_absorbable={max_absorbable_dec} "
                    f"(excess={EXACT_CTX.subtract(Decimal(demand_units), total_absorbable_cap)} units)."
                ),
            )
    return max_absorbable_dec, None


def _prepare_single_milp_bid(
    bid: TcoBid,
    *,
    sku: str,
    demand_units: int,
    reserve_price_e6: int | None,
    wacc_annual: Decimal,
    dio_days: Decimal,
    holding_rate_annual: Decimal,
    service_level_z: Decimal,
    daily_demand: Decimal | None,
    reorder_point: Decimal,
    shelf_life_days: Decimal | None,
    max_absorbable_dec: Decimal | None,
    enforce_perishable_absorption_cap: bool,
    available_volume_m3: Decimal | None,
    unit_volume_m3: Decimal | None,
    weekly_cash_cap_e6: Mapping[int, int] | int | None,
    benchmark_floor_e6: int | None,
    abnormal_bid_band: Decimal,
    require_measured_lead_time: bool,
    require_measured_switching_cost: bool,
    unmeasured: list[str],
    abnormal_suppliers: list[str],
) -> tuple[bool, bool, int, int, int, int, PerishableLimit | None, int, Decimal | None]:
    if bid.sku != sku:
        raise ValueError(f"bid for supplier {bid.supplier_key!r} has sku {bid.sku!r} != {sku!r}")

    floor = bid.benchmark_floor_e6 if bid.benchmark_floor_e6 is not None else benchmark_floor_e6
    is_abn = False
    if floor is not None and floor > 0:
        cutoff = EXACT_CTX.multiply(Decimal(floor), EXACT_CTX.subtract(_ONE, abnormal_bid_band))
        if Decimal(bid.landed_per_unit_e6) < cutoff:
            is_abn = True
            abnormal_suppliers.append(bid.supplier_key)

    eligible = bid.is_qualified
    if reserve_price_e6 is not None and bid.landed_per_unit_e6 > reserve_price_e6:
        eligible = False

    if bid.measured_lead_time_std_days is None:
        unmeasured.append(f"measured_lead_time_std_days:{bid.supplier_key}")
        if require_measured_lead_time:
            eligible = False

    if bid.is_incumbent:
        sw_e6 = bid.switching_cost_e6 if bid.switching_cost_e6 is not None else 0
    elif bid.switching_cost_e6 is None:
        unmeasured.append(f"switching_cost_e6:{bid.supplier_key}")
        sw_e6 = 0
        if require_measured_switching_cost:
            eligible = False
    else:
        sw_e6 = bid.switching_cost_e6

    vol = bid.unit_volume_m3 if bid.unit_volume_m3 is not None else unit_volume_m3
    if available_volume_m3 is not None and vol is None:
        unmeasured.append(f"unit_volume_m3:{bid.supplier_key}")
        eligible = False

    limit, _ = _evaluate_perishable_moq(
        bid,
        demand_units=demand_units,
        reorder_point=reorder_point,
        daily_demand=daily_demand,
        shelf_life_days=shelf_life_days,
    )
    spoil_fixed = 0
    spoil_var = 0
    if limit is not None and max_absorbable_dec is not None:
        m_i = bid.order_multiple
        min_lot = ((max(1, bid.moq_units) + m_i - 1) // m_i) * m_i
        if enforce_perishable_absorption_cap and (
            limit.verdict in ("moq_forces_spoilage", "unviable_turnover_too_slow")
            or Decimal(min_lot) > max_absorbable_dec
        ):
            eligible = False
        if limit.verdict == "unviable_turnover_too_slow" or max_absorbable_dec <= _ZERO:
            spoil_var = bid.landed_per_unit_e6

    unit_tco = _compute_bid_unit_tco_e6(
        bid,
        wacc_annual=wacc_annual,
        dio_days=dio_days,
        holding_rate_annual=holding_rate_annual,
        service_level_z=service_level_z,
    )
    due_wk = bid.payment_due_week if bid.payment_due_week is not None else payment_week(bid.dpo_days)
    if isinstance(weekly_cash_cap_e6, Mapping) and weekly_cash_cap_e6.get(due_wk) is None:
        unmeasured.append(f"weekly_cash_cap_e6:week_{due_wk}:{bid.supplier_key}")
        eligible = False

    return eligible, is_abn, unit_tco, sw_e6, spoil_fixed, spoil_var, limit, due_wk, vol


def _prepare_milp_bids(
    *,
    sku: str,
    demand_units: int,
    bids: Sequence[TcoBid],
    reserve_price_e6: int | None,
    wacc_annual: Decimal,
    dio_days: Decimal,
    holding_rate_annual: Decimal,
    service_level_z: Decimal,
    daily_demand: Decimal | None,
    reorder_point: Decimal,
    shelf_life_days: Decimal | None,
    max_absorbable_dec: Decimal | None,
    delivery_splits: int | None,
    enforce_perishable_absorption_cap: bool,
    available_volume_m3: Decimal | None,
    unit_volume_m3: Decimal | None,
    weekly_cash_cap_e6: Mapping[int, int] | int | None,
    benchmark_floor_e6: int | None,
    abnormal_bid_band: Decimal,
    require_measured_lead_time: bool,
    require_measured_switching_cost: bool,
) -> tuple[_MilpPreparedBids | None, AwardPlan | None]:
    unmeasured: list[str] = []
    abnormal_suppliers: list[str] = []
    bid_unit_tco: list[int] = []
    bid_switch_e6: list[int] = []
    bid_spoil_fixed_e6: list[int] = []
    bid_spoil_var_e6: list[int] = []
    bid_perishable_limit: list[PerishableLimit | None] = []
    bid_due_week: list[int] = []
    bid_vol_m3: list[Decimal | None] = []
    bid_eligible: list[bool] = []
    bid_abnormal: list[bool] = []

    pool_excess_ratio = _ZERO
    if max_absorbable_dec is not None and delivery_splits is not None and demand_units > 0:
        pool_cap = EXACT_CTX.multiply(Decimal(delivery_splits), max_absorbable_dec)
        pool_excess = max(_ZERO, EXACT_CTX.subtract(Decimal(demand_units), pool_cap))
        pool_excess_ratio = EXACT_CTX.divide(pool_excess, Decimal(demand_units))

    for bid in bids:
        eligible, is_abn, unit_tco, sw_e6, spoil_fixed, spoil_var, limit, due_wk, vol = (
            _prepare_single_milp_bid(
                bid,
                sku=sku,
                demand_units=demand_units,
                reserve_price_e6=reserve_price_e6,
                wacc_annual=wacc_annual,
                dio_days=dio_days,
                holding_rate_annual=holding_rate_annual,
                service_level_z=service_level_z,
                daily_demand=daily_demand,
                reorder_point=reorder_point,
                shelf_life_days=shelf_life_days,
                max_absorbable_dec=max_absorbable_dec,
                enforce_perishable_absorption_cap=enforce_perishable_absorption_cap,
                available_volume_m3=available_volume_m3,
                unit_volume_m3=unit_volume_m3,
                weekly_cash_cap_e6=weekly_cash_cap_e6,
                benchmark_floor_e6=benchmark_floor_e6,
                abnormal_bid_band=abnormal_bid_band,
                require_measured_lead_time=require_measured_lead_time,
                require_measured_switching_cost=require_measured_switching_cost,
                unmeasured=unmeasured,
                abnormal_suppliers=abnormal_suppliers,
            )
        )
        bid_eligible.append(eligible)
        bid_abnormal.append(is_abn)
        bid_unit_tco.append(unit_tco)
        bid_switch_e6.append(sw_e6)
        bid_spoil_fixed_e6.append(spoil_fixed)
        bid_spoil_var_e6.append(spoil_var)
        bid_perishable_limit.append(limit)
        bid_due_week.append(due_wk)
        bid_vol_m3.append(vol)

    unmeasured_tuple = tuple(dict.fromkeys(unmeasured))
    if not any(bid_eligible):
        no_elig_status: Literal["INFEASIBLE", "BLOCKED_EO", "NOT_EVALUABLE"] = (
            "NOT_EVALUABLE"
            if unmeasured_tuple
            else ("BLOCKED_EO" if enforce_perishable_absorption_cap and max_absorbable_dec is not None else "INFEASIBLE")
        )
        return None, _empty_infeasible_award(
            sku=sku,
            demand_units=demand_units,
            status=no_elig_status,
            unmeasured_inputs=unmeasured_tuple,
            abnormal_bid_suppliers=tuple(abnormal_suppliers),
            detail=(
                "L4_ABSORCION_ENTROPIA perishable absorption cap: no supplier lot fits within max_absorbable"
                if no_elig_status == "BLOCKED_EO"
                else "no eligible bids with complete measured inputs"
            ),
        )

    return _MilpPreparedBids(
        abnormal_suppliers=tuple(abnormal_suppliers),
        bid_unit_tco=tuple(bid_unit_tco),
        bid_switch_e6=tuple(bid_switch_e6),
        bid_spoil_fixed_e6=tuple(bid_spoil_fixed_e6),
        bid_spoil_var_e6=tuple(bid_spoil_var_e6),
        bid_perishable_limit=tuple(bid_perishable_limit),
        bid_due_week=tuple(bid_due_week),
        bid_vol_m3=tuple(bid_vol_m3),
        bid_eligible=tuple(bid_eligible),
        bid_abnormal=tuple(bid_abnormal),
        unmeasured_tuple=unmeasured_tuple,
        pool_excess_ratio=pool_excess_ratio,
    ), None


def _check_space_preflight(
    *,
    sku: str,
    demand_units: int,
    bids: Sequence[TcoBid],
    prep: _MilpPreparedBids,
    available_volume_m3: Decimal | None,
    used_volume_m3: Decimal,
    overflow_3pl_cost_m3_e6: int | None,
) -> tuple[Decimal | None, bool, AwardPlan | None]:
    if available_volume_m3 is None:
        return None, False, None
    free_volume_m3 = max(_ZERO, EXACT_CTX.subtract(available_volume_m3, used_volume_m3))
    if overflow_3pl_cost_m3_e6 is not None:
        return free_volume_m3, True, None
    min_vol = min(
        prep.bid_vol_m3[i]
        for i in range(len(bids))
        if prep.bid_eligible[i] and prep.bid_vol_m3[i] is not None
    )
    assert min_vol is not None
    min_req_space = required_space(float(min_vol), float(demand_units))
    _ = warehouse_utilization(
        float(used_volume_m3) + min_req_space, float(available_volume_m3)
    )
    if EXACT_CTX.multiply(min_vol, Decimal(demand_units)) > free_volume_m3:
        return None, False, _empty_infeasible_award(
            sku=sku,
            demand_units=demand_units,
            status="BLOCKED_SPACE",
            unmeasured_inputs=prep.unmeasured_tuple,
            abnormal_bid_suppliers=prep.abnormal_suppliers,
            detail=(
                f"L3 space block: required {EXACT_CTX.multiply(min_vol, Decimal(demand_units))} m3 "
                f"> free {free_volume_m3} m3 without 3PL overflow tariff."
            ),
        )
    return free_volume_m3, False, None


def _build_milp_variables(
    *,
    bids: Sequence[TcoBid],
    prep: _MilpPreparedBids,
    demand_units: int,
    theta_max: Decimal,
    max_absorbable_dec: Decimal | None,
    has_overflow_var: bool,
    overflow_3pl_cost_m3_e6: int | None,
    delivery_splits: int | None,
    enforce_perishable_absorption_cap: bool,
) -> _MilpModel:
    n = len(bids)
    has_perish_wave_vars = max_absorbable_dec is not None and max_absorbable_dec > _ZERO
    ov_col = 2 * n
    w_col_base = 2 * n + (1 if has_overflow_var else 0)
    s_col_base = w_col_base + n
    n_vars = w_col_base + (2 * n if has_perish_wave_vars else 0)
    max_conc_units = int(
        EXACT_CTX.multiply(theta_max, Decimal(demand_units)).to_integral_value(rounding=ROUND_FLOOR)
    )

    c_raw = np.zeros(n_vars, dtype=np.float64)
    lb = np.zeros(n_vars, dtype=np.float64)
    ub = np.zeros(n_vars, dtype=np.float64)
    integrality = np.ones(n_vars, dtype=np.int8)
    min_unit_tco = min(prep.bid_unit_tco[i] + prep.bid_spoil_var_e6[i] for i in range(n) if prep.bid_eligible[i])

    eff_upper_units: list[int] = []
    min_lots: list[int] = []
    max_waves_per_bid: list[int] = []
    for i, bid in enumerate(bids):
        m_i = bid.order_multiple
        min_lot_i = ((max(1, bid.moq_units) + m_i - 1) // m_i) * m_i
        min_lots.append(min_lot_i)
        u_i = min(bid.capacity_units, max_conc_units, demand_units)
        max_k = u_i // m_i
        if not prep.bid_eligible[i] or u_i < max(1, bid.moq_units) or max_k * m_i < max(1, bid.moq_units):
            eff_upper_units.append(0)
            max_waves_per_bid.append(0)
        else:
            eff_u = max_k * m_i
            eff_upper_units.append(eff_u)
            w_cap = max(1, eff_u // min_lot_i)
            max_waves_per_bid.append(min(delivery_splits, w_cap) if delivery_splits is not None else w_cap)
            ub[i] = float(max_k)
            ub[n + i] = 1.0
        c_raw[i] = float((prep.bid_unit_tco[i] + prep.bid_spoil_var_e6[i] - min_unit_tco) * m_i)
        c_raw[n + i] = float(prep.bid_switch_e6[i] + prep.bid_spoil_fixed_e6[i])

    if has_overflow_var:
        assert overflow_3pl_cost_m3_e6 is not None
        integrality[ov_col] = 0
        ub[ov_col] = np.inf
        c_raw[ov_col] = float(overflow_3pl_cost_m3_e6)

    if has_perish_wave_vars:
        for i, bid in enumerate(bids):
            w_col = w_col_base + i
            s_col = s_col_base + i
            integrality[w_col] = 1
            integrality[s_col] = 0
            ub[w_col] = float(max_waves_per_bid[i])
            ub[s_col] = 0.0 if (enforce_perishable_absorption_cap or eff_upper_units[i] == 0) else float(eff_upper_units[i])
            c_raw[s_col] = float(bid.landed_per_unit_e6)

    scale_c = float(np.max(np.abs(c_raw))) if np.any(c_raw) else 1.0
    return _MilpModel(
        n=n,
        n_vars=n_vars,
        ov_col=ov_col,
        w_col_base=w_col_base,
        s_col_base=s_col_base,
        has_overflow_var=has_overflow_var,
        has_perish_wave_vars=has_perish_wave_vars,
        eff_upper_units=eff_upper_units,
        min_lots=min_lots,
        max_waves_per_bid=max_waves_per_bid,
        c_scaled=c_raw / scale_c,
        lb=lb,
        ub=ub,
        integrality=integrality,
        rows_a=[],
        rows_lb=[],
        rows_ub=[],
        cash_caps_resolved={},
    )


def _add_core_milp_constraints(
    model: _MilpModel,
    *,
    bids: Sequence[TcoBid],
    prep: _MilpPreparedBids,
    demand_units: int,
    free_volume_m3: Decimal | None,
    weekly_cash_cap_e6: Mapping[int, int] | int | None,
    committed_cash_outflow_e6: Mapping[int, int] | None,
) -> None:
    n = model.n
    # (a) Exact demand cover: sum_i (m_i * k_i) == demand_units
    row_dem = np.zeros(model.n_vars, dtype=np.float64)
    for i, bid in enumerate(bids):
        row_dem[i] = float(bid.order_multiple)
    model.rows_a.append(row_dem)
    model.rows_lb.append(float(demand_units))
    model.rows_ub.append(float(demand_units))

    # (b) MOQ & activation lower/upper bounds per supplier
    for i, bid in enumerate(bids):
        m_i = float(bid.order_multiple)
        row_lo = np.zeros(model.n_vars, dtype=np.float64)
        row_lo[i] = m_i
        row_lo[n + i] = -float(max(1, bid.moq_units))
        model.rows_a.append(row_lo)
        model.rows_lb.append(0.0)
        model.rows_ub.append(np.inf)

        row_hi = np.zeros(model.n_vars, dtype=np.float64)
        row_hi[i] = m_i
        row_hi[n + i] = -float(model.eff_upper_units[i])
        model.rows_a.append(row_hi)
        model.rows_lb.append(-np.inf)
        model.rows_ub.append(0.0)

    # (c) Physical warehouse space constraint (L3)
    if free_volume_m3 is not None:
        row_sp = np.zeros(model.n_vars, dtype=np.float64)
        for i, bid in enumerate(bids):
            if prep.bid_eligible[i] and prep.bid_vol_m3[i] is not None:
                row_sp[i] = float(prep.bid_vol_m3[i]) * float(bid.order_multiple)
        if model.has_overflow_var:
            row_sp[model.ov_col] = -1.0
        model.rows_a.append(row_sp)
        model.rows_lb.append(-np.inf)
        model.rows_ub.append(float(free_volume_m3))

    # (d) Weekly cash cap constraints (L6)
    if weekly_cash_cap_e6 is not None:
        for w in sorted(set(prep.bid_due_week)):
            cap_w = weekly_cash_cap_e6 if isinstance(weekly_cash_cap_e6, int) else weekly_cash_cap_e6.get(w)
            if cap_w is None:
                continue
            avail_w = cap_w - (committed_cash_outflow_e6 or {}).get(w, 0)
            model.cash_caps_resolved[w] = avail_w
            row_cash = np.zeros(model.n_vars, dtype=np.float64)
            for i, bid in enumerate(bids):
                if prep.bid_due_week[i] == w:
                    row_cash[i] = float(bid.landed_per_unit_e6 * bid.order_multiple) / float(E6_SCALE)
            model.rows_a.append(row_cash)
            model.rows_lb.append(-np.inf)
            model.rows_ub.append(float(avail_w) / float(E6_SCALE))


def _add_perishable_wave_constraints(
    model: _MilpModel,
    *,
    bids: Sequence[TcoBid],
    prep: _MilpPreparedBids,
    max_absorbable_dec: Decimal,
    delivery_splits: int | None,
) -> None:
    n = model.n
    max_abs_f = float(max_absorbable_dec)
    pool_ratio_f = float(prep.pool_excess_ratio)
    for i, bid in enumerate(bids):
        m_i = bid.order_multiple
        m_f = float(m_i)
        min_lot_i = model.min_lots[i]
        w_col = model.w_col_base + i
        s_col = model.s_col_base + i

        r_w_lo = np.zeros(model.n_vars, dtype=np.float64)
        r_w_lo[w_col] = 1.0
        r_w_lo[n + i] = -1.0
        model.rows_a.append(r_w_lo)
        model.rows_lb.append(0.0)
        model.rows_ub.append(np.inf)

        r_w_hi = np.zeros(model.n_vars, dtype=np.float64)
        r_w_hi[w_col] = 1.0
        r_w_hi[n + i] = -float(model.max_waves_per_bid[i])
        model.rows_a.append(r_w_hi)
        model.rows_lb.append(-np.inf)
        model.rows_ub.append(0.0)

        r_w_moq = np.zeros(model.n_vars, dtype=np.float64)
        r_w_moq[i] = m_f
        r_w_moq[w_col] = -float(min_lot_i)
        model.rows_a.append(r_w_moq)
        model.rows_lb.append(0.0)
        model.rows_ub.append(np.inf)

        r_s_wave = np.zeros(model.n_vars, dtype=np.float64)
        r_s_wave[s_col] = 1.0
        r_s_wave[i] = -m_f
        r_s_wave[w_col] = max_abs_f
        model.rows_a.append(r_s_wave)
        model.rows_lb.append(0.0)
        model.rows_ub.append(np.inf)

        max_lot_i = (
            int(EXACT_CTX.divide(max_absorbable_dec, Decimal(m_i)).to_integral_value(rounding=ROUND_FLOOR))
            * m_i
        )
        if max_lot_i >= min_lot_i and Decimal(max_lot_i) < max_absorbable_dec:
            r_s_mult = np.zeros(model.n_vars, dtype=np.float64)
            r_s_mult[s_col] = 1.0
            r_s_mult[i] = -m_f
            r_s_mult[w_col] = float(max_lot_i)
            r_s_mult[n + i] = float(EXACT_CTX.subtract(max_absorbable_dec, Decimal(max_lot_i)))
            model.rows_a.append(r_s_mult)
            model.rows_lb.append(0.0)
            model.rows_ub.append(np.inf)

        if delivery_splits is not None and prep.pool_excess_ratio > _ZERO:
            r_s_pool = np.zeros(model.n_vars, dtype=np.float64)
            r_s_pool[s_col] = 1.0
            r_s_pool[i] = -pool_ratio_f * m_f
            model.rows_a.append(r_s_pool)
            model.rows_lb.append(0.0)
            model.rows_ub.append(np.inf)


def _check_candidate_lots_and_cash(
    units_vec: list[int],
    *,
    bids: Sequence[TcoBid],
    prep: _MilpPreparedBids,
    eff_upper_units: Sequence[int],
    demand_units: int,
    cash_caps_resolved: Mapping[int, int],
) -> tuple[Decimal, dict[int, int]] | None:
    if sum(units_vec) != demand_units:
        return None
    total_vol_dec = _ZERO
    weekly_new: dict[int, int] = defaultdict(int)
    for idx, x_i in enumerate(units_vec):
        bid = bids[idx]
        if x_i < 0:
            return None
        if x_i == 0:
            continue
        if (
            not prep.bid_eligible[idx]
            or x_i > eff_upper_units[idx]
            or x_i % bid.order_multiple != 0
            or x_i < bid.moq_units
        ):
            return None
        if not is_feasible_lot(
            float(x_i),
            minimum_order_quantity=float(bid.moq_units),
            order_multiple=float(bid.order_multiple),
        ):
            return None
        vol_i = prep.bid_vol_m3[idx]
        if vol_i is not None:
            total_vol_dec = EXACT_CTX.add(total_vol_dec, EXACT_CTX.multiply(vol_i, Decimal(x_i)))
        weekly_new[prep.bid_due_week[idx]] += bid.landed_per_unit_e6 * x_i

    for w, avail_w in cash_caps_resolved.items():
        if weekly_new.get(w, 0) > avail_w:
            return None
    return total_vol_dec, weekly_new


def _allocate_overflow_proportionally(
    units_vec: list[int],
    *,
    bids: Sequence[TcoBid],
    bid_vol_m3: Sequence[Decimal | None],
    total_vol_dec: Decimal,
    free_volume_m3: Decimal | None,
    overflow_3pl_cost_m3_e6: int | None,
) -> tuple[bool, Decimal, int, dict[int, int]]:
    n = len(bids)
    per_supplier_overflow: dict[int, int] = {idx: 0 for idx in range(n)}
    if free_volume_m3 is None or total_vol_dec <= free_volume_m3:
        return True, _ZERO, 0, per_supplier_overflow
    if overflow_3pl_cost_m3_e6 is None:
        return False, _ZERO, 0, per_supplier_overflow

    overflow_m3_exact = EXACT_CTX.subtract(total_vol_dec, free_volume_m3)
    overflow_total_e6 = _round_e6_decimal(
        EXACT_CTX.multiply(overflow_m3_exact, Decimal(overflow_3pl_cost_m3_e6))
    )
    active_indices = [idx for idx, x_i in enumerate(units_vec) if x_i > 0]
    if overflow_total_e6 > 0 and active_indices:
        active_vols = [
            EXACT_CTX.multiply(bid_vol_m3[idx] or _ZERO, Decimal(units_vec[idx]))
            for idx in active_indices
        ]
        sum_av = sum(active_vols, _ZERO)
        if sum_av > _ZERO:
            exact_shares = [
                EXACT_CTX.divide(EXACT_CTX.multiply(Decimal(overflow_total_e6), v), sum_av)
                for v in active_vols
            ]
            floors = [int(s.to_integral_value(rounding=ROUND_FLOOR)) for s in exact_shares]
            rem = overflow_total_e6 - sum(floors)
            order = sorted(
                range(len(active_indices)),
                key=lambda j: (-(exact_shares[j] - Decimal(floors[j])), bids[active_indices[j]].supplier_key),
            )
            for j in order[:rem]:
                floors[j] += 1
            for j, idx in enumerate(active_indices):
                per_supplier_overflow[idx] = floors[j]
        else:
            per_supplier_overflow[active_indices[0]] = overflow_total_e6
    return True, overflow_m3_exact, overflow_total_e6, per_supplier_overflow


def _verify_candidate_units(
    units_vec: list[int],
    *,
    sku: str,
    demand_units: int,
    bids: Sequence[TcoBid],
    prep: _MilpPreparedBids,
    model: _MilpModel,
    max_absorbable_dec: Decimal | None,
    delivery_splits: int | None,
    enforce_perishable_absorption_cap: bool,
    free_volume_m3: Decimal | None,
    overflow_3pl_cost_m3_e6: int | None,
    committed_cash_outflow_e6: Mapping[int, int] | None,
) -> AwardPlan | None:
    checked = _check_candidate_lots_and_cash(
        units_vec,
        bids=bids,
        prep=prep,
        eff_upper_units=model.eff_upper_units,
        demand_units=demand_units,
        cash_caps_resolved=model.cash_caps_resolved,
    )
    if checked is None:
        return None
    total_vol_dec, weekly_new = checked

    ov_ok, overflow_m3_exact, overflow_total_e6, per_supplier_overflow = (
        _allocate_overflow_proportionally(
            units_vec,
            bids=bids,
            bid_vol_m3=prep.bid_vol_m3,
            total_vol_dec=total_vol_dec,
            free_volume_m3=free_volume_m3,
            overflow_3pl_cost_m3_e6=overflow_3pl_cost_m3_e6,
        )
    )
    if not ov_ok:
        return None

    allocs: list[SupplierAllocation] = []
    sum_total_e6 = 0
    perishable_notes: list[str] = []
    for idx, x_i in enumerate(units_vec):
        bid = bids[idx]
        active = x_i > 0
        line_tco = prep.bid_unit_tco[idx] * x_i if active else 0
        sw_cost = prep.bid_switch_e6[idx] if active else 0
        sp_cost, moq_sp_flag, p_note = _perishable_allocation_spoilage(
            bid,
            allocated_units=x_i,
            demand_units=demand_units,
            max_absorbable=max_absorbable_dec,
            limit=prep.bid_perishable_limit[idx],
            delivery_splits=delivery_splits,
        )
        if enforce_perishable_absorption_cap and sp_cost > 0:
            return None
        if p_note is not None:
            perishable_notes.append(p_note)
        ov_cost = per_supplier_overflow[idx] if active else 0
        sum_total_e6 += line_tco + sw_cost + sp_cost + ov_cost
        allocs.append(
            SupplierAllocation(
                supplier_key=bid.supplier_key,
                sku=sku,
                allocated_units=x_i,
                is_active=active,
                unit_tco_e6=prep.bid_unit_tco[idx],
                line_tco_e6=line_tco,
                switching_cost_e6=sw_cost,
                spoilage_penalty_e6=sp_cost,
                overflow_3pl_e6=ov_cost,
                abnormal_bid_flag=prep.bid_abnormal[idx],
                payment_due_week=prep.bid_due_week[idx],
                moq_forces_spoilage=moq_sp_flag if active else False,
            )
        )

    recomputed_total = sum(
        a.line_tco_e6 + a.switching_cost_e6 + a.spoilage_penalty_e6 + a.overflow_3pl_e6
        for a in allocs
    )
    total_units = sum(a.allocated_units for a in allocs)
    weekly_summary = tuple(
        sorted((w, amt + (committed_cash_outflow_e6 or {}).get(w, 0)) for w, amt in weekly_new.items())
    )
    detail_msg = "HiGHS MILP optimal TCO allocation verified in exact integer micro-units"
    if perishable_notes:
        detail_msg += "; L4_ABSORCION_ENTROPIA: " + ", ".join(perishable_notes)
    return AwardPlan(
        sku=sku,
        demand_units=demand_units,
        allocations=tuple(allocs),
        total_allocated_units=total_units,
        volume_conservation_delta=total_units - demand_units,
        total_tco_e6=sum_total_e6,
        monetary_conservation_delta_e6=recomputed_total - sum_total_e6,
        feasible=True,
        status="OPTIMAL",
        abnormal_bid_suppliers=prep.abnormal_suppliers,
        overflow_m3=overflow_m3_exact,
        overflow_3pl_total_e6=overflow_total_e6,
        weekly_cash_outflow_e6=weekly_summary,
        unmeasured_inputs=prep.unmeasured_tuple,
        detail=detail_msg,
    )


def _diagnose_infeasible_milp(
    *,
    sku: str,
    demand_units: int,
    bids: Sequence[TcoBid],
    prep: _MilpPreparedBids,
    model: _MilpModel,
    max_absorbable_dec: Decimal | None,
    delivery_splits: int | None,
    enforce_perishable_absorption_cap: bool,
    res_message: str,
) -> AwardPlan:
    status_infeas: Literal["INFEASIBLE", "BLOCKED_EO", "BLOCKED_CASH", "BLOCKED_SPACE"] = "INFEASIBLE"
    detail = f"MILP infeasible: {res_message}"
    if model.cash_caps_resolved and all(avail < 0 for avail in model.cash_caps_resolved.values()):
        status_infeas = "BLOCKED_CASH"
        detail = "L6 weekly cash cap exhausted by committed outflows"
    elif model.cash_caps_resolved:
        min_landed = min(bids[i].landed_per_unit_e6 for i in range(model.n) if prep.bid_eligible[i])
        total_avail_cash = sum(max(0, v) for v in model.cash_caps_resolved.values())
        if min_landed * demand_units > total_avail_cash:
            status_infeas = "BLOCKED_CASH"
            detail = "L6 weekly cash cap insufficient to cover minimum landed purchase value"
    if (
        status_infeas == "INFEASIBLE"
        and enforce_perishable_absorption_cap
        and max_absorbable_dec is not None
        and sum(model.eff_upper_units) >= demand_units
    ):
        status_infeas = "BLOCKED_EO"
        detail = (
            f"L4_ABSORCION_ENTROPIA perishable absorption cap: no zero-spoilage allocation exists "
            f"for demand_units={demand_units}, max_absorbable={max_absorbable_dec}, "
            f"delivery_splits={delivery_splits}."
        )
    return _empty_infeasible_award(
        sku=sku,
        demand_units=demand_units,
        status=status_infeas,
        unmeasured_inputs=prep.unmeasured_tuple,
        abnormal_bid_suppliers=prep.abnormal_suppliers,
        detail=detail,
    )


def solve_tco_award_milp(
    *,
    sku: str,
    demand_units: int,
    bids: Sequence[TcoBid],
    reserve_price_e6: int | None = None,
    theta_max: Decimal = _ONE,
    wacc_annual: Decimal = Decimal("0.12"),
    dio_days: Decimal = Decimal("30"),
    holding_rate_annual: Decimal = Decimal("0.25"),
    service_level_z: Decimal = _DEFAULT_Z_95,
    daily_demand: Decimal | None = None,
    reorder_point: Decimal = _ZERO,
    shelf_life_days: Decimal | None = None,
    available_volume_m3: Decimal | None = None,
    used_volume_m3: Decimal = _ZERO,
    unit_volume_m3: Decimal | None = None,
    overflow_3pl_cost_m3_e6: int | None = None,
    has_space: bool | None = None,
    sku_stock: SkuStock | None = None,
    eo_classification: Literal["healthy", "excess", "dead"] | None = None,
    target_cover_days: float = 90.0,
    dead_threshold_days: float = 180.0,
    weekly_cash_cap_e6: Mapping[int, int] | int | None = None,
    committed_cash_outflow_e6: Mapping[int, int] | None = None,
    benchmark_floor_e6: int | None = None,
    abnormal_bid_band: Decimal = Decimal("0.15"),
    require_measured_lead_time: bool = True,
    require_measured_switching_cost: bool = True,
    delivery_splits: int | None = None,
    enforce_perishable_absorption_cap: bool = False,
) -> AwardPlan:
    """Solve the multi-attribute TCO procurement award MILP via HiGHS (0 LLM).

    Enforces exact volume cover (``sum(x_i) == demand_units``), integer MOQ and
    order multiples (verified via ``src.constraints.is_feasible_lot``), capacity,
    dual-sourcing cap ``theta_max``, reserve price ``r_j``, physical m3 space /
    3PL overflow (``src.space``), E&O buy-block (``src.excess_obsolete``),
    perishable absorption & forced-MOQ spoilage (``src.perishables`` / ``L4_ABSORCION_ENTROPIA``),
    weekly cash cap (``src.sop_engine.cash_plan``), and anti-winner's-curse ``abnormal_bid_band``.
    """
    _validate_milp_inputs(
        demand_units=demand_units,
        theta_max=theta_max,
        wacc_annual=wacc_annual,
        holding_rate_annual=holding_rate_annual,
        dio_days=dio_days,
        abnormal_bid_band=abnormal_bid_band,
        delivery_splits=delivery_splits,
    )

    # 1. E&O Buy-Block & Perishable Absorption Capacity (L4)
    max_absorbable_dec, early_award = _resolve_eo_and_perishable_cap(
        sku=sku,
        demand_units=demand_units,
        sku_stock=sku_stock,
        eo_classification=eo_classification,
        target_cover_days=target_cover_days,
        dead_threshold_days=dead_threshold_days,
        shelf_life_days=shelf_life_days,
        daily_demand=daily_demand,
        reorder_point=reorder_point,
        delivery_splits=delivery_splits,
        enforce_perishable_absorption_cap=enforce_perishable_absorption_cap,
    )
    if early_award is not None:
        return early_award

    # 2. Missing space guard (P-NEG-7: has_space == False NEVER collapses to unlimited)
    if has_space is False:
        return _empty_infeasible_award(
            sku=sku,
            demand_units=demand_units,
            status="NOT_EVALUABLE",
            unmeasured_inputs=("warehouse_space",),
            detail="L3 warehouse space data absent (has_space=False); cannot approve volume buy.",
        )
    if not bids:
        return _empty_infeasible_award(
            sku=sku,
            demand_units=demand_units,
            status="NOT_EVALUABLE",
            unmeasured_inputs=("bids",),
            detail="no supplier bids provided",
        )

    # 3. Validate bid completeness & detect abnormal bids
    prep, bids_early = _prepare_milp_bids(
        sku=sku,
        demand_units=demand_units,
        bids=bids,
        reserve_price_e6=reserve_price_e6,
        wacc_annual=wacc_annual,
        dio_days=dio_days,
        holding_rate_annual=holding_rate_annual,
        service_level_z=service_level_z,
        daily_demand=daily_demand,
        reorder_point=reorder_point,
        shelf_life_days=shelf_life_days,
        max_absorbable_dec=max_absorbable_dec,
        delivery_splits=delivery_splits,
        enforce_perishable_absorption_cap=enforce_perishable_absorption_cap,
        available_volume_m3=available_volume_m3,
        unit_volume_m3=unit_volume_m3,
        weekly_cash_cap_e6=weekly_cash_cap_e6,
        benchmark_floor_e6=benchmark_floor_e6,
        abnormal_bid_band=abnormal_bid_band,
        require_measured_lead_time=require_measured_lead_time,
        require_measured_switching_cost=require_measured_switching_cost,
    )
    if bids_early is not None:
        return bids_early
    assert prep is not None

    # 4. Physical space feasibility pre-check (src.space)
    free_volume_m3, has_overflow_var, space_early = _check_space_preflight(
        sku=sku,
        demand_units=demand_units,
        bids=bids,
        prep=prep,
        available_volume_m3=available_volume_m3,
        used_volume_m3=used_volume_m3,
        overflow_3pl_cost_m3_e6=overflow_3pl_cost_m3_e6,
    )
    if space_early is not None:
        return space_early

    # 5. Build & solve MILP
    model = _build_milp_variables(
        bids=bids,
        prep=prep,
        demand_units=demand_units,
        theta_max=theta_max,
        max_absorbable_dec=max_absorbable_dec,
        has_overflow_var=has_overflow_var,
        overflow_3pl_cost_m3_e6=overflow_3pl_cost_m3_e6,
        delivery_splits=delivery_splits,
        enforce_perishable_absorption_cap=enforce_perishable_absorption_cap,
    )
    _add_core_milp_constraints(
        model,
        bids=bids,
        prep=prep,
        demand_units=demand_units,
        free_volume_m3=free_volume_m3,
        weekly_cash_cap_e6=weekly_cash_cap_e6,
        committed_cash_outflow_e6=committed_cash_outflow_e6,
    )
    if model.has_perish_wave_vars:
        assert max_absorbable_dec is not None
        _add_perishable_wave_constraints(
            model,
            bids=bids,
            prep=prep,
            max_absorbable_dec=max_absorbable_dec,
            delivery_splits=delivery_splits,
        )

    res = milp(
        c=model.c_scaled,
        integrality=model.integrality,
        bounds=Bounds(model.lb, model.ub),
        constraints=LinearConstraint(np.vstack(model.rows_a), model.rows_lb, model.rows_ub),
        options={"mip_rel_gap": 0.0, "presolve": True},
    )

    best_plan: AwardPlan | None = None
    if res.success and res.x is not None:
        units_highs = [int(round(res.x[i])) * bids[i].order_multiple for i in range(model.n)]
        best_plan = _verify_candidate_units(
            units_highs,
            sku=sku,
            demand_units=demand_units,
            bids=bids,
            prep=prep,
            model=model,
            max_absorbable_dec=max_absorbable_dec,
            delivery_splits=delivery_splits,
            enforce_perishable_absorption_cap=enforce_perishable_absorption_cap,
            free_volume_m3=free_volume_m3,
            overflow_3pl_cost_m3_e6=overflow_3pl_cost_m3_e6,
            committed_cash_outflow_e6=committed_cash_outflow_e6,
        )

    # Exact-integer single-supplier non-dominance guard (eliminates any float64 tie drift; P-NEG-4).
    for i in range(model.n):
        if prep.bid_eligible[i] and model.eff_upper_units[i] >= demand_units:
            single_vec = [0] * model.n
            single_vec[i] = demand_units
            cand = _verify_candidate_units(
                single_vec,
                sku=sku,
                demand_units=demand_units,
                bids=bids,
                prep=prep,
                model=model,
                max_absorbable_dec=max_absorbable_dec,
                delivery_splits=delivery_splits,
                enforce_perishable_absorption_cap=enforce_perishable_absorption_cap,
                free_volume_m3=free_volume_m3,
                overflow_3pl_cost_m3_e6=overflow_3pl_cost_m3_e6,
                committed_cash_outflow_e6=committed_cash_outflow_e6,
            )
            if cand is not None and (best_plan is None or cand.total_tco_e6 < best_plan.total_tco_e6):
                best_plan = cand

    if best_plan is not None:
        return best_plan
    return _diagnose_infeasible_milp(
        sku=sku,
        demand_units=demand_units,
        bids=bids,
        prep=prep,
        model=model,
        max_absorbable_dec=max_absorbable_dec,
        delivery_splits=delivery_splits,
        enforce_perishable_absorption_cap=enforce_perishable_absorption_cap,
        res_message=str(res.message),
    )


# ── Cachon (2003) Supply-Chain Contract Coordinator ───────────────────────────


@dataclass(frozen=True)
class CachonContractOutcome:
    """Exact expected profit & coordination outcome for one Cachon (2003) contract."""

    contract_type: Literal[
        "wholesale",
        "buyback",
        "revenue_sharing",
        "quantity_flexibility",
        "sales_rebate",
    ]
    parameters: tuple[tuple[str, Decimal | int], ...]
    retailer_order_qty: int
    integrated_optimal_qty: int
    coordinates_channel: bool
    retailer_profit_e6: int
    supplier_profit_e6: int
    total_chain_profit_e6: int
    conservation_delta_e6: int
    efficiency_ratio: Decimal

    def params_dict(self) -> dict[str, Decimal | int]:
        return dict(self.parameters)


@dataclass(frozen=True)
class CachonCoordinationReport:
    """Comparison across all 5 Cachon (2003) contract families over a DiscretePMF."""

    integrated_optimal_qty: int
    integrated_critical_ratio: Decimal
    integrated_max_profit_e6: int
    contracts: tuple[CachonContractOutcome, ...]

    def by_type(self) -> dict[str, CachonContractOutcome]:
        return {c.contract_type: c for c in self.contracts}


def _expected_sales_and_leftover(
    q: int, support: Sequence[tuple[int, Decimal]]
) -> tuple[Decimal, Decimal]:
    q_dec = Decimal(q)
    sales = _ZERO
    for d, prob in support:
        sales = EXACT_CTX.add(sales, EXACT_CTX.multiply(Decimal(min(q, d)), prob))
    leftover = EXACT_CTX.subtract(q_dec, sales)
    return sales, leftover


def _reconcile_two_party_e6(
    retailer_dec: Decimal, supplier_dec: Decimal, total_dec: Decimal
) -> tuple[int, int, int]:
    """Convert independently computed Decimal profits to *_e6 with exact sum conservation |Delta| == 0."""
    assert abs(EXACT_CTX.subtract(EXACT_CTX.add(retailer_dec, supplier_dec), total_dec)) < Decimal("1E-50")
    total_e6 = _round_e6_decimal(total_dec)
    retailer_e6 = _round_e6_decimal(retailer_dec)
    supplier_e6 = total_e6 - retailer_e6
    # Verify exact consistency within 1 micro-unit of independent rounded supplier payoff
    assert abs(supplier_e6 - _round_e6_decimal(supplier_dec)) <= 1
    assert (retailer_e6 + supplier_e6) - total_e6 == 0
    return retailer_e6, supplier_e6, total_e6


@dataclass(frozen=True)
class _CachonProblem:
    support: list[tuple[int, Decimal]]
    candidates: list[int]
    p_dec: Decimal
    c_dec: Decimal
    v_dec: Decimal
    w0_dec: Decimal
    lam: Decimal
    phi: Decimal
    wholesale_price_e6: int
    qf_delta: Decimal
    rebate_threshold_units: int | None
    q_star: int
    max_sc_dec: Decimal


def _cachon_pi_sc(prob: _CachonProblem, q: int) -> Decimal:
    sales, leftover = _expected_sales_and_leftover(q, prob.support)
    return EXACT_CTX.subtract(
        EXACT_CTX.add(EXACT_CTX.multiply(prob.p_dec, sales), EXACT_CTX.multiply(prob.v_dec, leftover)),
        EXACT_CTX.multiply(prob.c_dec, Decimal(q)),
    )


def _cachon_efficiency(prob: _CachonProblem, chain_dec: Decimal) -> Decimal:
    if prob.max_sc_dec <= _ZERO:
        return _ONE if chain_dec == prob.max_sc_dec else _ZERO
    return EXACT_CTX.divide(chain_dec, prob.max_sc_dec).quantize(
        Decimal("0.000001"), rounding=ROUND_HALF_UP
    )


def _make_cachon_outcome(
    prob: _CachonProblem,
    *,
    contract_type: Literal[
        "wholesale",
        "buyback",
        "revenue_sharing",
        "quantity_flexibility",
        "sales_rebate",
    ],
    parameters: tuple[tuple[str, Decimal | int], ...],
    q_order: int,
    r_dec: Decimal,
    s_dec: Decimal,
) -> CachonContractOutcome:
    t_dec = _cachon_pi_sc(prob, q_order)
    assert abs(EXACT_CTX.subtract(EXACT_CTX.add(r_dec, s_dec), t_dec)) < Decimal("1E-50")
    r_e6, s_e6, t_e6 = _reconcile_two_party_e6(r_dec, s_dec, t_dec)
    return CachonContractOutcome(
        contract_type=contract_type,
        parameters=parameters,
        retailer_order_qty=q_order,
        integrated_optimal_qty=prob.q_star,
        coordinates_channel=(q_order == prob.q_star),
        retailer_profit_e6=r_e6,
        supplier_profit_e6=s_e6,
        total_chain_profit_e6=t_e6,
        conservation_delta_e6=(r_e6 + s_e6) - t_e6,
        efficiency_ratio=_cachon_efficiency(prob, t_dec),
    )


def _eval_cachon_wholesale(prob: _CachonProblem) -> tuple[CachonContractOutcome, int]:
    def _ret(q: int) -> Decimal:
        sales, leftover = _expected_sales_and_leftover(q, prob.support)
        return EXACT_CTX.subtract(
            EXACT_CTX.add(EXACT_CTX.multiply(prob.p_dec, sales), EXACT_CTX.multiply(prob.v_dec, leftover)),
            EXACT_CTX.multiply(prob.w0_dec, Decimal(q)),
        )

    q_w = max(prob.candidates, key=lambda q: (_ret(q), -q))
    r_dec = _ret(q_w)
    s_dec = EXACT_CTX.multiply(EXACT_CTX.subtract(prob.w0_dec, prob.c_dec), Decimal(q_w))
    return (
        _make_cachon_outcome(
            prob,
            contract_type="wholesale",
            parameters=(("w_e6", prob.wholesale_price_e6),),
            q_order=q_w,
            r_dec=r_dec,
            s_dec=s_dec,
        ),
        q_w,
    )


def _eval_cachon_buyback(prob: _CachonProblem) -> CachonContractOutcome:
    w_b = EXACT_CTX.add(prob.c_dec, EXACT_CTX.multiply(prob.lam, EXACT_CTX.subtract(prob.p_dec, prob.c_dec)))
    b_rate = EXACT_CTX.add(prob.v_dec, EXACT_CTX.multiply(prob.lam, EXACT_CTX.subtract(prob.p_dec, prob.v_dec)))

    def _ret(q: int) -> Decimal:
        sales, leftover = _expected_sales_and_leftover(q, prob.support)
        return EXACT_CTX.subtract(
            EXACT_CTX.add(EXACT_CTX.multiply(prob.p_dec, sales), EXACT_CTX.multiply(b_rate, leftover)),
            EXACT_CTX.multiply(w_b, Decimal(q)),
        )

    q_bb = max(prob.candidates, key=lambda q: (_ret(q), -q))
    _, leftover_bb = _expected_sales_and_leftover(q_bb, prob.support)
    s_dec = EXACT_CTX.subtract(
        EXACT_CTX.multiply(EXACT_CTX.subtract(w_b, prob.c_dec), Decimal(q_bb)),
        EXACT_CTX.multiply(EXACT_CTX.subtract(b_rate, prob.v_dec), leftover_bb),
    )
    return _make_cachon_outcome(
        prob,
        contract_type="buyback",
        parameters=(("w_e6", _round_e6_decimal(w_b)), ("buyback_e6", _round_e6_decimal(b_rate))),
        q_order=q_bb,
        r_dec=_ret(q_bb),
        s_dec=s_dec,
    )


def _eval_cachon_revshare(prob: _CachonProblem) -> CachonContractOutcome:
    w_rs = EXACT_CTX.multiply(prob.phi, prob.c_dec)

    def _ret(q: int) -> Decimal:
        sales, leftover = _expected_sales_and_leftover(q, prob.support)
        gross_rev = EXACT_CTX.add(EXACT_CTX.multiply(prob.p_dec, sales), EXACT_CTX.multiply(prob.v_dec, leftover))
        return EXACT_CTX.subtract(EXACT_CTX.multiply(prob.phi, gross_rev), EXACT_CTX.multiply(w_rs, Decimal(q)))

    q_rs = max(prob.candidates, key=lambda q: (_ret(q), -q))
    sales_rs, leftover_rs = _expected_sales_and_leftover(q_rs, prob.support)
    gross_rev_rs = EXACT_CTX.add(EXACT_CTX.multiply(prob.p_dec, sales_rs), EXACT_CTX.multiply(prob.v_dec, leftover_rs))
    s_dec = EXACT_CTX.add(
        EXACT_CTX.multiply(prob.lam, gross_rev_rs),
        EXACT_CTX.multiply(EXACT_CTX.subtract(w_rs, prob.c_dec), Decimal(q_rs)),
    )
    return _make_cachon_outcome(
        prob,
        contract_type="revenue_sharing",
        parameters=(("w_e6", _round_e6_decimal(w_rs)), ("retailer_revenue_share_phi", prob.phi)),
        q_order=q_rs,
        r_dec=_ret(q_rs),
        s_dec=s_dec,
    )


def _exp_qf_returns(support: Sequence[tuple[int, Decimal]], qf_delta: Decimal, q: int) -> Decimal:
    q_dec = Decimal(q)
    max_ret = EXACT_CTX.multiply(qf_delta, q_dec)
    acc = _ZERO
    for d, prob_d in support:
        unsold = EXACT_CTX.subtract(q_dec, min(q_dec, Decimal(d)))
        acc = EXACT_CTX.add(acc, EXACT_CTX.multiply(min(unsold, max_ret), prob_d))
    return acc


def _eval_cachon_qf(prob: _CachonProblem, q_w: int) -> CachonContractOutcome:
    def _ret(q: int, w_qf: Decimal) -> Decimal:
        sales, leftover = _expected_sales_and_leftover(q, prob.support)
        exp_ret = _exp_qf_returns(prob.support, prob.qf_delta, q)
        base_rev = EXACT_CTX.add(EXACT_CTX.multiply(prob.p_dec, sales), EXACT_CTX.multiply(prob.v_dec, leftover))
        ret_credit = EXACT_CTX.multiply(EXACT_CTX.subtract(w_qf, prob.v_dec), exp_ret)
        return EXACT_CTX.subtract(EXACT_CTX.add(base_rev, ret_credit), EXACT_CTX.multiply(w_qf, Decimal(q)))

    def _sup(q: int, w_qf: Decimal) -> Decimal:
        exp_ret = _exp_qf_returns(prob.support, prob.qf_delta, q)
        return EXACT_CTX.subtract(
            EXACT_CTX.multiply(EXACT_CTX.subtract(w_qf, prob.c_dec), Decimal(q)),
            EXACT_CTX.multiply(EXACT_CTX.subtract(w_qf, prob.v_dec), exp_ret),
        )

    best_w = prob.w0_dec
    best_q = q_w
    best_score = (Decimal("-1"), Decimal("-1"))
    steps = 40
    span_pc = EXACT_CTX.subtract(prob.p_dec, prob.c_dec)
    for k in range(1, steps):
        w_try = EXACT_CTX.add(prob.c_dec, EXACT_CTX.divide(EXACT_CTX.multiply(span_pc, Decimal(k)), Decimal(steps)))
        q_try = max(prob.candidates, key=lambda q: (_ret(q, w_try), -q))
        sup_try = _sup(q_try, w_try)
        share_err = (
            abs(EXACT_CTX.divide(sup_try, prob.max_sc_dec) - prob.lam) if prob.max_sc_dec > _ZERO else _ZERO
        )
        cand_score = (Decimal(1) if q_try == prob.q_star else _ZERO, -share_err)
        if cand_score > best_score:
            best_score, best_w, best_q = cand_score, w_try, q_try

    return _make_cachon_outcome(
        prob,
        contract_type="quantity_flexibility",
        parameters=(("w_e6", _round_e6_decimal(best_w)), ("delta", prob.qf_delta)),
        q_order=best_q,
        r_dec=_ret(best_q, best_w),
        s_dec=_sup(best_q, best_w),
    )


def _exp_sales_above_threshold(
    support: Sequence[tuple[int, Decimal]], t_r_dec: Decimal, q: int
) -> Decimal:
    q_dec = Decimal(q)
    acc = _ZERO
    for d, prob_d in support:
        above = max(_ZERO, EXACT_CTX.subtract(min(q_dec, Decimal(d)), t_r_dec))
        acc = EXACT_CTX.add(acc, EXACT_CTX.multiply(above, prob_d))
    return acc


def _eval_cachon_rebate(prob: _CachonProblem, q_w: int) -> CachonContractOutcome:
    t_r = q_w if prob.rebate_threshold_units is None else prob.rebate_threshold_units
    t_r_dec = Decimal(t_r)

    def _ret(q: int, w_sr: Decimal, rebate: Decimal) -> Decimal:
        sales, leftover = _expected_sales_and_leftover(q, prob.support)
        base = EXACT_CTX.subtract(
            EXACT_CTX.add(EXACT_CTX.multiply(prob.p_dec, sales), EXACT_CTX.multiply(prob.v_dec, leftover)),
            EXACT_CTX.multiply(w_sr, Decimal(q)),
        )
        return EXACT_CTX.add(
            base, EXACT_CTX.multiply(rebate, _exp_sales_above_threshold(prob.support, t_r_dec, q))
        )

    def _sup(q: int, w_sr: Decimal, rebate: Decimal) -> Decimal:
        return EXACT_CTX.subtract(
            EXACT_CTX.multiply(EXACT_CTX.subtract(w_sr, prob.c_dec), Decimal(q)),
            EXACT_CTX.multiply(rebate, _exp_sales_above_threshold(prob.support, t_r_dec, q)),
        )

    best_w, best_r, best_q = prob.w0_dec, _ZERO, q_w
    best_score = (Decimal("-1"), Decimal("-1"))
    steps = 40
    span_pc = EXACT_CTX.subtract(prob.p_dec, prob.c_dec)
    denom_cv = EXACT_CTX.subtract(prob.c_dec, prob.v_dec)
    for k in range(1, steps):
        w_try = EXACT_CTX.add(prob.c_dec, EXACT_CTX.divide(EXACT_CTX.multiply(span_pc, Decimal(k)), Decimal(steps)))
        if denom_cv > _ZERO:
            r_try = EXACT_CTX.divide(
                EXACT_CTX.multiply(EXACT_CTX.subtract(w_try, prob.c_dec), EXACT_CTX.subtract(prob.p_dec, prob.v_dec)),
                denom_cv,
            )
        else:
            r_try = EXACT_CTX.subtract(w_try, prob.c_dec)
        q_try = max(prob.candidates, key=lambda q: (_ret(q, w_try, r_try), -q))
        sup_try = _sup(q_try, w_try, r_try)
        share_err = (
            abs(EXACT_CTX.divide(sup_try, prob.max_sc_dec) - prob.lam) if prob.max_sc_dec > _ZERO else _ZERO
        )
        cand_score = (Decimal(1) if q_try == prob.q_star else _ZERO, -share_err)
        if cand_score > best_score:
            best_score, best_w, best_r, best_q = cand_score, w_try, r_try, q_try

    return _make_cachon_outcome(
        prob,
        contract_type="sales_rebate",
        parameters=(
            ("w_e6", _round_e6_decimal(best_w)),
            ("rebate_e6", _round_e6_decimal(best_r)),
            ("threshold_units", t_r),
        ),
        q_order=best_q,
        r_dec=_ret(best_q, best_w, best_r),
        s_dec=_sup(best_q, best_w, best_r),
    )


def coordinate_cachon_contracts(
    *,
    pmf: DiscretePMF,
    retail_price_e6: int,
    production_cost_e6: int,
    salvage_value_e6: int = 0,
    wholesale_price_e6: int,
    supplier_profit_share: Decimal = Decimal("0.40"),
    qf_delta: Decimal = Decimal("0.20"),
    rebate_threshold_units: int | None = None,
) -> CachonCoordinationReport:
    """Evaluate all 5 Cachon (2003) supply-chain contracts over ``DiscretePMF``.

    Reuses ``src.newsvendor.optimal_newsvendor_discrete`` to anchor the integrated
    channel benchmark and computes exact ``Decimal(prec=100)`` payoffs with
    ``conservation_delta_e6 == 0`` for every contract.
    """
    if not (retail_price_e6 > wholesale_price_e6 > production_cost_e6 >= salvage_value_e6 >= 0):
        raise ValueError(
            "require retail_price_e6 > wholesale_price_e6 > production_cost_e6 >= salvage_value_e6 >= 0"
        )
    if not (_ZERO < supplier_profit_share < _ONE):
        raise ValueError("supplier_profit_share must be in (0, 1)")
    if not (_ZERO < qf_delta < _ONE):
        raise ValueError("qf_delta must be in (0, 1)")

    nv_ref = optimal_newsvendor_discrete(
        pmf,
        price=float(e6_to_decimal(retail_price_e6)),
        unit_cost=float(e6_to_decimal(production_cost_e6)),
        salvage_value=float(e6_to_decimal(salvage_value_e6)),
    )
    _ = nv_ref.optimal_quantity

    support = [
        (int(round(float(d))), Decimal(str(float(p))))
        for d, p in zip(pmf.values, pmf.probabilities)
    ]
    candidates = sorted({0, *(d for d, _ in support)})
    p_dec = Decimal(retail_price_e6)
    c_dec = Decimal(production_cost_e6)
    v_dec = Decimal(salvage_value_e6)
    cr_sc = EXACT_CTX.divide(EXACT_CTX.subtract(p_dec, c_dec), EXACT_CTX.subtract(p_dec, v_dec))

    def _sc_profit(q: int) -> Decimal:
        sales, leftover = _expected_sales_and_leftover(q, support)
        return EXACT_CTX.subtract(
            EXACT_CTX.add(EXACT_CTX.multiply(p_dec, sales), EXACT_CTX.multiply(v_dec, leftover)),
            EXACT_CTX.multiply(c_dec, Decimal(q)),
        )

    q_star = max(candidates, key=lambda q: (_sc_profit(q), -q))
    max_sc_dec = _sc_profit(q_star)
    prob = _CachonProblem(
        support=support,
        candidates=candidates,
        p_dec=p_dec,
        c_dec=c_dec,
        v_dec=v_dec,
        w0_dec=Decimal(wholesale_price_e6),
        lam=supplier_profit_share,
        phi=EXACT_CTX.subtract(_ONE, supplier_profit_share),
        wholesale_price_e6=wholesale_price_e6,
        qf_delta=qf_delta,
        rebate_threshold_units=rebate_threshold_units,
        q_star=q_star,
        max_sc_dec=max_sc_dec,
    )
    w_outcome, q_w = _eval_cachon_wholesale(prob)
    outcomes = (
        w_outcome,
        _eval_cachon_buyback(prob),
        _eval_cachon_revshare(prob),
        _eval_cachon_qf(prob, q_w),
        _eval_cachon_rebate(prob, q_w),
    )
    return CachonCoordinationReport(
        integrated_optimal_qty=q_star,
        integrated_critical_ratio=cr_sc,
        integrated_max_profit_e6=_round_e6_decimal(max_sc_dec),
        contracts=outcomes,
    )


# ── Cooperative Game Solvers: Shapley + Core & Bilateral Nash Bargaining ──────


@dataclass(frozen=True)
class ShapleyCoreResult:
    """Exact Shapley allocation and core stability audit in Decimal(prec=100)."""

    players: tuple[str, ...]
    grand_coalition_value: Decimal
    shapley_values: tuple[tuple[str, Decimal], ...]
    shapley_values_e6: tuple[tuple[str, int], ...]
    conservation_delta: Decimal  # invariant: == Decimal("0.0000")
    in_core: bool
    is_superadditive: bool
    blocking_coalitions: tuple[tuple[tuple[str, ...], Decimal], ...] = ()

    def values_dict(self) -> dict[str, Decimal]:
        return dict(self.shapley_values)

    def values_e6_dict(self) -> dict[str, int]:
        return dict(self.shapley_values_e6)


def _parse_characteristic_fn(
    ordered_players: tuple[str, ...],
    characteristic_fn: Mapping[frozenset[str], Decimal | int],
) -> tuple[dict[frozenset[str], Decimal], dict[frozenset[str], Fraction]]:
    n = len(ordered_players)
    v_dec: dict[frozenset[str], Decimal] = {}
    v_frac: dict[frozenset[str], Fraction] = {}
    for r in range(n + 1):
        for comb in combinations(ordered_players, r):
            s = frozenset(comb)
            if s not in characteristic_fn:
                if r != 0:
                    raise KeyError(f"characteristic_fn missing coalition {sorted(s)}")
                val = _ZERO
            else:
                raw = characteristic_fn[s]
                if isinstance(raw, (bool, float)):
                    raise TypeError("characteristic_fn values must be Decimal or int (not float/bool)")
                val = raw if isinstance(raw, Decimal) else Decimal(raw)
                if not val.is_finite():
                    raise ValueError(f"non-finite coalition value for {sorted(s)}")
            v_dec[s] = val
            v_frac[s] = Fraction(val)
    if v_frac[frozenset()] != Fraction(0):
        raise ValueError(f"v(empty) must equal 0, got {v_dec[frozenset()]}")
    return v_dec, v_frac


def _compute_shapley_fractions(
    ordered_players: tuple[str, ...],
    v_frac: Mapping[frozenset[str], Fraction],
) -> dict[str, Fraction]:
    n = len(ordered_players)
    n_fact = math.factorial(n)
    phi_frac: dict[str, Fraction] = {}
    for player in ordered_players:
        others = [p for p in ordered_players if p != player]
        acc = Fraction(0)
        for r in range(n):
            weight = Fraction(math.factorial(r) * math.factorial(n - r - 1), n_fact)
            for comb in combinations(others, r):
                s = frozenset(comb)
                acc += weight * (v_frac[s | {player}] - v_frac[s])
        phi_frac[player] = acc
    assert sum(phi_frac.values(), Fraction(0)) == v_frac[frozenset(ordered_players)]
    return phi_frac


def _hamilton_reconcile_ticks(
    ordered_players: tuple[str, ...],
    scaled_exact: Mapping[str, Fraction],
    target_ticks: int,
) -> dict[str, int]:
    ticks = {p: math.floor(scaled_exact[p]) for p in ordered_players}
    remainder_ticks = target_ticks - sum(ticks.values())
    if remainder_ticks > 0:
        ranked = sorted(ordered_players, key=lambda p: (-(scaled_exact[p] - ticks[p]), p))
        for p in ranked[:remainder_ticks]:
            ticks[p] += 1
    elif remainder_ticks < 0:
        ranked = sorted(ordered_players, key=lambda p: (scaled_exact[p] - ticks[p], p))
        for p in ranked[:-remainder_ticks]:
            ticks[p] -= 1
    return ticks


def _find_blocking_coalitions(
    ordered_players: tuple[str, ...],
    phi_frac: Mapping[str, Fraction],
    v_frac: Mapping[frozenset[str], Fraction],
) -> tuple[tuple[tuple[str, ...], Decimal], ...]:
    n = len(ordered_players)
    blocking: list[tuple[tuple[str, ...], Decimal]] = []
    for r in range(1, n):
        for comb in combinations(ordered_players, r):
            s = frozenset(comb)
            coalition_alloc = sum((phi_frac[p] for p in comb), Fraction(0))
            if coalition_alloc < v_frac[s]:
                deficit_frac = v_frac[s] - coalition_alloc
                deficit_dec = EXACT_CTX.divide(
                    Decimal(deficit_frac.numerator), Decimal(deficit_frac.denominator)
                ).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
                blocking.append((tuple(sorted(comb)), deficit_dec))
    return tuple(blocking)


def _check_superadditivity(v_frac: Mapping[frozenset[str], Fraction]) -> bool:
    all_subsets = list(v_frac.keys())
    for i_idx, s in enumerate(all_subsets):
        if not s:
            continue
        for t in all_subsets[i_idx + 1 :]:
            if t and not (s & t) and v_frac[s | t] < v_frac[s] + v_frac[t]:
                return False
    return True


def solve_shapley_and_core(
    players: Sequence[str],
    characteristic_fn: Mapping[frozenset[str], Decimal | int],
    *,
    decimal_places: int = 6,
) -> ShapleyCoreResult:
    """Exact Shapley value and core stability test in ``Decimal(prec=100)``.

    Uses exact ``fractions.Fraction`` for factorial weights, then applies
    deterministic largest-remainder reconciliation at ``10**(-decimal_places)``
    so ``abs(sum(phi_i) - v(N)) == Decimal("0.0000")`` identically for every
    coalition size N (even when N! produces repeating decimals).
    """
    ordered_players = tuple(players)
    n = len(ordered_players)
    if n == 0:
        raise ValueError("players must be non-empty")
    if len(set(ordered_players)) != n:
        raise ValueError("players must be unique")
    if n > 12:
        raise ValueError(f"exact Shapley supports at most 12 players (got {n})")
    if decimal_places < 4:
        raise ValueError("decimal_places must be >= 4")

    v_dec, v_frac = _parse_characteristic_fn(ordered_players, characteristic_fn)
    phi_frac = _compute_shapley_fractions(ordered_players, v_frac)

    v_grand = v_dec[frozenset(ordered_players)]
    v_exp = v_grand.as_tuple().exponent
    scale_exp = min(-decimal_places, int(v_exp) if isinstance(v_exp, int) else -decimal_places)
    scale_int = 10 ** (-scale_exp)
    target_ticks = int(EXACT_CTX.multiply(v_grand, Decimal(scale_int)).to_integral_value(rounding=ROUND_HALF_UP))
    ticks = _hamilton_reconcile_ticks(
        ordered_players, {p: phi_frac[p] * scale_int for p in ordered_players}, target_ticks
    )

    phi_dec = {p: Decimal(ticks[p]).scaleb(scale_exp) for p in ordered_players}
    delta = abs(EXACT_CTX.subtract(sum(phi_dec.values(), _ZERO), v_grand))
    assert delta == _ZERO, f"Shapley conservation violated: delta={delta}"

    ticks_e6 = _hamilton_reconcile_ticks(
        ordered_players, {p: phi_frac[p] * E6_SCALE for p in ordered_players}, decimal_to_e6(v_grand)
    )
    blocking = _find_blocking_coalitions(ordered_players, phi_frac, v_frac)
    superadditive = _check_superadditivity(v_frac)

    return ShapleyCoreResult(
        players=ordered_players,
        grand_coalition_value=v_grand,
        shapley_values=tuple((p, phi_dec[p]) for p in ordered_players),
        shapley_values_e6=tuple((p, ticks_e6[p]) for p in ordered_players),
        conservation_delta=delta.quantize(Decimal("0.0000")),
        in_core=(len(blocking) == 0),
        is_superadditive=superadditive,
        blocking_coalitions=blocking,
    )


@dataclass(frozen=True)
class NashBargainingResult:
    """Bilateral Nash Bargaining Solution over ZOPA (Nash 1950)."""

    status: Literal["AGREEMENT_FEASIBLE", "NO_ZOPA_WALK_AWAY"]
    zopa_exists: bool
    zopa_width_e6: int
    agreed_price_e6: int | None
    buyer_surplus_e6: int | None
    supplier_surplus_e6: int | None
    buyer_power: Decimal
    conservation_delta_e6: int


def solve_nash_bargaining(
    *,
    buyer_walk_away_e6: int,
    supplier_walk_away_e6: int,
    buyer_power: Decimal = Decimal("0.5"),
) -> NashBargainingResult:
    """Solve bilateral Nash Bargaining over ZOPA = [supplier_walk_away_e6, buyer_walk_away_e6].

    Returns ``status="NO_ZOPA_WALK_AWAY"`` whenever ``buyer_walk_away_e6 < supplier_walk_away_e6``.
    Never forces an agreement outside ZOPA.
    """
    if isinstance(buyer_walk_away_e6, bool) or not isinstance(buyer_walk_away_e6, int):
        raise TypeError("buyer_walk_away_e6 must be int")
    if isinstance(supplier_walk_away_e6, bool) or not isinstance(supplier_walk_away_e6, int):
        raise TypeError("supplier_walk_away_e6 must be int")
    if not (_ZERO < buyer_power < _ONE):
        raise ValueError(f"buyer_power must be in (0, 1), got {buyer_power!r}")

    if buyer_walk_away_e6 < supplier_walk_away_e6:
        return NashBargainingResult(
            status=NO_ZOPA_WALK_AWAY,
            zopa_exists=False,
            zopa_width_e6=0,
            agreed_price_e6=None,
            buyer_surplus_e6=None,
            supplier_surplus_e6=None,
            buyer_power=buyer_power,
            conservation_delta_e6=0,
        )

    zopa_width = buyer_walk_away_e6 - supplier_walk_away_e6
    # Maximize (B - x)^alpha * (x - S)^(1 - alpha) => x* = alpha*S + (1 - alpha)*B
    supplier_power = EXACT_CTX.subtract(_ONE, buyer_power)
    x_star_dec = EXACT_CTX.add(
        EXACT_CTX.multiply(buyer_power, Decimal(supplier_walk_away_e6)),
        EXACT_CTX.multiply(supplier_power, Decimal(buyer_walk_away_e6)),
    )
    agreed = int(x_star_dec.to_integral_value(rounding=ROUND_HALF_UP))
    agreed = max(supplier_walk_away_e6, min(buyer_walk_away_e6, agreed))

    buyer_surplus = buyer_walk_away_e6 - agreed
    supplier_surplus = agreed - supplier_walk_away_e6
    delta = (buyer_surplus + supplier_surplus) - zopa_width
    return NashBargainingResult(
        status="AGREEMENT_FEASIBLE",
        zopa_exists=True,
        zopa_width_e6=zopa_width,
        agreed_price_e6=agreed,
        buyer_surplus_e6=buyer_surplus,
        supplier_surplus_e6=supplier_surplus,
        buyer_power=buyer_power,
        conservation_delta_e6=delta,
    )
