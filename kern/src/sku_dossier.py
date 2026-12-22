"""Governed technical dossier for a canonical SKU (Phase 2).

Composes Kern's existing engines (``nosilo_core.entities``, ``src.seasonality``,
``src.forecastability``, ``src.outliers``, ``src.excess_obsolete``, ``src.alerting``,
``src.financial_kpis``, ``src.sku_signals``, and ``jobs.inventory_optimization``)
into one coherent read model without introducing a mutable god-object or a fake
0-100 composite score.
"""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

from nosilo_core.access import BUCKET, DROP, RESTRICTED, Capability, Principal
from nosilo_core.entities import SqliteEntityStore, StoredConflict
from nosilo_core.entities.model import encode_natural_key_value
from src.alerting import detect_events
from src.classification import SkuClassification
from src.entities import SKU, SKU_SITE
from src.excess_obsolete import DEAD, EXCESS, HEALTHY, SkuStock, classify_sku
from src.financial_kpis import (
    days_inventory_outstanding,
    gmroi,
    inventory_to_sales,
    inventory_turns,
    sell_through,
)
from src.forecastability import classify_series
from src.outliers import scan_outliers
from src.seasonality import SeasonalProfile, seasonal_profile
from src.sku_signals import (
    MeasuredSignal,
    compute_observed_replenishment_cadence,
    read_signals_from_state,
)
from src.state.store import StateStore


class _SkuRecommendationLike(Protocol):
    """Structural contract for replenishment recommendations (keeps Layer 1 decoupled from jobs)."""

    policy_kind: str
    method: str
    reorder_point: float | None
    safety_stock: float | None
    order_quantity: float | None
    order_up_to: float | None
    service_level: float | None
    lead_periods: float | None
    orders_per_year: float | None
    replenishment_interval_days: float | None
    on_hand: float | None
    on_order: float | None
    inventory_position: float | None
    order_now: bool | None
    order_qty_now: float | None
    lot_rule: str | None
    horizon_verdict: str | None
    perishable_verdict: str | None
    forecast: float | None
    observed_mean_per_period: float | None
    status: str | None


HEALTH_STATUSES: frozenset[str] = frozenset({"ok", "watch", "critical", "not_measured"})
ORTHOGONAL_AXES: tuple[str, ...] = (
    "availability",
    "forecastability",
    "excess_obsolescence",
    "physical_integrity",
    "quality",
)


@dataclass(frozen=True)
class OrthogonalHealthAxis:
    """One non-compensatory diagnostic axis of SKU health."""

    axis: str
    status: str
    summary: str
    evidence: Mapping[str, Any]

    def __post_init__(self) -> None:
        if self.axis not in ORTHOGONAL_AXES:
            raise ValueError(f"unknown health axis {self.axis!r}")
        if self.status not in HEALTH_STATUSES:
            raise ValueError(f"unknown health status {self.status!r}")


@dataclass(frozen=True)
class SkuDossier:
    """Read-only governed technical sheet for one canonical SKU."""

    nosilo_id: str | None
    sku_code: str
    as_of: str
    known_at: str
    location_id: str | None
    master: Mapping[str, Any]
    site_context: Mapping[str, Any]
    withheld: Mapping[str, str]
    xrefs: tuple[str, ...]
    historical_aliases: tuple[str, ...]
    open_conflicts: tuple[StoredConflict, ...]
    seasonality: SeasonalProfile | None
    demand_profile: Mapping[str, Any]
    replenishment: Mapping[str, Any]
    financials: Mapping[str, Any]
    signals: Mapping[str, MeasuredSignal]
    health_axes: tuple[OrthogonalHealthAxis, ...]
    provenance: Mapping[str, Any]
    missing_inputs: tuple[str, ...]


def _resolve_sku_id(entity_store: SqliteEntityStore, token: str, *, as_of: str, known_at: str) -> str | None:
    if entity_store.as_of(token, valid_at=as_of, known_at=known_at) is not None:
        return token
    for key_name in ("sku_code", "gtin"):
        found = entity_store.find_by_natural_key(SKU.name, key_name, token)
        if found is not None:
            return found
    alias_hit = entity_store.historical_aliases(SKU.name, "sku_code").get(token)
    if alias_hit is not None:
        return alias_hit
    return None


def _finite_or_none(val: object) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _pick_float(mapping: Mapping[str, Any] | None, key: str) -> float | None:
    if mapping is None or key not in mapping:
        return None
    return _finite_or_none(mapping[key])


def _read_entity_version(
    entity_store: SqliteEntityStore,
    entity_id: str,
    *,
    principal: Principal | None,
    capability: Capability | None,
    purpose: str,
    as_of: str,
    known_at: str,
    error_label: str,
) -> tuple[dict[str, Any], dict[str, str], dict[str, str]]:
    if principal is not None:
        res = entity_store.read(
            entity_id,
            principal=principal,
            purpose=purpose,
            capability=capability,
            valid_at=as_of,
            known_at=known_at,
        )
        if not res.allowed:
            raise PermissionError(
                f"access denied for {error_label}: {res.decision.reason_code}"
            )
        if not entity_id or res.version is None:
            return {}, dict(res.withheld), {}
        sources = {
            k: str(fv.provenance.source)
            for k, fv in res.version.fields.items()
            if res.withheld.get(k) != DROP
        }
        return dict(res.values), dict(res.withheld), sources

    if not entity_id:
        return {}, {}, {}
    ver = entity_store.as_of(entity_id, valid_at=as_of, known_at=known_at)
    if ver is None:
        return {}, {}, {}
    sources = {k: str(fv.provenance.source) for k, fv in ver.fields.items()}
    return dict(ver.attributes), {}, sources


def _read_site_context(
    entity_store: SqliteEntityStore,
    *,
    nosilo_id: str,
    location_nosilo_id: str,
    principal: Principal | None,
    capability: Capability | None,
    purpose: str,
    as_of: str,
    known_at: str,
) -> tuple[dict[str, Any], dict[str, str], dict[str, str]]:
    comp_val = encode_natural_key_value(
        {"sku_nosilo_id": nosilo_id, "location_nosilo_id": location_nosilo_id},
        ("sku_nosilo_id", "location_nosilo_id"),
    )
    if comp_val is None:
        return {}, {}, {}
    site_id = entity_store.find_by_natural_key(
        SKU_SITE.name, "sku_nosilo_id+location_nosilo_id", comp_val
    )
    if site_id is None:
        return {}, {}, {}
    return _read_entity_version(
        entity_store,
        site_id,
        principal=principal,
        capability=capability,
        purpose=purpose,
        as_of=as_of,
        known_at=known_at,
        error_label="SKU site context",
    )


def _load_identity_and_site(
    sku_token: str,
    *,
    entity_store: SqliteEntityStore | None,
    location_nosilo_id: str | None,
    principal: Principal | None,
    capability: Capability | None,
    purpose: str,
    as_of: str,
    known_at: str,
    missing_inputs: list[str],
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "nosilo_id": None,
        "sku_code": sku_token,
        "master": {},
        "site_context": {},
        "withheld": {},
        "xrefs": (),
        "historical_aliases": (),
        "open_conflicts": (),
        "field_sources": {},
        "site_sources": {},
    }
    if entity_store is None:
        missing_inputs.append("entity_store")
        return out

    nosilo_id = _resolve_sku_id(entity_store, sku_token, as_of=as_of, known_at=known_at)
    out["nosilo_id"] = nosilo_id
    if principal is not None or nosilo_id is not None:
        master, wh, field_sources = _read_entity_version(
            entity_store,
            nosilo_id or "",
            principal=principal,
            capability=capability,
            purpose=purpose,
            as_of=as_of,
            known_at=known_at,
            error_label="SKU dossier",
        )
        out["master"] = master
        out["withheld"].update(wh)
        out["field_sources"] = field_sources
        if master:
            out["sku_code"] = str(master.get("sku_code") or sku_token)

    if nosilo_id is None:
        return out

    out["xrefs"] = tuple(str(x.source) for x in entity_store.xrefs(nosilo_id))
    all_aliases = entity_store.historical_aliases(SKU.name, "sku_code")
    out["historical_aliases"] = tuple(
        sorted(code for code, nid in all_aliases.items() if nid == nosilo_id)
    )
    out["open_conflicts"] = entity_store.conflicts(nosilo_id=nosilo_id)

    if location_nosilo_id is not None:
        site_ctx, site_wh, site_src = _read_site_context(
            entity_store,
            nosilo_id=nosilo_id,
            location_nosilo_id=location_nosilo_id,
            principal=principal,
            capability=capability,
            purpose=purpose,
            as_of=as_of,
            known_at=known_at,
        )
        out["site_context"] = site_ctx
        out["withheld"].update(site_wh)
        out["site_sources"] = site_src
    return out


def _signal_is_missing(resolved_signals: Mapping[str, MeasuredSignal], key: str) -> bool:
    if not resolved_signals:
        return True
    sig = resolved_signals.get(key)
    return sig is not None and sig.epistemic_class == "not_measured"


def _fetch_state_signals(
    state_store: StateStore | None,
    *,
    nosilo_id: str | None,
    sku_code: str,
    as_of: str,
    window_days: int,
    demand_history: Sequence[float] | None,
    location_nosilo_id: str | None,
    supplier_id: str | None,
) -> dict[str, MeasuredSignal]:
    if state_store is None:
        return {}
    key_for_state = nosilo_id or sku_code
    key_col = "nosilo_id" if nosilo_id is not None else "product_id"
    throughput_map: dict[str, float] = {}
    if demand_history is not None:
        throughput_map[key_for_state] = float(sum(float(v) for v in demand_history))
    return dict(
        read_signals_from_state(
            state_store,
            [key_for_state],
            as_of=as_of,
            window_days=window_days,
            throughput_by_key=throughput_map,
            location_id=location_nosilo_id,
            supplier_id=supplier_id,
            key_col=key_col,
        ).get(key_for_state, {})
    )


def _resolve_signals_and_missing(
    *,
    nosilo_id: str | None,
    sku_code: str,
    as_of: str,
    window_days: int,
    state_store: StateStore | None,
    signals: Mapping[str, MeasuredSignal] | None,
    demand_history: Sequence[float] | None,
    location_nosilo_id: str | None,
    supplier_id: str | None,
    order_dates: Sequence[str] | None,
    capability: Capability | None,
    principal: Principal | None,
    withheld: dict[str, str],
    missing_inputs: list[str],
) -> tuple[dict[str, MeasuredSignal], bool]:
    if signals is not None:
        resolved = dict(signals)
    else:
        resolved = _fetch_state_signals(
            state_store,
            nosilo_id=nosilo_id,
            sku_code=sku_code,
            as_of=as_of,
            window_days=window_days,
            demand_history=demand_history,
            location_nosilo_id=location_nosilo_id,
            supplier_id=supplier_id,
        )

    if order_dates is not None:
        obs_gap, obs_opy = compute_observed_replenishment_cadence(
            order_dates, as_of=as_of, window_days=max(window_days, 365)
        )
        resolved.setdefault("observed_replenishment_interval_days", obs_gap)
        resolved.setdefault("observed_orders_per_year", obs_opy)
    else:
        missing_inputs.append("order_history")

    clearance = capability.max_sensitivity if capability is not None else None
    theft_allowed = (principal is None) or (clearance == RESTRICTED)
    if not theft_allowed and "confirmed_theft_rate" in resolved:
        resolved.pop("confirmed_theft_rate", None)
        withheld["confirmed_theft_rate"] = DROP

    if _signal_is_missing(resolved, "ira_rate"):
        missing_inputs.append("cycle_counts")
    if _signal_is_missing(resolved, "observed_defect_rate"):
        missing_inputs.append("quality_inspections")
    if theft_allowed and _signal_is_missing(resolved, "confirmed_theft_rate"):
        missing_inputs.append("loss_incidents")
    return resolved, theft_allowed


def _build_demand_section(
    sku_code: str,
    demand_history: Sequence[float] | None,
    period_labels: Sequence[str] | None,
    classification: SkuClassification | None,
    *,
    cost_withheld: bool,
    missing_inputs: list[str],
) -> tuple[SeasonalProfile | None, dict[str, Any], Any, Any]:
    season_prof: SeasonalProfile | None = None
    demand_profile: dict[str, Any] = {}
    outlier_report = None
    fc_class = None

    if demand_history is not None and len(demand_history) > 0:
        season_prof = seasonal_profile(demand_history, period_labels=period_labels)
        fc_class = classify_series(sku_code, demand_history)
        outlier_report = scan_outliers(demand_history, season_length=season_prof.season_length)
        demand_profile = {
            "adi": _finite_or_none(fc_class.adi),
            "cv2": _finite_or_none(fc_class.cv2),
            "quadrant": fc_class.quadrant,
            "recommended_method": fc_class.recommended_method,
            "n_periods": fc_class.n_periods,
            "nonzero_periods": fc_class.nonzero_periods,
            "n_outliers": outlier_report.n_flagged,
            "outlier_periods": outlier_report.flagged,
            "outlier_reason": outlier_report.reason,
        }
    else:
        missing_inputs.append("demand_history")

    if classification is not None:
        demand_profile.update({
            "abc": classification.abc,
            "xyz": classification.xyz,
            "cell": classification.cell,
            "target_service_level": classification.service_level,
            "class_policy": classification.policy,
            "mean_demand": _finite_or_none(classification.mean_demand),
            "cv": _finite_or_none(classification.cv),
        })
        if not cost_withheld:
            demand_profile["annual_value"] = _finite_or_none(classification.annual_value)

    return season_prof, demand_profile, fc_class, outlier_report


def _build_replenishment_section(
    recommendation: _SkuRecommendationLike | None,
    resolved_signals: Mapping[str, MeasuredSignal],
    *,
    periods_per_year: float,
    missing_inputs: list[str],
) -> dict[str, Any]:
    replenishment: dict[str, Any] = {}
    if recommendation is not None:
        if hasattr(recommendation, "replenishment_cadence"):
            orders_yr, interval_days = recommendation.replenishment_cadence(
                periods_per_year=periods_per_year
            )
        else:
            orders_yr = recommendation.orders_per_year
            interval_days = recommendation.replenishment_interval_days
        replenishment = {
            "policy_kind": recommendation.policy_kind,
            "method": recommendation.method,
            "reorder_point": _finite_or_none(recommendation.reorder_point),
            "safety_stock": _finite_or_none(recommendation.safety_stock),
            "order_quantity": _finite_or_none(recommendation.order_quantity),
            "order_up_to": _finite_or_none(recommendation.order_up_to),
            "service_level": _finite_or_none(recommendation.service_level),
            "lead_periods": _finite_or_none(recommendation.lead_periods),
            "orders_per_year": _finite_or_none(orders_yr),
            "replenishment_interval_days": _finite_or_none(interval_days),
            "on_hand": _finite_or_none(recommendation.on_hand),
            "on_order": _finite_or_none(recommendation.on_order),
            "on_order_measured": recommendation.on_order is not None,
            "inventory_position": _finite_or_none(recommendation.inventory_position),
            "order_now": recommendation.order_now,
            "order_qty_now": _finite_or_none(recommendation.order_qty_now),
            "lot_rule": recommendation.lot_rule,
            "horizon_verdict": recommendation.horizon_verdict,
            "perishable_verdict": recommendation.perishable_verdict,
        }
    else:
        missing_inputs.append("inventory_policy")

    obs_gap_sig = resolved_signals.get("observed_replenishment_interval_days")
    obs_opy_sig = resolved_signals.get("observed_orders_per_year")
    if obs_gap_sig is not None:
        replenishment["observed_replenishment_interval_days"] = obs_gap_sig.value
        replenishment["observed_orders_per_year"] = obs_opy_sig.value if obs_opy_sig else None
        replenishment["observed_cadence_samples"] = obs_gap_sig.sample_size
    return replenishment


def _apply_pair_kpi(fn: Any, left: float | None, right: float | None) -> Any:
    if left is None or right is None:
        return None
    return fn(left, right)


def _build_financials_section(
    financial_inputs: Mapping[str, float] | None,
    *,
    cost_withheld: bool,
    missing_inputs: list[str],
) -> dict[str, Any]:
    if financial_inputs is None:
        missing_inputs.append("financial_inputs")
        return {}
    if cost_withheld:
        return {}
    cogs = _pick_float(financial_inputs, "cogs")
    avg_inv = _pick_float(financial_inputs, "avg_inventory_value")
    margin = _pick_float(financial_inputs, "gross_margin")
    units_sold = _pick_float(financial_inputs, "units_sold")
    units_on_hand = _pick_float(financial_inputs, "units_on_hand")
    net_sales = _pick_float(financial_inputs, "net_sales")
    return {
        "inventory_turns": _apply_pair_kpi(inventory_turns, cogs, avg_inv),
        "dio_days": _apply_pair_kpi(days_inventory_outstanding, avg_inv, cogs),
        "gmroi": _apply_pair_kpi(gmroi, margin, avg_inv),
        "sell_through": _apply_pair_kpi(sell_through, units_sold, units_on_hand),
        "inventory_to_sales": _apply_pair_kpi(inventory_to_sales, avg_inv, net_sales),
    }


def _coalesce_rec_float(
    stock_snapshot: Mapping[str, float | None] | None,
    key: str,
    recommendation: _SkuRecommendationLike | None,
    attr: str,
) -> float | None:
    val = _pick_float(stock_snapshot, key)
    if val is None and recommendation is not None:
        return _finite_or_none(getattr(recommendation, attr, None))
    return val


def _resolve_stock_inputs(
    stock_snapshot: Mapping[str, float | None] | None,
    recommendation: _SkuRecommendationLike | None,
    periods_per_year: float,
    missing_inputs: list[str],
) -> tuple[float | None, float | None, float | None, float | None]:
    on_hand = _coalesce_rec_float(stock_snapshot, "on_hand", recommendation, "on_hand")
    on_order = _coalesce_rec_float(stock_snapshot, "on_order", recommendation, "on_order")
    rop = _coalesce_rec_float(stock_snapshot, "reorder_point", recommendation, "reorder_point")
    daily_demand = _pick_float(stock_snapshot, "daily_demand")
    if daily_demand is None and recommendation is not None:
        rate = recommendation.forecast
        if rate is None:
            rate = recommendation.observed_mean_per_period
        if rate is not None and periods_per_year > 0:
            daily_demand = float(rate) * periods_per_year / 365.0
    if stock_snapshot is None and on_hand is None:
        missing_inputs.append("stock_snapshot")
    return on_hand, on_order, rop, daily_demand


def build_sku_dossier(
    sku_token: str,
    *,
    as_of: str,
    known_at: str | None = None,
    entity_store: SqliteEntityStore | None = None,
    state_store: StateStore | None = None,
    location_nosilo_id: str | None = None,
    principal: Principal | None = None,
    capability: Capability | None = None,
    purpose: str = "sku_dossier",
    demand_history: Sequence[float] | None = None,
    period_labels: Sequence[str] | None = None,
    periods_per_year: float = 52.0,
    recommendation: _SkuRecommendationLike | None = None,
    classification: SkuClassification | None = None,
    stock_snapshot: Mapping[str, float | None] | None = None,
    order_dates: Sequence[str] | None = None,
    financial_inputs: Mapping[str, float] | None = None,
    signals: Mapping[str, MeasuredSignal] | None = None,
    supplier_id: str | None = None,
    window_days: int = 90,
) -> SkuDossier:
    """Assemble a governed, epistemically honest SKU dossier from existing Kern components."""
    effective_known = known_at if known_at is not None else as_of
    missing_inputs: list[str] = []

    ident = _load_identity_and_site(
        sku_token,
        entity_store=entity_store,
        location_nosilo_id=location_nosilo_id,
        principal=principal,
        capability=capability,
        purpose=purpose,
        as_of=as_of,
        known_at=effective_known,
        missing_inputs=missing_inputs,
    )
    nosilo_id = ident["nosilo_id"]
    sku_code = ident["sku_code"]
    master = ident["master"]
    withheld = ident["withheld"]

    resolved_signals, theft_allowed = _resolve_signals_and_missing(
        nosilo_id=nosilo_id,
        sku_code=sku_code,
        as_of=as_of,
        window_days=window_days,
        state_store=state_store,
        signals=signals,
        demand_history=demand_history,
        location_nosilo_id=location_nosilo_id,
        supplier_id=supplier_id,
        order_dates=order_dates,
        capability=capability,
        principal=principal,
        withheld=withheld,
        missing_inputs=missing_inputs,
    )

    cost_withheld = withheld.get("unit_cost") in (DROP, BUCKET)
    season_prof, demand_profile, fc_class, outlier_report = _build_demand_section(
        sku_code,
        demand_history,
        period_labels,
        classification,
        cost_withheld=cost_withheld,
        missing_inputs=missing_inputs,
    )
    replenishment = _build_replenishment_section(
        recommendation,
        resolved_signals,
        periods_per_year=periods_per_year,
        missing_inputs=missing_inputs,
    )
    financials = _build_financials_section(
        financial_inputs, cost_withheld=cost_withheld, missing_inputs=missing_inputs
    )
    on_hand, on_order, rop, daily_demand = _resolve_stock_inputs(
        stock_snapshot, recommendation, periods_per_year, missing_inputs
    )

    axes = (
        _axis_availability(sku_code, on_hand, on_order, rop, daily_demand),
        _axis_forecastability(fc_class, outlier_report, recommendation),
        _axis_excess_obsolescence(
            sku_code=sku_code,
            on_hand=on_hand,
            daily_demand=daily_demand,
            stock_snapshot=stock_snapshot,
            raw_unit_cost=master.get("unit_cost"),
            cost_withheld=cost_withheld,
        ),
        _axis_physical_integrity(resolved_signals, theft_allowed=theft_allowed),
        _axis_quality(resolved_signals),
    )

    provenance = {
        "field_sources": ident["field_sources"],
        "site_sources": ident["site_sources"],
        "signal_cycles": {
            k: sig.source_cycles for k, sig in resolved_signals.items() if sig.source_cycles
        },
        "governed": principal is not None,
    }

    return SkuDossier(
        nosilo_id=nosilo_id,
        sku_code=sku_code,
        as_of=as_of,
        known_at=effective_known,
        location_id=location_nosilo_id,
        master=master,
        site_context=ident["site_context"],
        withheld=withheld,
        xrefs=ident["xrefs"],
        historical_aliases=ident["historical_aliases"],
        open_conflicts=ident["open_conflicts"],
        seasonality=season_prof,
        demand_profile=demand_profile,
        replenishment=replenishment,
        financials=financials,
        signals=resolved_signals,
        health_axes=axes,
        provenance=provenance,
        missing_inputs=tuple(dict.fromkeys(missing_inputs)),
    )


def _axis_availability(
    sku_code: str,
    on_hand: float | None,
    on_order: float | None,
    rop: float | None,
    daily_demand: float | None,
) -> OrthogonalHealthAxis:
    if on_hand is None or rop is None or daily_demand is None:
        return OrthogonalHealthAxis(
            axis="availability",
            status="not_measured",
            summary="Sin posición de stock, punto de reorden o demanda diaria medidos.",
            evidence={},
        )
    evs = detect_events([{
        "product_id": sku_code,
        "on_hand": on_hand,
        "reorder_point": rop,
        "avg_daily_demand": daily_demand,
        "on_order": on_order,
    }])
    cover = (on_hand / daily_demand) if daily_demand > 0 else None
    ev_kind = evs[0].kind if evs else "within_buffer"
    if ev_kind == "stockout_risk":
        status = "critical"
    elif ev_kind in ("reorder_due", "dead_stock"):
        status = "watch"
    else:
        status = "ok"
    return OrthogonalHealthAxis(
        axis="availability",
        status=status,
        summary=evs[0].message if evs else "Posición sobre el punto de reorden y fuera de riesgo crítico.",
        evidence={
            "event": ev_kind,
            "on_hand": on_hand,
            "on_order": on_order,
            "reorder_point": rop,
            "days_of_cover": cover,
        },
    )


def _axis_forecastability(fc_class, outlier_report, recommendation) -> OrthogonalHealthAxis:
    if fc_class is None:
        return OrthogonalHealthAxis(
            axis="forecastability",
            status="not_measured",
            summary="Sin historial de demanda para diagnosticar pronosticabilidad.",
            evidence={},
        )
    rec_status = recommendation.status if recommendation is not None else None
    n_outliers = outlier_report.n_flagged if outlier_report is not None else 0
    if fc_class.quadrant == "lumpy" or rec_status == "high_bias":
        status = "critical"
    elif fc_class.quadrant in ("intermittent", "erratic") or n_outliers > 0 or rec_status == "review":
        status = "watch"
    else:
        status = "ok"
    return OrthogonalHealthAxis(
        axis="forecastability",
        status=status,
        summary=f"Cuadrante {fc_class.quadrant} (ADI={fc_class.adi:.2f}, CV²={fc_class.cv2:.2f}); {n_outliers} outlier(s).",
        evidence={
            "quadrant": fc_class.quadrant,
            "adi": _finite_or_none(fc_class.adi),
            "cv2": _finite_or_none(fc_class.cv2),
            "n_outliers": n_outliers,
            "recommendation_status": rec_status,
        },
    )


def _axis_excess_obsolescence(
    *,
    sku_code: str,
    on_hand: float | None,
    daily_demand: float | None,
    stock_snapshot: Mapping[str, float | None] | None,
    raw_unit_cost: object,
    cost_withheld: bool,
) -> OrthogonalHealthAxis:
    if on_hand is None or daily_demand is None:
        return OrthogonalHealthAxis(
            axis="excess_obsolescence",
            status="not_measured",
            summary="Sin stock en mano o demanda diaria para clasificar exceso/obsolescencia.",
            evidence={},
        )
    cost_val = 0.0 if (cost_withheld or raw_unit_cost is None) else float(raw_unit_cost)  # type: ignore[arg-type]
    idle = _pick_float(stock_snapshot, "days_since_last_sale")
    target_cover = _pick_float(stock_snapshot, "target_cover_days") or 90.0
    dead_days = _pick_float(stock_snapshot, "dead_threshold_days") or 180.0
    eo = classify_sku(
        SkuStock(
            product_id=sku_code,
            on_hand=on_hand,
            daily_demand=daily_demand,
            unit_cost=cost_val,
            days_since_last_sale=idle,
        ),
        target_cover_days=target_cover,
        dead_threshold_days=dead_days,
    )
    if eo.classification == DEAD:
        status = "critical"
    elif eo.classification == EXCESS:
        status = "watch"
    elif eo.classification == HEALTHY:
        status = "ok"
    else:
        status = "not_measured"

    evidence: dict[str, Any] = {
        "classification": eo.classification,
        "days_of_cover": _finite_or_none(eo.days_of_cover),
        "excess_units": _finite_or_none(eo.excess_units),
        "recommended_action": eo.recommended_action,
    }
    if not cost_withheld and raw_unit_cost is not None:
        evidence["on_hand_value"] = _finite_or_none(eo.on_hand_value)
        evidence["excess_value"] = _finite_or_none(eo.excess_value)

    return OrthogonalHealthAxis(
        axis="excess_obsolescence",
        status=status,
        summary=f"Clasificación E&O: {eo.classification} ({eo.recommended_action}).",
        evidence=evidence,
    )


def _axis_physical_integrity(
    signals: Mapping[str, MeasuredSignal], *, theft_allowed: bool
) -> OrthogonalHealthAxis:
    ira = signals.get("ira_rate")
    bias = signals.get("book_bias_pct")
    shrink = signals.get("unexplained_shrinkage_rate")
    theft = signals.get("confirmed_theft_rate") if theft_allowed else None

    measured = [
        s for s in (ira, bias, shrink, theft)
        if s is not None and s.epistemic_class != "not_measured" and s.value is not None
    ]
    if not measured:
        return OrthogonalHealthAxis(
            axis="physical_integrity",
            status="not_measured",
            summary="Sin conteos físicos ni incidentes medidos en la ventana.",
            evidence={},
        )

    ira_v = ira.value if ira and ira.epistemic_class != "not_measured" else None
    bias_v = bias.value if bias and bias.epistemic_class != "not_measured" else None
    shrink_v = shrink.value if shrink and shrink.epistemic_class != "not_measured" else None
    theft_v = theft.value if theft and theft.epistemic_class != "not_measured" else None

    if (
        (ira_v is not None and ira_v < 0.90)
        or (bias_v is not None and bias_v <= -0.10)
        or (shrink_v is not None and shrink_v >= 0.03)
        or (theft_v is not None and theft_v >= 0.02)
    ):
        status = "critical"
    elif (
        (ira_v is not None and ira_v < 0.97)
        or (bias_v is not None and bias_v <= -0.02)
        or (shrink_v is not None and shrink_v >= 0.01)
        or (theft_v is not None and theft_v > 0.0)
    ):
        status = "watch"
    else:
        status = "ok"

    evidence: dict[str, Any] = {
        "ira_rate": ira_v,
        "book_bias_pct": bias_v,
        "unexplained_shrinkage_rate": shrink_v,
    }
    if theft_allowed and theft is not None:
        evidence["confirmed_theft_rate"] = theft_v

    return OrthogonalHealthAxis(
        axis="physical_integrity",
        status=status,
        summary="Integridad física evaluada desde conteos e incidentes (sin mezclar merma inexplicada con hurto).",
        evidence=evidence,
    )


def _axis_quality(signals: Mapping[str, MeasuredSignal]) -> OrthogonalHealthAxis:
    defect = signals.get("observed_defect_rate")
    lot_rej = signals.get("lot_rejection_rate")
    if defect is None or defect.epistemic_class == "not_measured" or defect.value is None:
        return OrthogonalHealthAxis(
            axis="quality",
            status="not_measured",
            summary="Sin inspecciones de calidad registradas en la ventana.",
            evidence={},
        )
    d_val = defect.value
    l_val = lot_rej.value if lot_rej and lot_rej.epistemic_class != "not_measured" else None
    if d_val >= 0.05 or (l_val is not None and l_val >= 0.25):
        status = "critical"
    elif d_val > 0.01 or (l_val is not None and l_val > 0.05):
        status = "watch"
    else:
        status = "ok"
    return OrthogonalHealthAxis(
        axis="quality",
        status=status,
        summary=f"Tasa de defectos observada {d_val:.2%} (n={defect.sample_size} lotes).",
        evidence={
            "observed_defect_rate": d_val,
            "lot_rejection_rate": l_val,
            "sample_size": defect.sample_size,
        },
    )


def _to_jsonable(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, Decimal):
        return str(obj)
    if dataclasses.is_dataclass(obj):
        return {f.name: _to_jsonable(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, Mapping):
        return {str(k): _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (tuple, list)):
        return [_to_jsonable(v) for v in obj]
    return str(obj)


def dossier_to_dict(dossier: SkuDossier) -> dict[str, Any]:
    """Convert ``SkuDossier`` to a strict, NaN-free JSON-serializable dict."""
    return _to_jsonable(dossier)


def _md_identity_section(dossier: SkuDossier) -> list[str]:
    lines: list[str] = [
        f"# Ficha Técnica de SKU: `{dossier.sku_code}`",
        "",
        f"- **nosilo_id:** `{dossier.nosilo_id or 'no_registrado'}`",
        f"- **Corte:** `valid_at={dossier.as_of}` | `known_at={dossier.known_at}`",
        f"- **Ubicación:** `{dossier.location_id or 'global'}`",
    ]
    if dossier.historical_aliases:
        lines.append(
            f"- **Alias históricos:** {', '.join(f'`{a}`' for a in dossier.historical_aliases)}"
        )
    if dossier.xrefs:
        lines.append(f"- **Xrefs:** {', '.join(f'`{x}`' for x in dossier.xrefs)}")

    lines.extend(["", "## Identidad, Maestro y Gobernanza", ""])
    if dossier.master:
        lines.extend(f"- **{k}:** `{dossier.master[k]}`" for k in sorted(dossier.master))
    else:
        lines.append("- Sin maestro cargado en entidad canónica.")
    if dossier.withheld:
        visible_wh = [f"{k} ({v})" for k, v in sorted(dossier.withheld.items()) if v != DROP]
        n_dropped = sum(1 for v in dossier.withheld.values() if v == DROP)
        parts = list(visible_wh)
        if n_dropped:
            parts.append(f"{n_dropped} campo(s) restringido(s) omitido(s)")
        lines.append(f"- **Campos retenidos/enmascarados:** {', '.join(parts)}")

    if dossier.site_context:
        lines.extend(["", "## Rol Contextual por Sitio", ""])
        lines.extend(f"- **{k}:** `{dossier.site_context[k]}`" for k in sorted(dossier.site_context))
    return lines


def _md_seasonality_section(dossier: SkuDossier) -> list[str]:
    lines = ["", "## Estacionalidad y Perfil de Demanda", ""]
    if dossier.seasonality is None:
        lines.append("- Estacionalidad: `not_measured` (sin historial de demanda).")
    elif dossier.seasonality.has_seasonality:
        s = dossier.seasonality
        amp = f"{s.amplitude_ratio:.2f}x" if s.amplitude_ratio is not None else "n/a"
        lines.append(
            f"- Estacionalidad detectada: ciclo `m={s.season_length}`, ACF=`{s.strength_acf:.2f}`, "
            f"pico fase `{s.peak_label or s.peak_phase}` (`{s.peak_index:.2f}`), "
            f"valle fase `{s.trough_label or s.trough_phase}` (`{s.trough_index:.2f}`), amplitud `{amp}`."
        )
    else:
        lines.append(
            f"- Sin estacionalidad significativa (`m=1`, motivo: `{dossier.seasonality.reason}`)."
        )
    if dossier.demand_profile:
        dp = ", ".join(
            f"{k}={v}" for k, v in sorted(dossier.demand_profile.items()) if v is not None
        )
        lines.append(f"- Demanda / clasificación: {dp}")
    return lines


def _md_replenishment_and_health_section(dossier: SkuDossier) -> list[str]:
    lines = ["", "## Cadencia y Política de Reabastecimiento", ""]
    if dossier.replenishment:
        lines.extend(
            f"- **{k}:** `{dossier.replenishment[k]}`" for k in sorted(dossier.replenishment)
        )
    else:
        lines.append("- Sin política ni historial de órdenes.")

    lines.extend(["", "## Salud Ortogonal del SKU (5 Ejes)", ""])
    lines.append("| Eje | Estado | Diagnóstico |")
    lines.append("| :--- | :--- | :--- |")
    lines.extend(f"| `{ax.axis}` | `{ax.status}` | {ax.summary} |" for ax in dossier.health_axes)
    return lines


def _md_signals_and_missing_section(dossier: SkuDossier) -> list[str]:
    lines = ["", "## Señales Epistémicas y Conflictos", ""]
    if dossier.signals:
        for k in sorted(dossier.signals):
            sig = dossier.signals[k]
            val_txt = "not_measured" if sig.value is None else f"{sig.value:.4f}"
            lines.append(
                f"- **{k}:** `{val_txt}` (`{sig.epistemic_class}`, n={sig.sample_size}, ventana={sig.window_days}d)"
            )
    else:
        lines.append("- Sin señales operacionales registradas.")
    if dossier.open_conflicts:
        lines.append(f"- **Conflictos abiertos:** {len(dossier.open_conflicts)}")
        lines.extend(
            f"  - `{c.field}` ({c.reason}): mantuvo `{c.kept}` de `{c.kept_source}`, "
            f"rechazó `{c.rejected}` de `{c.rejected_source}`"
            for c in dossier.open_conflicts
        )

    lines.extend(["", "## Insumos No Medidos", ""])
    if dossier.missing_inputs:
        lines.extend(f"- `{m}`" for m in dossier.missing_inputs)
    else:
        lines.append("- Ninguno: todos los bloques contaron con insumos medidos.")
    return lines


def render_dossier_markdown(dossier: SkuDossier) -> str:
    """Render ``SkuDossier`` as an auditable Markdown technical sheet."""
    lines: list[str] = [
        *_md_identity_section(dossier),
        *_md_seasonality_section(dossier),
        *_md_replenishment_and_health_section(dossier),
        *_md_signals_and_missing_section(dossier),
    ]
    return "\n".join(lines) + "\n"
