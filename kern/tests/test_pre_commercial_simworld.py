"""Tests for src/simworld/commercial_world.py & commercial_scorer.py (25-world benchmark)."""

from __future__ import annotations

import numpy as np

from src.simworld.commercial_scorer import pre_commercial_playbook_policy, run_commercial_benchmark
from src.simworld.commercial_world import generate_commercial_world, simulate_commercial_policy


def test_25_world_commercial_benchmark():
    summary = run_commercial_benchmark(seeds=tuple(range(1000, 1025)), weeks=26)
    assert summary.delta_vs_reactive > 0.0
    assert summary.p_vs_reactive < 0.05
    assert summary.delta_vs_naive_promo > 0.0
    assert summary.p_vs_naive_promo < 0.05
    assert 0.0 < summary.mean_capture <= 1.0
    assert summary.ending_unsold_and_spoiled_candidate < summary.ending_unsold_and_spoiled_reactive
    assert summary.total_omnibus_violations_candidate == 0
    assert summary.total_omnibus_violations_naive > 0
    assert summary.total_margin_conservation_errors == 0


def test_anti_leakage_mutation_invariance():
    world = generate_commercial_world(seed=1007, weeks=26)
    clean = simulate_commercial_policy(world, pre_commercial_playbook_policy, policy_name="clean")
    mutated = simulate_commercial_policy(
        world,
        pre_commercial_playbook_policy,
        policy_name="mutated",
        mutate_hidden_lost=True,
    )
    assert clean.total_profit == mutated.total_profit
    for c_out, m_out in zip(clean.outcomes, mutated.outcomes):
        assert np.array_equal(c_out.prices, m_out.prices)
        assert np.array_equal(c_out.ordered, m_out.ordered)
