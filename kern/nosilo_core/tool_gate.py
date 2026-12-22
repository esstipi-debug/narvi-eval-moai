"""Tripartite pre-tool decision gate (SecureGARD / JevAct).

Evaluates whether a tool invocation is ``READY``, ``WAITING`` (authorized, but
recoverable preconditions like inputs or states are missing), or ``FORBIDDEN``
(unknown tool in closed-world mode, missing/expired/mismatched capability,
insufficient actions, forbidden state active, unpermitted untrusted-AI taint, or
replan budget exhausted).

Pure Python stdlib + relative ``.access`` imports only, keeping ``nosilo_core``
completely domain-agnostic and monotonic-non-expanding by construction: neither
``evaluate()`` nor ``replan_step()`` can ever widen ``ctx.capability``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from types import MappingProxyType
from typing import Any

from .access import DEFAULT_TENANT, Capability
from .governance_limits import evaluate_duty_separation


class GateVerdict(str, Enum):
    """Tripartite pre-tool authorization and readiness verdict."""

    READY = "READY"
    WAITING = "WAITING"
    FORBIDDEN = "FORBIDDEN"


@dataclass(frozen=True)
class ToolPrecondition:
    """Declarative capability and precondition contract for a single tool."""

    tool_key: str
    required_inputs: frozenset[str] = frozenset()
    required_actions: frozenset[str] = frozenset()
    required_states: frozenset[str] = frozenset()
    forbidden_states: frozenset[str] = frozenset()
    max_replan_attempts: int = 3
    recovery_tools: tuple[str, ...] = ()
    allows_untrusted_ai_args: bool = False
    allows_canary: bool = False
    duty_class: str | None = None
    honors_intervention_locks: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.tool_key, str) or not self.tool_key.strip():
            raise ValueError("ToolPrecondition.tool_key must be a non-empty string")
        if isinstance(self.max_replan_attempts, bool) or not isinstance(self.max_replan_attempts, int):
            raise TypeError("ToolPrecondition.max_replan_attempts must be an int")
        if self.max_replan_attempts < 0:
            raise ValueError("ToolPrecondition.max_replan_attempts must be >= 0")
        object.__setattr__(self, "required_inputs", frozenset(self.required_inputs))
        object.__setattr__(self, "required_actions", frozenset(self.required_actions))
        object.__setattr__(self, "required_states", frozenset(self.required_states))
        object.__setattr__(self, "forbidden_states", frozenset(self.forbidden_states))
        object.__setattr__(self, "recovery_tools", tuple(self.recovery_tools))


@dataclass(frozen=True)
class ExecutionContext:
    """Immutable runtime context evaluated by :class:`PreToolGate`."""

    tenant: str = DEFAULT_TENANT
    capability: Capability | None = None
    available_inputs: Mapping[str, Any] = field(default_factory=dict)
    states: frozenset[str] = frozenset()
    completed_tools: frozenset[str] = frozenset()
    replan_attempts: Mapping[str, int] = field(default_factory=dict)
    now: str | None = None
    is_canary: bool = False
    actor_duty: str | None = None
    active_lock_keys: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "available_inputs", MappingProxyType(dict(self.available_inputs)))
        object.__setattr__(self, "states", frozenset(self.states))
        object.__setattr__(self, "completed_tools", frozenset(self.completed_tools))
        object.__setattr__(
            self,
            "replan_attempts",
            MappingProxyType({str(k): int(v) for k, v in self.replan_attempts.items()}),
        )
        object.__setattr__(self, "active_lock_keys", frozenset(self.active_lock_keys))


@dataclass(frozen=True)
class GateDecision:
    """Structured verdict emitted by :meth:`PreToolGate.evaluate`."""

    verdict: GateVerdict
    tool_key: str
    reason_code: str
    missing_inputs: tuple[str, ...] = ()
    missing_states: tuple[str, ...] = ()
    recovery_hint: str = ""
    replan_remaining: int = 0
    granted_actions: frozenset[str] = frozenset()


def _parse_iso_instant(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _is_capability_expired(capability: Capability, now: str | None) -> bool:
    if capability.expires_at is None:
        return False
    effective_now = now if now is not None else datetime.now(timezone.utc).isoformat()
    exp_dt = _parse_iso_instant(capability.expires_at)
    now_dt = _parse_iso_instant(effective_now)
    if exp_dt is not None and now_dt is not None:
        return now_dt >= exp_dt
    return capability.is_expired(effective_now)


def _build_recovery_hint(
    precond: ToolPrecondition,
    missing_inputs: tuple[str, ...],
    missing_states: tuple[str, ...],
) -> str:
    parts: list[str] = []
    if missing_inputs:
        parts.append(f"Provide missing input(s): {', '.join(missing_inputs)}")
    if missing_states:
        parts.append(f"Satisfy required state(s): {', '.join(missing_states)}")
    if precond.recovery_tools:
        parts.append(f"Suggested recovery tool(s): {', '.join(precond.recovery_tools)}")
    return "; ".join(parts)


def _lock_key_matches(target_key: str, active_keys: frozenset[str]) -> bool:
    if target_key in active_keys:
        return True
    parts = target_key.split(":")
    if len(parts) == 3:
        t, ent, fld = parts
        return (
            f"{t}:{ent}:*" in active_keys
            or f"{t}:*:*" in active_keys
            or f"{t}:*:{fld}" in active_keys
        )
    if len(parts) == 2:
        t, ent = parts
        prefix = f"{t}:{ent}:"
        return f"{t}:*:*" in active_keys or any(k.startswith(prefix) for k in active_keys)
    return False


def _check_canary_and_taint_gates(
    precond: ToolPrecondition,
    ctx: ExecutionContext,
    tool_key: str,
    args: Mapping[str, Any] | None,
    canary: bool,
    has_untrusted_ai_taint: bool,
    remaining: int,
    granted_actions: frozenset[str],
) -> GateDecision | None:
    is_canary_call = bool(
        canary
        or ctx.is_canary
        or ("canary" in ctx.states)
        or (args is not None and args.get("canary") is True)
        or (ctx.available_inputs.get("canary") is True)
    )
    if is_canary_call and not precond.allows_canary:
        return GateDecision(
            verdict=GateVerdict.FORBIDDEN,
            tool_key=tool_key,
            reason_code="canary_write_blocked",
            recovery_hint="Canary transactions are strictly forbidden from reaching external or non-canary tools.",
            replan_remaining=remaining,
            granted_actions=granted_actions,
        )
    if has_untrusted_ai_taint and not precond.allows_untrusted_ai_args:
        return GateDecision(
            verdict=GateVerdict.FORBIDDEN,
            tool_key=tool_key,
            reason_code="untrusted_ai_taint",
            recovery_hint="Untrusted AI arguments are forbidden for this tool.",
            replan_remaining=remaining,
            granted_actions=granted_actions,
        )
    return None


def _check_duty_and_lock_gates(
    precond: ToolPrecondition,
    ctx: ExecutionContext,
    tool_key: str,
    target_lock_key: str | None,
    remaining: int,
    granted_actions: frozenset[str],
) -> GateDecision | None:
    if precond.duty_class is not None and ctx.actor_duty is not None:
        duty_err = evaluate_duty_separation(ctx.actor_duty, precond.duty_class)
        if duty_err is not None:
            return GateDecision(
                verdict=GateVerdict.FORBIDDEN,
                tool_key=tool_key,
                reason_code=duty_err,
                recovery_hint=f"Actor duty {ctx.actor_duty!r} cannot invoke {precond.duty_class!r} tool {tool_key!r}.",
                replan_remaining=remaining,
                granted_actions=granted_actions,
            )

    if precond.honors_intervention_locks and target_lock_key and _lock_key_matches(target_lock_key, ctx.active_lock_keys):
        return GateDecision(
            verdict=GateVerdict.FORBIDDEN,
            tool_key=tool_key,
            reason_code="human_intervention_lock_active",
            recovery_hint=f"Active human intervention lock covers {target_lock_key!r}.",
            replan_remaining=remaining,
            granted_actions=granted_actions,
        )
    return None


def replan_step(tool_key: str, ctx: ExecutionContext) -> ExecutionContext:
    """Return an updated context with ``replan_attempts[tool_key]`` incremented.

    Never mutates or expands ``ctx.capability`` (strict monotonic non-expansion).
    """
    updated = dict(ctx.replan_attempts)
    updated[tool_key] = int(updated.get(tool_key, 0)) + 1
    return replace(ctx, replan_attempts=updated)


class PreToolGate:
    """Deterministic fail-closed pre-tool capability & precondition gate."""

    def __init__(
        self,
        preconditions: Iterable[ToolPrecondition],
        *,
        closed_world: bool = True,
    ) -> None:
        by_key: dict[str, ToolPrecondition] = {}
        for precond in preconditions:
            if precond.tool_key in by_key:
                raise ValueError(f"Duplicate ToolPrecondition for tool_key={precond.tool_key!r}")
            by_key[precond.tool_key] = precond
        self._preconditions = by_key
        self.closed_world = bool(closed_world)

    def precondition_for(self, tool_key: str) -> ToolPrecondition | None:
        return self._preconditions.get(tool_key)

    def replan_step(self, tool_key: str, ctx: ExecutionContext) -> ExecutionContext:
        """Return updated context with incremented replan count and identical capability."""
        return replan_step(tool_key, ctx)

    def evaluate(
        self,
        tool_key: str,
        ctx: ExecutionContext,
        *,
        args: Mapping[str, Any] | None = None,
        has_untrusted_ai_taint: bool = False,
        canary: bool = False,
        now: str | None = None,
        target_lock_key: str | None = None,
    ) -> GateDecision:
        """Evaluate ``tool_key`` against ``ctx`` without ever expanding ``ctx.capability``."""
        granted_actions = ctx.capability.actions if ctx.capability is not None else frozenset()
        precond = self._preconditions.get(tool_key)
        if precond is None:
            if self.closed_world:
                return GateDecision(
                    verdict=GateVerdict.FORBIDDEN,
                    tool_key=tool_key,
                    reason_code="unknown_tool",
                    recovery_hint=f"Tool {tool_key!r} is not registered in closed-world gate policy.",
                    replan_remaining=0,
                    granted_actions=granted_actions,
                )
            precond = ToolPrecondition(tool_key=tool_key)

        attempts = int(ctx.replan_attempts.get(tool_key, 0))
        remaining = max(0, precond.max_replan_attempts - attempts)

        if ctx.capability is None:
            return GateDecision(
                verdict=GateVerdict.FORBIDDEN,
                tool_key=tool_key,
                reason_code="capability_missing",
                recovery_hint="Supply a valid Capability in ExecutionContext.",
                replan_remaining=remaining,
                granted_actions=granted_actions,
            )

        if ctx.capability.tenant != ctx.tenant:
            return GateDecision(
                verdict=GateVerdict.FORBIDDEN,
                tool_key=tool_key,
                reason_code="tenant_mismatch",
                recovery_hint=f"Capability tenant {ctx.capability.tenant!r} does not match {ctx.tenant!r}.",
                replan_remaining=remaining,
                granted_actions=granted_actions,
            )

        effective_now = now if now is not None else ctx.now
        if _is_capability_expired(ctx.capability, effective_now):
            return GateDecision(
                verdict=GateVerdict.FORBIDDEN,
                tool_key=tool_key,
                reason_code="capability_expired",
                recovery_hint=f"Capability expired at {ctx.capability.expires_at}.",
                replan_remaining=remaining,
                granted_actions=granted_actions,
            )

        missing_actions = tuple(
            action for action in sorted(precond.required_actions) if not ctx.capability.permits_action(action)
        )
        if missing_actions:
            return GateDecision(
                verdict=GateVerdict.FORBIDDEN,
                tool_key=tool_key,
                reason_code="capability_forbids_action",
                recovery_hint=f"Capability lacks required action(s): {', '.join(missing_actions)}.",
                replan_remaining=remaining,
                granted_actions=granted_actions,
            )

        active_forbidden = tuple(sorted(precond.forbidden_states & ctx.states))
        if active_forbidden:
            return GateDecision(
                verdict=GateVerdict.FORBIDDEN,
                tool_key=tool_key,
                reason_code="forbidden_state",
                recovery_hint=f"Forbidden state(s) active: {', '.join(active_forbidden)}.",
                replan_remaining=remaining,
                granted_actions=granted_actions,
            )

        sec_block = _check_canary_and_taint_gates(
            precond,
            ctx,
            tool_key,
            args,
            canary,
            has_untrusted_ai_taint,
            remaining,
            granted_actions,
        ) or _check_duty_and_lock_gates(
            precond, ctx, tool_key, target_lock_key, remaining, granted_actions
        )
        if sec_block is not None:
            return sec_block

        if attempts >= precond.max_replan_attempts:
            return GateDecision(
                verdict=GateVerdict.FORBIDDEN,
                tool_key=tool_key,
                reason_code="max_replan_attempts_exceeded",
                recovery_hint=f"Replan budget exhausted ({attempts}/{precond.max_replan_attempts}).",
                replan_remaining=0,
                granted_actions=granted_actions,
            )

        combined_inputs = dict(ctx.available_inputs)
        if args:
            combined_inputs.update(args)
        missing_inputs = tuple(
            sorted(key for key in precond.required_inputs if combined_inputs.get(key) is None)
        )
        missing_states = tuple(sorted(precond.required_states - ctx.states))
        if missing_inputs or missing_states:
            if missing_inputs and missing_states:
                reason_code = "missing_preconditions"
            elif missing_inputs:
                reason_code = "missing_inputs"
            else:
                reason_code = "missing_states"
            return GateDecision(
                verdict=GateVerdict.WAITING,
                tool_key=tool_key,
                reason_code=reason_code,
                missing_inputs=missing_inputs,
                missing_states=missing_states,
                recovery_hint=_build_recovery_hint(precond, missing_inputs, missing_states),
                replan_remaining=remaining,
                granted_actions=granted_actions,
            )

        return GateDecision(
            verdict=GateVerdict.READY,
            tool_key=tool_key,
            reason_code="ready",
            missing_inputs=(),
            missing_states=(),
            recovery_hint="",
            replan_remaining=remaining,
            granted_actions=granted_actions,
        )
