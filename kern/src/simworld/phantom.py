"""Counterfactual phantom-inventory & quality-yield harness over ``simworld``.

Does NOT modify ``world.py``, ``runners.py``, or ``scorer.py``. Extends the
step transition with a dual-book state (``true_on_hand`` vs ``book_on_hand``)
and dock quality rejections, feeds the resulting append-only events through
``src.sku_signals`` + ``src.sku_projection``, and tests whether informed
replenishment runners beat the blind runner on physical ground-truth cost.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from nosilo_core.entities import SqliteEntityStore
from src.entities import SKU, SOURCE_ODOO, build_scm_registry, observe_attributes
from src.policies import periodic_review_rs
from src.simworld.scorer import score_run
from src.simworld.world import WeekOutcome, World, initial_state
from src.sku_projection import (
    SkuColumnarView,
    effective_demand_with_shrinkage,
    effective_on_hand_from_bias,
    gross_order_for_yield,
    project_sku_view,
)
from src.sku_signals import (
    MeasuredSignal,
    compute_ira_and_book_bias,
    compute_quality_signals,
    compute_unexplained_shrinkage,
)

WEEKS_PER_YEAR = 52.0
EPOCH = pd.Timestamp("2025-01-06", tz="UTC")


@dataclass(frozen=True)
class PhantomRegime:
    name: str
    weekly_shrinkage_rate: float
    defect_rate: float
    count_cadence_weeks: int = 8


DEFAULT_REGIMES: tuple[PhantomRegime, ...] = (
    PhantomRegime("clean", weekly_shrinkage_rate=0.0, defect_rate=0.0, count_cadence_weeks=8),
    PhantomRegime("shrinkage_only", weekly_shrinkage_rate=0.03, defect_rate=0.0, count_cadence_weeks=8),
    PhantomRegime("shrinkage_plus_quality", weekly_shrinkage_rate=0.03, defect_rate=0.10, count_cadence_weeks=8),
)


@dataclass(frozen=True)
class DualBookState:
    week: int
    true_on_hand: np.ndarray
    book_on_hand: np.ndarray
    in_transit: tuple[tuple[int, int, float], ...]
    weeks_since_count: int = 0


@dataclass(frozen=True)
class RunnerSummary:
    runner: str
    mean_total_cost: float
    mean_fill_rate: float
    mean_unfulfilled: float
    mean_on_hand: float
    win_rate_vs_blind: float
    cost_delta_pct_vs_blind: float


@dataclass(frozen=True)
class RegimeReport:
    regime: PhantomRegime
    n_seeds: int
    summaries: dict[str, RunnerSummary]
    falsification_passed: bool
    verdict_note: str


def initial_dual_state(world: World) -> DualBookState:
    base = initial_state(world)
    return DualBookState(
        week=0,
        true_on_hand=base.on_hand.copy(),
        book_on_hand=base.on_hand.copy(),
        in_transit=(),
        weeks_since_count=0,
    )


def _week_iso(week: int) -> str:
    return (EPOCH + pd.Timedelta(weeks=week)).isoformat()


def advance_phantom(
    world: World,
    state: DualBookState,
    orders: dict[str, float],
    *,
    weekly_shrinkage_rate: float,
    defect_rate: float,
    count_now: bool,
    nosilo_id_by_sku: dict[str, str] | None = None,
) -> tuple[DualBookState, WeekOutcome, list[dict], list[dict]]:
    """Advance one week with hidden shrinkage, dock rejects, and optional cycle count."""
    t = state.week
    if t >= world.weeks:
        raise IndexError(f"semana {t} fuera del horizonte de {world.weeks}")
    if not 0.0 <= weekly_shrinkage_rate < 1.0:
        raise ValueError(f"weekly_shrinkage_rate must be in [0, 1), got {weekly_shrinkage_rate}")
    if not 0.0 <= defect_rate < 1.0:
        raise ValueError(f"defect_rate must be in [0, 1), got {defect_rate}")

    index = {s.sku: i for i, s in enumerate(world.skus)}
    n = len(world.skus)

    ordered = np.zeros(n, dtype=float)
    for sku, qty in orders.items():
        if sku not in index:
            raise KeyError(f"SKU desconocida en las ordenes: {sku}")
        if not np.isfinite(qty) or qty < 0:
            raise ValueError(f"cantidad invalida para {sku}: {qty}")
        ordered[index[sku]] += float(qty)

    received = np.zeros(n, dtype=float)
    inspection_rows: list[dict] = []
    still_in_transit: list[tuple[int, int, float]] = []
    ts_str = _week_iso(t)

    for lot_seq, (sku_idx, arrival, qty) in enumerate(state.in_transit):
        if arrival <= t:
            q_gross = float(qty)
            q_rejected = round(q_gross * defect_rate, 6)
            q_usable = max(0.0, q_gross - q_rejected)
            received[sku_idx] += q_usable
            if q_gross > 0:
                sku_code = world.skus[sku_idx].sku
                sup_name = world.suppliers[world.skus[sku_idx].supplier_idx].name
                inspection_rows.append({
                    "product_id": sku_code,
                    "nosilo_id": nosilo_id_by_sku[sku_code] if nosilo_id_by_sku else sku_code,
                    "lot_id": f"W{t:03d}-S{sku_idx}-{lot_seq}",
                    "supplier_id": sup_name,
                    "inspected_qty": q_gross,
                    "rejected_qty": q_rejected,
                    "inspected_at": ts_str,
                })
        else:
            still_in_transit.append((sku_idx, arrival, qty))

    true_after_recv = state.true_on_hand + received
    book_after_recv = state.book_on_hand + received

    shrunk = true_after_recv * weekly_shrinkage_rate
    true_avail = np.maximum(0.0, true_after_recv - shrunk)
    book_avail = book_after_recv

    demand = world.demand[:, t].astype(float)
    sold = np.minimum(true_avail, demand)
    lost = demand - sold
    true_end = true_avail - sold
    book_end = np.maximum(0.0, book_avail - sold)

    count_rows: list[dict] = []
    if count_now:
        for i, sku in enumerate(world.skus):
            count_rows.append({
                "product_id": sku.sku,
                "nosilo_id": nosilo_id_by_sku[sku.sku] if nosilo_id_by_sku else sku.sku,
                "system_qty": float(book_end[i]),
                "physical_qty": float(true_end[i]),
                "unit_cost": float(sku.unit_cost),
                "counted_at": ts_str,
            })
        book_end = true_end.copy()
        next_since_count = 0
    else:
        next_since_count = state.weeks_since_count + 1

    for i in range(n):
        if ordered[i] > 0:
            arrival = t + int(world.real_lead_weeks[i, t])
            still_in_transit.append((i, arrival, float(ordered[i])))

    next_state = DualBookState(
        week=t + 1,
        true_on_hand=true_end.copy(),
        book_on_hand=book_end.copy(),
        in_transit=tuple(still_in_transit),
        weeks_since_count=next_since_count,
    )
    outcome = WeekOutcome(
        week=t,
        demand=demand,
        sold=sold,
        lost=lost,
        received=received,
        ordered=ordered,
        on_hand_end=true_end.copy(),
    )
    return next_state, outcome, count_rows, inspection_rows


def _build_world_entity_store(world: World) -> tuple[SqliteEntityStore, dict[str, str]]:
    store = SqliteEntityStore(build_scm_registry(), ":memory:")
    t0 = _week_iso(0)
    nid_by_sku: dict[str, str] = {}
    for idx, sku in enumerate(world.skus):
        res = observe_attributes(
            store,
            SKU.name,
            system=SOURCE_ODOO,
            source_entity="product.product",
            source_id=str(idx + 1),
            attributes={"sku_code": sku.sku, "unit_cost": sku.unit_cost, "list_price": sku.price},
            valid_from=t0,
            recorded_at=t0,
        )
        nid_by_sku[sku.sku] = res.nosilo_id
    return store, nid_by_sku


def _compute_rs_targets(
    world: World,
    mean_demand: np.ndarray,
    std_demand: np.ndarray,
    *,
    holding_rate: float = 0.25,
    order_cost: float = 75.0,
    service_level: float = 0.95,
) -> tuple[np.ndarray, np.ndarray]:
    n = len(world.skus)
    rop = np.zeros(n, dtype=np.float64)
    target = np.zeros(n, dtype=np.float64)
    for i, sku in enumerate(world.skus):
        mu = float(mean_demand[i])
        if mu <= 0:
            continue
        sigma = float(std_demand[i])
        lead = float(world.suppliers[sku.supplier_idx].promised_lead_weeks)
        h = max(1e-6, sku.unit_cost * holding_rate)
        pol = periodic_review_rs(
            annual_demand=mu * WEEKS_PER_YEAR,
            mean_demand_per_period=mu,
            demand_std_per_period=sigma,
            holding_cost_per_unit=h,
            fixed_order_cost=order_cost,
            lead_time_periods=lead,
            review_period=1.0,
            cycle_service_level=service_level,
        )
        target[i] = float(pol.order_up_to_level or 0.0)
        rop[i] = target[i]
    return rop, target


def _view_perm(view: SkuColumnarView, nids: list[str]) -> np.ndarray:
    """Align ``SkuColumnarView`` arrays (ordered by ``nosilo_id``) to ``world.skus`` order."""
    return np.array([view.index.id_to_idx[nid] for nid in nids], dtype=np.int32)


def _replan_phantom_runner(
    world: World,
    store: SqliteEntityStore,
    nid_by_sku: dict[str, str],
    nids: list[str],
    outcomes: list[WeekOutcome],
    count_log: list[dict],
    insp_log: list[dict],
    runner_name: str,
    ts_now: str,
    min_samples: int,
) -> tuple[SkuColumnarView, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    n = len(world.skus)
    sales_mat = np.stack([o.sold for o in outcomes], axis=1)
    mean_d = sales_mat.mean(axis=1)
    std_d = sales_mat.std(axis=1, ddof=1) if sales_mat.shape[1] > 1 else np.zeros(n)

    if runner_name == "blind":
        view = project_sku_view(store, as_of=ts_now)
        perm = _view_perm(view, nids)
        rop, target = _compute_rs_targets(world, mean_d, std_d)
        return view, perm, mean_d, rop, target

    cc_df = pd.DataFrame(count_log) if count_log else None
    qi_df = pd.DataFrame(insp_log) if insp_log else None
    throughput = {nid_by_sku[s.sku]: float(sales_mat[i].sum()) for i, s in enumerate(world.skus)}
    ira_bias = compute_ira_and_book_bias(
        cc_df, nids, as_of=ts_now, window_days=3650, key_col="nosilo_id"
    )
    shrink = compute_unexplained_shrinkage(
        cc_df, None, throughput, nids, as_of=ts_now, window_days=3650, key_col="nosilo_id"
    )
    qual = compute_quality_signals(
        qi_df, nids, as_of=ts_now, window_days=3650, key_col="nosilo_id"
    )
    signals_by_id: dict[str, dict[str, MeasuredSignal]] = {}
    for nid in nids:
        ira_s, bias_s = ira_bias[nid]
        def_s, lot_s = qual[nid]
        signals_by_id[nid] = {
            "ira_rate": ira_s,
            "book_bias_pct": bias_s,
            "unexplained_shrinkage_rate": shrink[nid],
            "observed_defect_rate": def_s,
            "lot_rejection_rate": lot_s,
        }
    view = project_sku_view(store, as_of=ts_now, signals_by_id=signals_by_id)
    perm = _view_perm(view, nids)
    eff_mean = mean_d
    if runner_name in ("effective_demand", "combined"):
        eff_mean = effective_demand_with_shrinkage(
            mean_d,
            view.unexplained_shrinkage_rate[perm],
            view.has_shrinkage[perm],
            view.signal_sample_size["unexplained_shrinkage_rate"][perm],
            min_samples=min_samples,
        )
    rop, target = _compute_rs_targets(world, eff_mean, std_d)
    return view, perm, mean_d, rop, target


def _estimate_effective_on_hand(
    book: np.ndarray,
    cached_view: SkuColumnarView,
    perm: np.ndarray,
    cached_mean_d: np.ndarray,
    state: DualBookState,
    regime: PhantomRegime,
    runner_name: str,
    min_samples: int,
) -> np.ndarray:
    if runner_name == "book_bias_rop":
        return effective_on_hand_from_bias(
            book,
            cached_view.book_bias_pct[perm],
            cached_view.has_book_bias[perm],
            cached_view.signal_sample_size["book_bias_pct"][perm],
            min_samples=min_samples,
        )
    if runner_name == "effective_demand":
        shrink_rate = cached_view.unexplained_shrinkage_rate[perm]
        shrink_samples = cached_view.signal_sample_size["unexplained_shrinkage_rate"][perm]
        shrink_active = (
            cached_view.has_shrinkage[perm]
            & (shrink_samples >= min_samples)
            & np.isfinite(shrink_rate)
            & (shrink_rate > 0.0)
        )
        drift = np.where(
            shrink_active,
            state.weeks_since_count * cached_mean_d * shrink_rate,
            0.0,
        )
        return np.maximum(0.0, book - drift)
    if runner_name == "combined":
        phase = min(
            1.0, float(state.weeks_since_count) / max(1.0, float(regime.count_cadence_weeks))
        )
        has_bias = cached_view.has_book_bias[perm]
        phased_bias = np.where(
            has_bias,
            cached_view.book_bias_pct[perm] * phase,
            np.nan,
        )
        return effective_on_hand_from_bias(
            book,
            phased_bias,
            has_bias,
            cached_view.signal_sample_size["book_bias_pct"][perm],
            min_samples=min_samples,
        )
    return book


def _build_week_orders(
    world: World,
    state: DualBookState,
    cached_view: SkuColumnarView,
    perm: np.ndarray,
    cached_rop: np.ndarray,
    cached_target: np.ndarray,
    cached_mean_d: np.ndarray,
    regime: PhantomRegime,
    runner_name: str,
    min_samples: int,
) -> dict[str, float]:
    n = len(world.skus)
    pipeline = np.zeros(n, dtype=np.float64)
    for sku_idx, _arrival, qty in state.in_transit:
        pipeline[sku_idx] += qty

    est_on_hand = _estimate_effective_on_hand(
        state.book_on_hand.astype(np.float64),
        cached_view,
        perm,
        cached_mean_d,
        state,
        regime,
        runner_name,
        min_samples,
    )
    est_pipeline = pipeline
    defect_rate = cached_view.observed_defect_rate[perm]
    has_defect = cached_view.has_defect_rate[perm]
    defect_samples = cached_view.signal_sample_size["observed_defect_rate"][perm]
    if runner_name != "blind":
        def_active = (
            has_defect
            & (defect_samples >= min_samples)
            & np.isfinite(defect_rate)
            & (defect_rate > 0.0)
            & (defect_rate <= 0.50)
        )
        est_pipeline = np.where(def_active, pipeline * (1.0 - defect_rate), pipeline)

    position = est_on_hand + est_pipeline
    raw_need = np.where(position <= cached_rop, np.maximum(0.0, cached_target - position), 0.0)
    if runner_name != "blind":
        gross_need, _escalated = gross_order_for_yield(
            raw_need,
            defect_rate,
            has_defect,
            defect_samples,
            min_samples=min_samples,
        )
    else:
        gross_need = raw_need

    orders: dict[str, float] = {}
    for i, sku in enumerate(world.skus):
        qty = float(gross_need[i])
        if qty > 0:
            orders[sku.sku] = qty
    return orders


def _simulate_runner(
    world: World,
    store: SqliteEntityStore,
    nid_by_sku: dict[str, str],
    regime: PhantomRegime,
    runner_name: str,
    *,
    warmup_weeks: int = 4,
    replan_every: int = 4,
    min_samples: int = 2,
) -> list[WeekOutcome]:
    n = len(world.skus)
    state = initial_dual_state(world)
    outcomes: list[WeekOutcome] = []
    count_log: list[dict] = []
    insp_log: list[dict] = []
    nids = [nid_by_sku[s.sku] for s in world.skus]

    cached_rop = np.zeros(n, dtype=np.float64)
    cached_target = np.zeros(n, dtype=np.float64)
    cached_mean_d = np.zeros(n, dtype=np.float64)
    cached_view: SkuColumnarView | None = None
    cached_perm: np.ndarray | None = None

    for t in range(world.weeks):
        orders: dict[str, float] = {}
        if t >= warmup_weeks:
            replan_due = (t - warmup_weeks) % replan_every == 0 or cached_view is None
            if replan_due:
                cached_view, cached_perm, cached_mean_d, cached_rop, cached_target = (
                    _replan_phantom_runner(
                        world,
                        store,
                        nid_by_sku,
                        nids,
                        outcomes,
                        count_log,
                        insp_log,
                        runner_name,
                        _week_iso(t),
                        min_samples,
                    )
                )
            assert cached_view is not None and cached_perm is not None
            orders = _build_week_orders(
                world,
                state,
                cached_view,
                cached_perm,
                cached_rop,
                cached_target,
                cached_mean_d,
                regime,
                runner_name,
                min_samples,
            )

        count_now = ((t + 1) % regime.count_cadence_weeks == 0) and (t < world.weeks - 1)
        state, out, new_counts, new_insp = advance_phantom(
            world,
            state,
            orders,
            weekly_shrinkage_rate=regime.weekly_shrinkage_rate,
            defect_rate=regime.defect_rate,
            count_now=count_now,
            nosilo_id_by_sku=nid_by_sku,
        )
        outcomes.append(out)
        if new_counts:
            count_log.extend(new_counts)
        if new_insp:
            insp_log.extend(new_insp)

    return outcomes


def run_phantom_benchmark(
    *,
    seeds: tuple[int, ...] | range = range(30),
    weeks: int = 52,
    n_skus: int = 12,
    n_suppliers: int = 2,
    regimes: tuple[PhantomRegime, ...] = DEFAULT_REGIMES,
    min_samples: int = 2,
) -> tuple[RegimeReport, ...]:
    """Run paired multi-seed counterfactual experiments across clean and dirty regimes."""
    from src.simworld.world import generate_world

    runner_names = ("blind", "book_bias_rop", "effective_demand", "combined")
    seed_list = tuple(seeds)
    if not seed_list:
        raise ValueError("seeds must not be empty")

    worlds = []
    for seed in seed_list:
        w = generate_world(seed=seed, n_skus=n_skus, n_suppliers=n_suppliers, weeks=weeks)
        store, nid_by_sku = _build_world_entity_store(w)
        worlds.append((w, store, nid_by_sku))

    reports: list[RegimeReport] = []
    try:
        for regime in regimes:
            kpis_by_runner: dict[str, list] = {name: [] for name in runner_names}
            for w, store, nid_by_sku in worlds:
                for name in runner_names:
                    outs = _simulate_runner(
                        w,
                        store,
                        nid_by_sku,
                        regime,
                        name,
                        min_samples=min_samples,
                    )
                    kpis_by_runner[name].append(score_run(w, outs))

            blind_costs = np.array([k.total_cost for k in kpis_by_runner["blind"]], dtype=float)
            blind_mean_cost = float(blind_costs.mean())

            summaries: dict[str, RunnerSummary] = {}
            for name in runner_names:
                ks = kpis_by_runner[name]
                costs = np.array([k.total_cost for k in ks], dtype=float)
                mean_cost = float(costs.mean())
                win_rate = (
                    float((costs < blind_costs).mean()) if name != "blind" else 0.0
                )
                delta_pct = (
                    (mean_cost - blind_mean_cost) / blind_mean_cost
                    if blind_mean_cost > 0
                    else 0.0
                )
                summaries[name] = RunnerSummary(
                    runner=name,
                    mean_total_cost=mean_cost,
                    mean_fill_rate=float(np.mean([k.fill_rate for k in ks])),
                    mean_unfulfilled=float(np.mean([k.unfulfilled_units for k in ks])),
                    mean_on_hand=float(np.mean([k.mean_on_hand for k in ks])),
                    win_rate_vs_blind=win_rate,
                    cost_delta_pct_vs_blind=delta_pct,
                )

            blind_sum = summaries["blind"]
            informed = [summaries[r] for r in runner_names if r != "blind"]
            if regime.weekly_shrinkage_rate == 0.0 and regime.defect_rate == 0.0:
                worst_delta = max(s.cost_delta_pct_vs_blind for s in informed)
                passed = worst_delta <= 0.01
                note = f"clean regime max cost delta vs blind = {worst_delta:+.4%}"
            else:
                winners = [
                    s
                    for s in informed
                    if s.cost_delta_pct_vs_blind < 0.0
                    and s.mean_unfulfilled < blind_sum.mean_unfulfilled
                    and s.win_rate_vs_blind >= 0.70
                ]
                passed = bool(winners)
                best = min(informed, key=lambda s: s.mean_total_cost)
                note = (
                    f"best={best.runner} cost_delta={best.cost_delta_pct_vs_blind:+.2%}, "
                    f"win_rate={best.win_rate_vs_blind:.0%}, "
                    f"unfulfilled {best.mean_unfulfilled:.1f} vs {blind_sum.mean_unfulfilled:.1f}"
                )

            reports.append(
                RegimeReport(
                    regime=regime,
                    n_seeds=len(seed_list),
                    summaries=summaries,
                    falsification_passed=passed,
                    verdict_note=note,
                )
            )
    finally:
        for _, store, _ in worlds:
            store.close()

    return tuple(reports)
