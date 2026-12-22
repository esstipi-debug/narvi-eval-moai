"""Level-0 working-capital valuation of preventable approval and handoff latency.

Translates measurable queue and handoff delays from `l0_approval_steps` into safety-stock and
pipeline working capital (Vandeput eq. 6.4-6.5 & 4.3) without touching a live ERP:

  - Requires an explicit `step_class` and `calendar` contract in the export (fail-closed
    NOT_EVALUABLE otherwise, avoiding false queue attribution on Net-30 payment terms or
    undeclared calendars).
  - Excludes `CONTRACTUAL_TERM` and `SYSTEM_PAUSE` placebo rows before any delay or variance
    aggregation.
  - Fails closed if any `approval_steps` row was unreadable or lacks metadata, and keeps totals
    strictly segregated by currency in integer minor units.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Context, Decimal, localcontext
from statistics import NormalDist, StatisticsError

from ..money import MoneyError, currency_exponent
from .contract import (
    APPROVAL_STEPS,
    STEP_CLASS_APPROVAL_QUEUE,
    STEP_CLASS_HANDOFF_WAIT,
    Level0Error,
)
from .p2p_assertions import NOT_EVALUABLE, _require_iso_day

EVALUATED = "EVALUATED"
_EXACT = Context(prec=50)
_SECONDS_PER_DAY = Decimal(86400)
_PREVENTABLE = frozenset((STEP_CLASS_APPROVAL_QUEUE, STEP_CLASS_HANDOFF_WAIT))
_REQUIRED_COLUMNS = ("step_class", "calendar")


def _require_nonneg_decimal(value: object, name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise Level0Error("INVALID_DEMAND_PROFILE", f"{name} must be a finite non-negative Decimal, got {value!r}.")
    return value


@dataclass(frozen=True)
class SkuDemandProfile:
    """Caller-supplied demand and lead-time baseline for one SKU, in one currency."""

    sku: str
    currency: str
    unit_cost_minor: int
    mean_daily_demand: Decimal
    daily_demand_std: Decimal
    base_lead_time_days: Decimal
    base_lead_time_std_days: Decimal = Decimal("0")

    def __post_init__(self) -> None:
        if not isinstance(self.sku, str) or not self.sku.strip():
            raise Level0Error("INVALID_DEMAND_PROFILE", "sku must be a non-empty string.")
        object.__setattr__(self, "sku", self.sku.strip())
        try:
            currency_exponent(self.currency)
        except MoneyError as bad_currency:
            raise Level0Error("INVALID_DEMAND_PROFILE", bad_currency.detail) from bad_currency
        object.__setattr__(self, "currency", self.currency.strip().upper())
        cost = self.unit_cost_minor
        if isinstance(cost, bool) or not isinstance(cost, int) or cost <= 0:
            raise Level0Error(
                "INVALID_DEMAND_PROFILE", f"unit_cost_minor must be a positive int, got {cost!r}."
            )
        _require_nonneg_decimal(self.mean_daily_demand, "mean_daily_demand")
        _require_nonneg_decimal(self.daily_demand_std, "daily_demand_std")
        _require_nonneg_decimal(self.base_lead_time_days, "base_lead_time_days")
        _require_nonneg_decimal(self.base_lead_time_std_days, "base_lead_time_std_days")


@dataclass(frozen=True)
class SkuLatencyCost:
    """Safety-stock and pipeline working-capital impact of preventable delays for one SKU."""

    sku: str
    currency: str
    step_count: int
    mean_delay_days: Decimal
    delay_std_days: Decimal
    baseline_ss_minor: int
    delayed_ss_minor: int
    delta_ss_minor: int
    added_pipeline_minor: int
    total_added_capital_minor: int


@dataclass(frozen=True)
class CurrencyLatencyTotals:
    """Exact integer minor-unit totals for one currency."""

    currency: str
    sku_count: int
    baseline_ss_minor: int
    delayed_ss_minor: int
    delta_ss_minor: int
    added_pipeline_minor: int
    total_added_capital_minor: int


@dataclass(frozen=True)
class LatencyCostReport:
    """Working-capital impact report (EVALUATED or NOT_EVALUABLE)."""

    status: str
    reason: str | None = None
    cycle_service_level: Decimal | None = None
    evaluated_steps: int = 0
    excluded_placebo_steps: int = 0
    unreadable_rows: int = 0
    per_sku: tuple[SkuLatencyCost, ...] = ()
    totals_by_currency: Mapping[str, CurrencyLatencyTotals] = field(default_factory=dict)


def _z_factor(cycle_service_level: Decimal) -> Decimal:
    if isinstance(cycle_service_level, bool) or not isinstance(cycle_service_level, Decimal):
        raise Level0Error("SERVICE_LEVEL_OUT_OF_RANGE", "cycle_service_level must be a Decimal in (0, 1).")
    if not cycle_service_level.is_finite() or not (Decimal("0") < cycle_service_level < Decimal("1")):
        raise Level0Error(
            "SERVICE_LEVEL_OUT_OF_RANGE",
            f"cycle_service_level must lie in (0, 1), got {cycle_service_level!r}.",
        )
    csl_float = float(cycle_service_level)
    if not (0.0 < csl_float < 1.0):
        raise Level0Error(
            "SERVICE_LEVEL_OUT_OF_RANGE",
            f"cycle_service_level {cycle_service_level!r} collapses under float conversion.",
        )
    try:
        z_val = NormalDist().inv_cdf(csl_float)
    except StatisticsError as exc:
        raise Level0Error("SERVICE_LEVEL_OUT_OF_RANGE", str(exc)) from exc
    return Decimal(str(z_val))


def _index_profiles(profiles: Sequence[SkuDemandProfile]) -> dict[str, SkuDemandProfile]:
    indexed: dict[str, SkuDemandProfile] = {}
    for profile in profiles:
        if profile.sku in indexed:
            raise Level0Error("DUPLICATE_SKU_PROFILE", f"Duplicate demand profile for SKU {profile.sku!r}.")
        indexed[profile.sku] = profile
    return indexed


def _round_minor(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _compute_sku_cost(profile: SkuDemandProfile, durations_s: Sequence[int], z: Decimal) -> SkuLatencyCost:
    with localcontext(_EXACT):
        delays = [Decimal(sec) / _SECONDS_PER_DAY for sec in durations_s]
        n = len(delays)
        mean_delay = sum(delays, Decimal("0")) / Decimal(n)
        if n >= 2:
            sq = sum(((d - mean_delay) ** 2 for d in delays), Decimal("0"))
            std_delay = (sq / Decimal(n - 1)).sqrt()
        else:
            std_delay = Decimal("0")

        mu_d = profile.mean_daily_demand
        sd_d = profile.daily_demand_std
        base_lt = profile.base_lead_time_days
        base_lt_std = profile.base_lead_time_std_days
        cost = Decimal(profile.unit_cost_minor)

        var_0 = base_lt * (sd_d ** 2) + (base_lt_std ** 2) * (mu_d ** 2)
        var_1 = (base_lt + mean_delay) * (sd_d ** 2) + (base_lt_std ** 2 + std_delay ** 2) * (mu_d ** 2)
        ss0_minor = _round_minor(z * var_0.sqrt() * cost)
        ss1_minor = _round_minor(z * var_1.sqrt() * cost)
        delta_ss = ss1_minor - ss0_minor
        pipeline_minor = _round_minor(mu_d * mean_delay * cost)
        return SkuLatencyCost(
            sku=profile.sku,
            currency=profile.currency,
            step_count=n,
            mean_delay_days=mean_delay.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
            delay_std_days=std_delay.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
            baseline_ss_minor=ss0_minor,
            delayed_ss_minor=ss1_minor,
            delta_ss_minor=delta_ss,
            added_pipeline_minor=pipeline_minor,
            total_added_capital_minor=delta_ss + pipeline_minor,
        )


def _aggregate_by_currency(items: Sequence[SkuLatencyCost]) -> dict[str, CurrencyLatencyTotals]:
    grouped: dict[str, list[SkuLatencyCost]] = defaultdict(list)
    for item in items:
        grouped[item.currency].append(item)
    return {
        currency: CurrencyLatencyTotals(
            currency=currency,
            sku_count=len(rows),
            baseline_ss_minor=sum(r.baseline_ss_minor for r in rows),
            delayed_ss_minor=sum(r.delayed_ss_minor for r in rows),
            delta_ss_minor=sum(r.delta_ss_minor for r in rows),
            added_pipeline_minor=sum(r.added_pipeline_minor for r in rows),
            total_added_capital_minor=sum(r.total_added_capital_minor for r in rows),
        )
        for currency, rows in sorted(grouped.items())
    }


def _check_unreadable_steps(conn: sqlite3.Connection, scope: str) -> int:
    rej = int(conn.execute("SELECT COUNT(*) FROM l0_rejections WHERE kind = ?", (APPROVAL_STEPS,)).fetchone()[0])
    blank = int(
        conn.execute(
            "SELECT COUNT(*) FROM l0_approval_steps WHERE substr(started_at_utc, 1, 10) >= ? "
            "AND (step_class IS NULL OR calendar IS NULL OR TRIM(calendar) = '')",
            (scope,),
        ).fetchone()[0]
    )
    return rej + blank


def estimate_approval_latency_capital(
    conn: sqlite3.Connection,
    *,
    sku_profiles: Sequence[SkuDemandProfile],
    in_scope_from: str,
    cycle_service_level: Decimal,
) -> LatencyCostReport:
    """Value preventable approval/handoff delays as safety-stock and pipeline working capital."""
    meta = dict(conn.execute("SELECT key, value FROM l0_meta").fetchall())
    if "provided" not in meta:
        raise Level0Error("CANONICAL_DB_EMPTY", "No normalizer has filled this database.")
    scope = _require_iso_day(in_scope_from)
    z = _z_factor(cycle_service_level)
    profiles = _index_profiles(sku_profiles)

    provided = frozenset(filter(None, meta["provided"].split(",")))
    if APPROVAL_STEPS not in provided:
        return LatencyCostReport(
            NOT_EVALUABLE, reason=f"NO_SOURCE:{APPROVAL_STEPS}", cycle_service_level=cycle_service_level
        )

    cols = frozenset(filter(None, meta.get(f"columns:{APPROVAL_STEPS}", "").split(",")))
    lacking = [f"{APPROVAL_STEPS}.{field}" for field in _REQUIRED_COLUMNS if field not in cols]
    if lacking:
        return LatencyCostReport(
            NOT_EVALUABLE, reason=f"NO_COLUMN:{','.join(lacking)}", cycle_service_level=cycle_service_level
        )

    bad_rows = _check_unreadable_steps(conn, scope)
    if bad_rows > 0:
        return LatencyCostReport(
            NOT_EVALUABLE,
            reason="UNREADABLE_APPROVAL_STEPS",
            cycle_service_level=cycle_service_level,
            unreadable_rows=bad_rows,
        )

    delays_by_sku: dict[str, list[int]] = defaultdict(list)
    excluded = 0
    evaluated_steps = 0
    for sku, step_class, elapsed_s in conn.execute(
        "SELECT sku, step_class, elapsed_seconds FROM l0_approval_steps WHERE substr(started_at_utc, 1, 10) >= ? "
        "ORDER BY started_at_utc, step_key, source, source_row",
        (scope,),
    ):
        if step_class not in _PREVENTABLE:
            excluded += 1
            continue
        if sku in profiles:
            delays_by_sku[sku].append(int(elapsed_s))
            evaluated_steps += 1

    if not delays_by_sku:
        return LatencyCostReport(
            NOT_EVALUABLE,
            reason="NO_SKU_MATCH",
            cycle_service_level=cycle_service_level,
            excluded_placebo_steps=excluded,
        )

    per_sku = tuple(_compute_sku_cost(profiles[sku], delays_by_sku[sku], z) for sku in sorted(delays_by_sku))
    totals = _aggregate_by_currency(per_sku)
    return LatencyCostReport(
        status=EVALUATED,
        cycle_service_level=cycle_service_level,
        evaluated_steps=evaluated_steps,
        excluded_placebo_steps=excluded,
        unreadable_rows=0,
        per_sku=per_sku,
        totals_by_currency=totals,
    )
