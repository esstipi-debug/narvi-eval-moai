"""Declarative finite state machine kernel for the domain-agnostic control plane.

Provides a zero-dependency, immutable state-machine specification and snapshot
envelope shared across control-plane lifecycles and domain packs:

- **DX (Developer Experience):** Explicit state sets, transition tables, action
  mappings, terminal-state invariants validated eagerly at construction time,
  and deterministic Mermaid ``stateDiagram-v2`` generation directly from live
  specifications so documentation can never drift from code.
- **UX (User Experience):** Human-readable ``blocking_reasons`` and explicit
  ``allowed_actions`` prevent impossible UI states, hidden recovery buttons,
  and ambiguous disabled controls.
- **AX (Agent Experience):** Canonical JSON-safe :class:`StateSnapshot` payloads
  expose ``state``, ``is_terminal``, ``allowed_transitions``, ``allowed_actions``,
  ``reason_code``, and ``recovery_action`` so autonomous callers never guess
  preconditions or retry terminal states blindly.

Pure Python stdlib only.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Hashable, Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TypeVar

S = TypeVar("S", bound=Hashable)


class InvalidStateTransitionError(ValueError):
    """Raised when a state or lifecycle transition violates its machine contract.

    Subclasses :class:`ValueError` so existing callers and HTTP boundaries that
    translate domain ``ValueError`` exceptions into structured 409/422 responses
    continue working without breaking changes.
    """

    def __init__(
        self,
        message: str,
        *,
        machine: str,
        from_state: str,
        to_state: str | None = None,
        action: str | None = None,
        allowed_targets: tuple[str, ...] = (),
        allowed_actions: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.machine = machine
        self.from_state = from_state
        self.to_state = to_state
        self.action = action
        self.allowed_targets = allowed_targets
        self.allowed_actions = allowed_actions


@dataclass(frozen=True)
class StateSnapshot:
    """Machine-readable lifecycle state envelope for UI, logs, and AI agents."""

    machine: str
    state: str
    is_terminal: bool
    allowed_transitions: tuple[str, ...] = ()
    allowed_actions: tuple[str, ...] = ()
    blocking_reasons: tuple[str, ...] = ()
    reason_code: str | None = None
    recovery_action: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Serialize into a deterministic, JSON-safe dictionary."""
        return {
            "machine": self.machine,
            "state": self.state,
            "is_terminal": self.is_terminal,
            "allowed_transitions": list(self.allowed_transitions),
            "allowed_actions": list(self.allowed_actions),
            "blocking_reasons": list(self.blocking_reasons),
            "reason_code": self.reason_code,
            "recovery_action": self.recovery_action,
        }


def _freeze_transitions(
    states_set: frozenset[str],
    raw: Mapping[str, Iterable[str]],
    machine_name: str,
) -> Mapping[str, frozenset[str]]:
    frozen: dict[str, frozenset[str]] = {s: frozenset() for s in states_set}
    for src_state, targets in raw.items():
        if src_state not in states_set:
            raise ValueError(f"{machine_name}: transition source {src_state!r} not in states")
        target_set = frozenset(targets)
        unknown = sorted(target_set - states_set)
        if unknown:
            raise ValueError(
                f"{machine_name}: transition from {src_state!r} references unknown state(s) {unknown}"
            )
        frozen[src_state] = target_set
    return MappingProxyType(frozen)


def _freeze_actions(
    states_set: frozenset[str],
    transitions: Mapping[str, frozenset[str]],
    raw: Mapping[str, tuple[Iterable[str], str | None]] | None,
    machine_name: str,
) -> Mapping[str, tuple[frozenset[str], str | None]]:
    if not raw:
        return MappingProxyType({})
    frozen: dict[str, tuple[frozenset[str], str | None]] = {}
    for action_name, (sources, target) in raw.items():
        if not action_name or not action_name.strip():
            raise ValueError(f"{machine_name}: action name must be non-empty")
        src_set = frozenset(sources)
        if not src_set or not (src_set <= states_set):
            raise ValueError(
                f"{machine_name}: action {action_name!r} has invalid source states {sorted(src_set)}"
            )
        if target is not None and target not in states_set:
            raise ValueError(
                f"{machine_name}: action {action_name!r} targets unknown state {target!r}"
            )
        for s in src_set:
            dst = s if target is None else target
            if dst not in transitions[s]:
                raise ValueError(
                    f"{machine_name}: action {action_name!r} ({s!r} -> {dst!r}) "
                    "is missing from transitions table"
                )
        frozen[action_name] = (src_set, target)
    return MappingProxyType(frozen)


def _validate_terminals(
    states_set: frozenset[str],
    terminal: frozenset[str],
    transitions: Mapping[str, frozenset[str]],
    machine_name: str,
) -> None:
    unknown = sorted(terminal - states_set)
    if unknown:
        raise ValueError(f"{machine_name}: terminal state(s) {unknown} not in states")
    non_empty = sorted(s for s in terminal if transitions[s])
    if non_empty:
        raise ValueError(
            f"{machine_name}: terminal state(s) {non_empty} cannot declare outgoing transitions"
        )


@dataclass(frozen=True)
class StateMachineSpec:
    """Immutable finite state machine contract with eager graph validation."""

    name: str
    states: tuple[str, ...]
    initial: str
    transitions: Mapping[str, Iterable[str]]
    terminal: frozenset[str] = frozenset()
    actions: Mapping[str, tuple[Iterable[str], str | None]] | None = None

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("StateMachineSpec.name must be non-empty")
        if not self.states or len(set(self.states)) != len(self.states):
            raise ValueError(f"{self.name}: states must be non-empty and unique")
        states_set = frozenset(self.states)
        if self.initial not in states_set:
            raise ValueError(f"{self.name}: initial state {self.initial!r} not in states")
        frozen_tx = _freeze_transitions(states_set, self.transitions, self.name)
        frozen_act = _freeze_actions(states_set, frozen_tx, self.actions, self.name)
        term_set = frozenset(self.terminal)
        _validate_terminals(states_set, term_set, frozen_tx, self.name)
        object.__setattr__(self, "transitions", frozen_tx)
        object.__setattr__(self, "actions", frozen_act)
        object.__setattr__(self, "terminal", term_set)

    def validate_state(self, state: str) -> str:
        """Verify ``state`` belongs to this machine; raise if unknown."""
        if state not in self.transitions:
            raise InvalidStateTransitionError(
                f"{self.name}: unknown state {state!r} (expected one of {list(self.states)})",
                machine=self.name,
                from_state=str(state),
            )
        return state

    def is_terminal(self, state: str) -> bool:
        """True if ``state`` is declared terminal or has no outgoing edges."""
        self.validate_state(state)
        return state in self.terminal or not self.transitions[state]

    def allowed_targets(self, state: str) -> tuple[str, ...]:
        """Deterministic tuple of valid next states from ``state`` in declaration order."""
        self.validate_state(state)
        reachable = self.transitions[state]
        return tuple(s for s in self.states if s in reachable)

    def allowed_actions(self, state: str) -> tuple[str, ...]:
        """Deterministic tuple of valid named actions from ``state``."""
        self.validate_state(state)
        assert self.actions is not None
        return tuple(act for act, (srcs, _) in self.actions.items() if state in srcs)

    def can_transition(self, current: str, target: str) -> bool:
        """True if ``current -> target`` is a valid transition."""
        if current not in self.transitions or target not in self.transitions:
            return False
        return target in self.transitions[current]

    def require_transition(self, current: str, target: str, *, entity_id: str = "") -> str:
        """Validate ``current -> target`` and return ``target``, or raise."""
        self.validate_state(current)
        self.validate_state(target)
        if target not in self.transitions[current]:
            prefix = f"{self.name}[{entity_id}]" if entity_id else self.name
            allowed = self.allowed_targets(current)
            raise InvalidStateTransitionError(
                f"{prefix}: illegal transition {current!r} -> {target!r} "
                f"(allowed from {current!r}: {list(allowed)})",
                machine=self.name,
                from_state=current,
                to_state=target,
                allowed_targets=allowed,
                allowed_actions=self.allowed_actions(current),
            )
        return target

    def apply_action(self, current: str, action: str, *, entity_id: str = "") -> str:
        """Apply a named lifecycle action from ``current`` and return the target state."""
        self.validate_state(current)
        assert self.actions is not None
        if action not in self.actions:
            raise InvalidStateTransitionError(
                f"{self.name}: unknown action {action!r} (known: {sorted(self.actions)})",
                machine=self.name,
                from_state=current,
                action=action,
                allowed_targets=self.allowed_targets(current),
                allowed_actions=self.allowed_actions(current),
            )
        sources, target = self.actions[action]
        resolved_target = current if target is None else target
        if current not in sources:
            prefix = f"{self.name}[{entity_id}]" if entity_id else self.name
            raise InvalidStateTransitionError(
                f"{prefix}: cannot perform action {action!r} in state {current!r} "
                f"(allowed actions: {list(self.allowed_actions(current))})",
                machine=self.name,
                from_state=current,
                to_state=resolved_target,
                action=action,
                allowed_targets=self.allowed_targets(current),
                allowed_actions=self.allowed_actions(current),
            )
        return resolved_target

    def snapshot(
        self,
        current: str,
        *,
        enabled_actions: Iterable[str] | None = None,
        blocking_reasons: Iterable[str] = (),
        reason_code: str | None = None,
        recovery_action: str | None = None,
    ) -> StateSnapshot:
        """Build a canonical :class:`StateSnapshot` for ``current``.

        When ``enabled_actions`` is supplied, validates that every enabled action
        is structurally legal from ``current`` and projects only the guard-satisfied
        subset in declaration order (preserving biconditional affordance soundness).
        """
        self.validate_state(current)
        structural = self.allowed_actions(current)
        if enabled_actions is None:
            active_actions = structural
        else:
            enabled_set = frozenset(enabled_actions)
            illegal = sorted(enabled_set - frozenset(structural))
            if illegal:
                raise InvalidStateTransitionError(
                    f"{self.name}: enabled_actions {illegal} not structurally legal in {current!r}",
                    machine=self.name,
                    from_state=current,
                    allowed_targets=self.allowed_targets(current),
                    allowed_actions=structural,
                )
            active_actions = tuple(a for a in structural if a in enabled_set)
        reasons = tuple(str(r) for r in blocking_reasons if str(r).strip())
        return StateSnapshot(
            machine=self.name,
            state=current,
            is_terminal=self.is_terminal(current),
            allowed_transitions=self.allowed_targets(current),
            allowed_actions=active_actions,
            blocking_reasons=reasons,
            reason_code=reason_code,
            recovery_action=recovery_action,
        )

    def to_mermaid(self) -> str:
        """Render a deterministic Mermaid ``stateDiagram-v2`` from this specification."""
        assert self.actions is not None
        action_labels: dict[tuple[str, str], list[str]] = {}
        for act, (srcs, dst) in self.actions.items():
            for src_state in srcs:
                actual_dst = src_state if dst is None else dst
                action_labels.setdefault((src_state, actual_dst), []).append(act)
        lines = ["stateDiagram-v2", f"    [*] --> {self.initial}"]
        for src_state in self.states:
            for dst in self.allowed_targets(src_state):
                labels = action_labels.get((src_state, dst))
                suffix = f" : {' / '.join(labels)}" if labels else ""
                lines.append(f"    {src_state} --> {dst}{suffix}")
            if src_state in self.terminal:
                lines.append(f"    {src_state} --> [*]")
        return "\n".join(lines)


@dataclass(frozen=True)
class ModelCheckReport:
    """Result of exhaustive CTL state-space verification (AG Safe & AG EF Goal)."""

    visited_states: int
    explored_edges: int
    safety_violations: tuple[tuple[tuple[str, ...], str], ...] = ()
    dead_end_traces: tuple[tuple[str, ...], ...] = ()

    @property
    def ok(self) -> bool:
        return not self.safety_violations and not self.dead_end_traces


def _reconstruct_trace(
    state: S, parents: Mapping[S, tuple[S | None, str]]
) -> tuple[str, ...]:
    steps: list[str] = []
    cur: S | None = state
    while cur is not None:
        prev, label = parents[cur]
        if prev is not None:
            steps.append(f"{label} -> {cur!r}")
        else:
            steps.append(f"init: {cur!r}")
        cur = prev
    steps.reverse()
    return tuple(steps)


def _backward_goal_closure(
    reachable: Iterable[S],
    reverse_edges: Mapping[S, list[S]],
    is_goal: Callable[[S], bool],
) -> set[S]:
    can_reach_goal: set[S] = {s for s in reachable if is_goal(s)}
    queue: deque[S] = deque(can_reach_goal)
    while queue:
        target = queue.popleft()
        for pred in reverse_edges.get(target, ()):
            if pred not in can_reach_goal:
                can_reach_goal.add(pred)
                queue.append(pred)
    return can_reach_goal


def verify_state_space(
    initial_states: Iterable[S],
    transitions_fn: Callable[[S], Iterable[tuple[str, S]]],
    *,
    invariant_fn: Callable[[S], Iterable[str]] | None = None,
    is_goal_fn: Callable[[S], bool] | None = None,
    max_states: int = 50_000,
) -> ModelCheckReport:
    """Exhaustively model-check safety (AG Safe) and liveness (AG EF Goal) via BFS.

    1. Forward BFS discovers all reachable composite states and checks ``invariant_fn``.
    2. Reverse BFS on the transpose transition graph checks ``AG EF Goal``: every
       reachable state must have at least one finite path to a goal/recovered state.
    """
    parents: dict[S, tuple[S | None, str]] = {}
    order: list[S] = []
    reverse_edges: dict[S, list[S]] = {}
    queue: deque[S] = deque()
    for init in initial_states:
        if init not in parents:
            parents[init] = (None, "init")
            order.append(init)
            queue.append(init)

    safety_failures: list[tuple[tuple[str, ...], str]] = []
    edge_count = 0
    while queue:
        if len(order) > max_states:
            raise RuntimeError(f"state space exceeded max_states={max_states}")
        state = queue.popleft()
        if invariant_fn is not None:
            for issue in invariant_fn(state):
                safety_failures.append((_reconstruct_trace(state, parents), issue))
        for action_label, nxt in transitions_fn(state):
            edge_count += 1
            reverse_edges.setdefault(nxt, []).append(state)
            if nxt not in parents:
                parents[nxt] = (state, action_label)
                order.append(nxt)
                queue.append(nxt)

    dead_ends: list[tuple[str, ...]] = []
    if is_goal_fn is not None:
        good = _backward_goal_closure(order, reverse_edges, is_goal_fn)
        for s in order:
            if s not in good:
                dead_ends.append(_reconstruct_trace(s, parents))

    return ModelCheckReport(
        visited_states=len(order),
        explored_edges=edge_count,
        safety_violations=tuple(safety_failures),
        dead_end_traces=tuple(dead_ends),
    )
