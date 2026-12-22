"""Counterfactual falsification tests for phantom inventory and dock quality yield."""

from __future__ import annotations

import numpy as np
import pytest

from src.simworld.phantom import (
    PhantomRegime,
    advance_phantom,
    initial_dual_state,
    run_phantom_benchmark,
)
from src.simworld.world import generate_world


def test_advance_phantom_diverges_book_and_reconciles_on_cycle_count() -> None:
    world = generate_world(seed=7, n_skus=4, n_suppliers=2, weeks=12)
    state0 = initial_dual_state(world)
    state1, out1, counts1, _ = advance_phantom(
        world,
        state0,
        {s.sku: 20.0 for s in world.skus},
        weekly_shrinkage_rate=0.10,
        defect_rate=0.0,
        count_now=False,
    )
    assert counts1 == []
    assert state1.weeks_since_count == 1
    # True stock shrunk by 10% before demand while book stock did not.
    assert np.all(state1.true_on_hand <= state1.book_on_hand)
    assert np.any(state1.true_on_hand < state1.book_on_hand)
    assert np.allclose(out1.on_hand_end, state1.true_on_hand)

    state2, _out2, counts2, _ = advance_phantom(
        world,
        state1,
        {},
        weekly_shrinkage_rate=0.10,
        defect_rate=0.0,
        count_now=True,
    )
    assert len(counts2) == len(world.skus)
    assert state2.weeks_since_count == 0
    assert np.allclose(state2.book_on_hand, state2.true_on_hand)


def test_advance_phantom_records_dock_rejections_from_defect_rate() -> None:
    world = generate_world(seed=3, n_skus=2, n_suppliers=1, weeks=12)
    state = initial_dual_state(world)
    sku0 = world.skus[0].sku
    lead = int(world.real_lead_weeks[0, 0])

    state, _, _, _ = advance_phantom(
        world, state, {sku0: 100.0}, weekly_shrinkage_rate=0.0, defect_rate=0.20, count_now=False
    )
    inspections = []
    for _ in range(lead):
        state, out, _, new_insp = advance_phantom(
            world, state, {}, weekly_shrinkage_rate=0.0, defect_rate=0.20, count_now=False
        )
        inspections.extend(new_insp)
        if new_insp:
            assert out.received[0] == pytest.approx(80.0)
    assert len(inspections) == 1
    assert inspections[0]["inspected_qty"] == pytest.approx(100.0)
    assert inspections[0]["rejected_qty"] == pytest.approx(20.0)


def test_counterfactual_phantom_benchmark_passes_all_falsification_gates() -> None:
    regimes = (
        PhantomRegime("clean", weekly_shrinkage_rate=0.0, defect_rate=0.0, count_cadence_weeks=8),
        PhantomRegime("shrinkage_only", weekly_shrinkage_rate=0.03, defect_rate=0.0, count_cadence_weeks=8),
        PhantomRegime("shrinkage_plus_quality", weekly_shrinkage_rate=0.03, defect_rate=0.10, count_cadence_weeks=8),
    )
    reports = run_phantom_benchmark(seeds=range(15), weeks=52, n_skus=12, n_suppliers=2, regimes=regimes)
    for rep in reports:
        assert rep.falsification_passed, f"{rep.regime.name} failed: {rep.verdict_note}"
        if rep.regime.weekly_shrinkage_rate == 0.0 and rep.regime.defect_rate == 0.0:
            for name, summary in rep.summaries.items():
                if name != "blind":
                    assert summary.cost_delta_pct_vs_blind == pytest.approx(0.0, abs=1e-9)


def test_phantom_benchmark_is_deterministic_independent_of_uuid_order() -> None:
    regimes = (PhantomRegime("shrinkage_plus_quality", 0.03, 0.10, 8),)
    rep1 = run_phantom_benchmark(seeds=(0, 1), weeks=24, n_skus=6, n_suppliers=2, regimes=regimes)[0]
    rep2 = run_phantom_benchmark(seeds=(0, 1), weeks=24, n_skus=6, n_suppliers=2, regimes=regimes)[0]
    for name in ("blind", "book_bias_rop", "effective_demand", "combined"):
        s1 = rep1.summaries[name]
        s2 = rep2.summaries[name]
        assert s1.mean_total_cost == pytest.approx(s2.mean_total_cost, abs=1e-9)
        assert s1.mean_unfulfilled == pytest.approx(s2.mean_unfulfilled, abs=1e-9)
