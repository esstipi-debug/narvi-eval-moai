"""Stateful fuzzing of the whole seam (see `fuzz_model.SeamWorld` for the actions and the invariants).

Two drivers over the same model:
  - a seeded random walk that keeps opening fresh worlds until at least 10,000 EFFECTIVE
    transitions have run (actions whose precondition was not met are not counted), and prints
    what it exercised;
  - a Hypothesis state machine, which explores fewer steps but shrinks a failure to a short
    sequence of actions.
"""

from __future__ import annotations

import random
from collections import Counter

from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, rule

from fuzz_model import ACTION_WEIGHTS, SeamWorld

MIN_EFFECTIVE_TRANSITIONS = 10_000
STEPS_PER_EPISODE = 300
MAX_EPISODES = 200
ACTIONS = sorted(ACTION_WEIGHTS)
WEIGHTS = [ACTION_WEIGHTS[name] for name in ACTIONS]
REPORTED = (
    "effective_transitions",
    "no_ops",
    "invariant_checks",
    "bills_posted",
    "multi_line_bills",
    "blind_counts",
    "multi_pallet_counts",
    "counts_held",
    "deliveries_released",
    "redeliveries",
    "break_glass_used",
    "signed_rejects",
    "crashes_injected",
    "crashes_recovered",
    "stale_writes_fenced",
    "ledger_faults_injected",
    "reconciliations_tripped",
    "signed_unlocks",
    "signed_rearms",
    "rearms_refused_while_frozen",
    "attacks_blocked",
)


def run_episode(seed: int, metrics: Counter) -> None:
    """One fresh world driven for `STEPS_PER_EPISODE` actions; a failure names the seed and the last actions."""
    rng = random.Random(seed)
    world = SeamWorld(metrics)
    trail: list[str] = []
    try:
        for index in range(STEPS_PER_EPISODE):
            name = rng.choices(ACTIONS, WEIGHTS)[0]
            trail.append(name)
            try:
                world.step(name, rng)
            except Exception as failure:
                raise AssertionError(
                    f"seed={seed} step={index} action={name}: {failure!r}; last actions: {trail[-12:]}"
                ) from failure
    finally:
        world.close()


def test_seam_holds_its_invariants_over_ten_thousand_effective_transitions(capsys) -> None:
    metrics: Counter = Counter()
    episodes = 0
    while metrics["effective_transitions"] < MIN_EFFECTIVE_TRANSITIONS:
        assert episodes < MAX_EPISODES, f"too few effective transitions per episode: {dict(metrics)}"
        run_episode(episodes, metrics)
        episodes += 1

    report = ", ".join(f"{name}={metrics[name]}" for name in REPORTED)
    # Reaching this line means no action broke an invariant: a violation raises inside run_episode.
    with capsys.disabled():
        print()  # noqa: T201
        print(f"[fuzzer] episodes={episodes}, {report}, violations=0")  # noqa: T201

    assert metrics["effective_transitions"] >= MIN_EFFECTIVE_TRANSITIONS
    exercised = (
        "multi_line_bills",
        "multi_pallet_counts",
        "counts_held",
        "deliveries_released",
        "redeliveries",
        "break_glass_used",
        "signed_rejects",
        "crashes_recovered",
        "stale_writes_fenced",
        "reconciliations_tripped",
        "signed_unlocks",
        "signed_rearms",
        "rearms_refused_while_frozen",
        "attacks_blocked",
    )
    never_reached = [name for name in exercised if metrics[name] == 0]
    assert not never_reached, f"the walk never exercised: {never_reached}"


class SeamMachine(RuleBasedStateMachine):
    """The same model under Hypothesis: any failing sequence is shrunk before it is reported."""

    def __init__(self) -> None:
        super().__init__()
        self.world = SeamWorld(Counter())

    @rule(name=st.sampled_from(ACTIONS), rng=st.randoms(use_true_random=False))
    def act(self, name: str, rng: random.Random) -> None:
        self.world.step(name, rng)

    def teardown(self) -> None:
        self.world.close()


TestSeamMachine = SeamMachine.TestCase
TestSeamMachine.settings = settings(
    max_examples=60,
    stateful_step_count=50,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=list(HealthCheck),
)
