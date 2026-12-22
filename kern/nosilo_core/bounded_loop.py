"""Deterministic bounded agent loop controller (Plan -> Act -> Observe -> Update -> Verify -> Stop).

Pure Python stdlib + relative ``nosilo_core`` imports only (domain-agnostic).
Guarantees that:

1. An LLM/planner only proposes read-only steps (``Plan``); any write/mutation tier
   (``reversible`` / ``irreversible``) immediately exits the loop to external human
   sign-off (``STOP_AWAITING_HUMAN_SIGN``, ``TTL <= 120s`` for irreversible) with zero
   model retries on rejected writes.
2. Every ``Act`` invocation passes through a closed-world ``PreToolGate`` with
   recursive taint enforcement (``taint.contains_untrusted``).
3. Hard stop conditions (max steps, wall clock, token/context budget, repeated
   transition hash, stalled deficit, and ``PreToolGate`` replan exhaustion) execute
   outside the model.
4. Every run returns a verified ``GuidedOutcome`` and a float-free ZDR
   ``event-envelope/1`` audit chain containing zero raw operational rows or PII.
"""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from . import guided, sobre, taint, tool_gate, writeback

LOOP_PHASES: tuple[str, ...] = ("Plan", "Act", "Observe", "Update", "Verify", "Stop")

STOP_VERIFIED_OK = "STOP_VERIFIED_OK"
STOP_AWAITING_HUMAN_SIGN = "STOP_AWAITING_HUMAN_SIGN"
STOP_MAX_STEPS = "STOP_MAX_STEPS"
STOP_BUDGET_EXCEEDED = "STOP_BUDGET_EXCEEDED"
STOP_NO_PROGRESS_THRASHING = "STOP_NO_PROGRESS_THRASHING"
STOP_FAIL_CLOSED_ESCALATION = "STOP_FAIL_CLOSED_ESCALATION"

VALID_STOP_REASONS: tuple[str, ...] = (
    STOP_VERIFIED_OK,
    STOP_AWAITING_HUMAN_SIGN,
    STOP_MAX_STEPS,
    STOP_BUDGET_EXCEEDED,
    STOP_NO_PROGRESS_THRASHING,
    STOP_FAIL_CLOSED_ESCALATION,
)

CONTEXT_TIER_C0 = "C0"
CONTEXT_TIER_C1 = "C1"
CONTEXT_TIER_C2 = "C2"
VALID_CONTEXT_TIERS: tuple[str, ...] = (CONTEXT_TIER_C0, CONTEXT_TIER_C1, CONTEXT_TIER_C2)

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{1,39}$")


@dataclass(frozen=True)
class LoopBudget:
    """Hard deterministic execution bounds enforced outside the LLM."""

    max_steps: int = 4
    max_wall_seconds: float = 25.0
    max_input_tokens: int = 4000
    max_output_tokens: int = 1200
    max_context_chars: int = 3600
    max_repeat_transition: int = 2
    max_stalled_steps: int = 2

    def __post_init__(self) -> None:
        for name, val in (
            ("max_steps", self.max_steps),
            ("max_input_tokens", self.max_input_tokens),
            ("max_output_tokens", self.max_output_tokens),
            ("max_context_chars", self.max_context_chars),
            ("max_repeat_transition", self.max_repeat_transition),
            ("max_stalled_steps", self.max_stalled_steps),
        ):
            if isinstance(val, bool) or not isinstance(val, int) or val < 1:
                raise ValueError(f"{name} must be an integer >= 1, got {val!r}")
        if isinstance(self.max_wall_seconds, bool) or not isinstance(self.max_wall_seconds, (int, float)):
            raise ValueError(f"max_wall_seconds must be numeric, got {self.max_wall_seconds!r}")
        if self.max_wall_seconds <= 0.0:
            raise ValueError(f"max_wall_seconds must be > 0, got {self.max_wall_seconds!r}")


@dataclass(frozen=True)
class PlanStep:
    """Single bounded step proposed by a planner/model during the Plan phase."""

    tool_key: str
    args: Mapping[str, Any] = field(default_factory=dict)
    risk_tier: str = writeback.TIER_READ
    context_tier: str = CONTEXT_TIER_C0
    input_tokens: int = 0
    output_tokens: int = 0
    context_chars: int = 0
    rollback_plan: Mapping[str, Any] | None = None
    input_file_sha256: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.tool_key, str) or not self.tool_key.strip():
            raise ValueError("PlanStep.tool_key must be non-empty")
        for name, val in (
            ("input_tokens", self.input_tokens),
            ("output_tokens", self.output_tokens),
            ("context_chars", self.context_chars),
        ):
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise ValueError(f"PlanStep.{name} must be an int >= 0, got {val!r}")
        if self.input_file_sha256 and not _HEX64_RE.match(self.input_file_sha256):
            raise ValueError("PlanStep.input_file_sha256 must be empty or 64 lowercase hex chars")


@dataclass(frozen=True)
class Observation:
    """Structured deterministic output observed and verified after Act."""

    ok: bool
    error_code: str = ""
    missing_columns: tuple[str, ...] = ()
    qa_issues: tuple[str, ...] = ()
    violated_laws: tuple[str, ...] = ()
    output: Any = None
    numeric_conservation_ok: bool = True
    conservation_delta_e6: int = 0
    summary: str = ""


@dataclass(frozen=True)
class StepTrace:
    """Immutable per-step telemetry emitted for auditability (no raw data)."""

    step_index: int
    phases_completed: tuple[str, ...]
    tool_key: str
    context_tier: str
    gate_verdict: str
    gate_reason: str
    transition_hash: str
    deficit: tuple[int, int, int]
    ok: bool
    error_code: str
    elapsed_ms: int
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class BoundedLoopResult:
    """Terminal result of BoundedLoopController.run()."""

    stop_reason: str
    ok: bool
    steps_executed: int
    elapsed_ms: int
    total_input_tokens: int
    total_output_tokens: int
    traces: tuple[StepTrace, ...]
    final_output: Any
    staged_proposal: Mapping[str, Any] | None
    guided_outcome: guided.GuidedOutcome
    envelopes: tuple[dict[str, Any], ...]


def _hash_transition(tool_key: str, args: Mapping[str, Any], error_code: str) -> str:
    safe_args = sobre.sin_coma_flotante(dict(args))
    return hashlib.sha256(
        sobre.canonico([str(tool_key), safe_args, str(error_code)])
    ).hexdigest()


def _hash_args(args: Mapping[str, Any]) -> str:
    return hashlib.sha256(sobre.canonico(sobre.sin_coma_flotante(dict(args)))).hexdigest()


def _slug(value: str, fallback: str = "bounded-loop") -> str:
    cleaned = "".join(ch if ch.isascii() and (ch.isalnum() or ch == "-") else "-" for ch in value.lower())
    cleaned = "-".join(p for p in cleaned.split("-") if p)
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"{fallback}-{cleaned}" if cleaned else fallback
    if len(cleaned) < 2:
        cleaned = f"{cleaned}-0"
    out = cleaned[:40].rstrip("-")
    return out if _SLUG_RE.match(out) else fallback


def _step_event(
    *,
    producer: str,
    stream: str,
    tenant: str,
    step_index: int,
    tool_key: str,
    context_tier: str,
    gate_verdict: str,
    gate_reason: str,
    stop_reason: str,
    transition_hash: str,
    args_sha256: str,
    deficit: tuple[int, int, int],
    ok: bool,
    error_code: str,
    elapsed_ms: int,
    input_tokens: int,
    output_tokens: int,
    kind: str,
    event_type: str,
    summary: str,
    occurred_at: str,
    actor_seal: str | None,
    input_file_sha256: str = "",
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "producer": producer,
        "stream": stream,
        "event_id": f"loop:{tenant}:s{step_index}:{transition_hash[:12]}"[:128],
        "event_type": event_type[:64],
        "kind": kind,
        "actor": {
            "type": "agent",
            "role": "bounded-loop",
            "seal": actor_seal,
        },
        "objects": [
            {"type": "tenant", "id": tenant},
            {"type": "tool", "id": tool_key},
        ],
        "summary": " ".join(summary.split())[:280] or "Bounded loop step executed.",
        "occurred_at": occurred_at,
        "recorded_at": occurred_at,
        "payload": {
            "tenant_id": tenant,
            "step_index": int(step_index),
            "tool_key": str(tool_key),
            "context_tier": str(context_tier),
            "gate_verdict": str(gate_verdict),
            "gate_reason": str(gate_reason),
            "stop_reason": str(stop_reason),
            "transition_hash": transition_hash,
            "args_sha256": args_sha256,
            "deficit": [int(d) for d in deficit],
            "ok": bool(ok),
            "error_code": str(error_code),
            "elapsed_ms": int(elapsed_ms),
            "input_tokens": int(input_tokens),
            "output_tokens": int(output_tokens),
        },
        "signature_ref": None,
    }
    if input_file_sha256 and _HEX64_RE.match(input_file_sha256):
        event["attachments"] = [{"type": "source-export", "sha256": input_file_sha256}]
    return event


def _handoff_for_stop(
    *,
    stop_reason: str,
    summary: str,
    traces: tuple[StepTrace, ...],
    last_obs: Observation | None,
    staged_proposal: Mapping[str, Any] | None,
) -> guided.GuidedOutcome:
    if stop_reason == STOP_VERIFIED_OK:
        outcome = guided.as_executed(summary=summary, confidence=1.0)
        assert guided.verify_guided(outcome) == []
        return outcome

    if stop_reason == STOP_AWAITING_HUMAN_SIGN:
        assert staged_proposal is not None
        risk_tier = str(staged_proposal.get("risk_tier", writeback.TIER_IRREVERSIBLE))
        ttl_s = int(staged_proposal.get("ttl_max_seconds", 120))
        packet = guided.HandoffPacket(
            title="Aprobación humana requerida fuera del bucle",
            steps=[
                "Revisar el changeset y los impactos verificados fuera del bucle LLM.",
                f"Firmar aprobación explícita con Separación de Funciones (TTL <= {ttl_s}s).",
            ],
            artifact=f"tool={staged_proposal.get('tool_key')}; risk_tier={risk_tier}; ttl={ttl_s}s",
            data={str(k): v for k, v in staged_proposal.items()},
            deadline=f"TTL <= {ttl_s}s",
            risk_if_skipped="Mutación en sistema cliente sin firma humana vigente ni reversión validada.",
        )
        residual = guided.Residual(
            description=f"Compromiso {risk_tier} detenido fuera del bucle de reintentos para firma humana (<= {ttl_s}s).",
            owner=guided.OWNER_HUMAN,
            risk_if_skipped="Ejecución de escritura no autorizada por el responsable humano.",
        )
        outcome = guided.as_handoff(summary=summary, packets=[packet], confidence=0.85, residuals=[residual])
        assert guided.verify_guided(outcome) == []
        return outcome

    missing = list(last_obs.missing_columns) if last_obs else []
    qa = list(last_obs.qa_issues) if last_obs else []
    laws = list(last_obs.violated_laws) if last_obs else []
    steps = [f"Cierre fail-closed ({stop_reason}) tras {len(traces)} paso(s)."]
    if missing:
        steps.append(f"Completar columnas faltantes: {', '.join(missing)}.")
    if qa:
        steps.append(f"Resolver incidencias QA: {', '.join(qa[:3])}.")
    if laws:
        steps.append(f"Resolver violaciones de conservación: {', '.join(laws)}.")
    if len(steps) == 1:
        steps.append("Revisar diagnóstico ZDR en event-envelope/1 y corregir entradas antes de re-ejecutar.")
    packet = guided.HandoffPacket(
        title=f"Escalamiento fail-closed ({stop_reason})",
        steps=steps,
        artifact=f"stop_reason={stop_reason}; steps={len(traces)}",
        data={
            "stop_reason": stop_reason,
            "missing_columns": missing,
            "qa_issues": qa,
            "violated_laws": laws,
        },
        risk_if_skipped="Entregar números no verificados o consumir presupuesto en bucle sin progreso.",
    )
    residual = guided.Residual(
        description=f"Corrida detenida por guarda determinista ({stop_reason}).",
        owner=guided.OWNER_HUMAN,
        risk_if_skipped="Uso operativo de diagnósticos incompletos o bloqueados.",
    )
    outcome = guided.as_handoff(summary=summary, packets=[packet], confidence=0.35, residuals=[residual])
    assert guided.verify_guided(outcome) == []
    return outcome


def _is_verified_ok(obs: Observation) -> bool:
    return bool(
        obs.ok
        and not obs.qa_issues
        and not obs.violated_laws
        and obs.numeric_conservation_ok
        and obs.conservation_delta_e6 == 0
    )


def _infer_effective_error(obs: Observation, verified_ok: bool) -> str:
    if verified_ok or obs.error_code:
        return obs.error_code
    if not obs.numeric_conservation_ok:
        return "NUMERIC_CONSERVATION_FAILED"
    if obs.conservation_delta_e6 != 0:
        return "CONSERVATION_DELTA_NONZERO"
    if obs.violated_laws:
        return "TRUNK_LAW_VIOLATION"
    if obs.qa_issues:
        return "QA_FAILED"
    return "VERIFICATION_FAILED"


class BoundedLoopController:
    """Enforces ``Plan -> Act -> Observe -> Update -> Verify -> Stop`` around a planner/actor."""

    def __init__(
        self,
        pre_tool_gate: tool_gate.PreToolGate,
        *,
        budget: LoopBudget | None = None,
        producer: str = "kern",
        stream: str = "bounded-loop",
        seal_key: bytes | None = None,
        clock: Callable[[], float] | None = None,
        utc_now: Callable[[], datetime] | None = None,
    ) -> None:
        if not pre_tool_gate.closed_world:
            raise ValueError("BoundedLoopController requires PreToolGate(closed_world=True)")
        self.pre_tool_gate = pre_tool_gate
        self.budget = budget if budget is not None else LoopBudget()
        self.producer = _slug(producer, "kern")
        self.stream = _slug(stream, "bounded-loop")
        self.seal_key = seal_key
        self._clock = clock if clock is not None else time.monotonic
        self._utc_now = utc_now if utc_now is not None else (lambda: datetime.now(timezone.utc))

    def _elapsed_ms_since(self, since: float) -> int:
        return max(0, int((self._clock() - since) * 1000))

    def _check_pre_step_limits(
        self,
        *,
        step: PlanStep | None,
        total_in: int,
        total_out: int,
    ) -> tuple[str, str] | None:
        if step is None:
            return STOP_FAIL_CLOSED_ESCALATION, "Planner devolvió PlanStep nulo; cierre fail-closed."
        if step.context_tier not in VALID_CONTEXT_TIERS:
            return (
                STOP_FAIL_CLOSED_ESCALATION,
                f"Context tier inválido ({step.context_tier!r}); cierre fail-closed.",
            )
        if step.context_chars > self.budget.max_context_chars:
            return (
                STOP_BUDGET_EXCEEDED,
                f"Contexto ({step.context_chars} chars) excede tope de {self.budget.max_context_chars} chars.",
            )
        if (total_in + step.input_tokens) > self.budget.max_input_tokens or (
            total_out + step.output_tokens
        ) > self.budget.max_output_tokens:
            return STOP_BUDGET_EXCEEDED, "Presupuesto de tokens excedido antes de ejecutar paso."
        return None

    def _handle_write_gate_step(
        self,
        *,
        step: PlanStep,
        step_idx: int,
        step_start: float,
        ctx: tool_gate.ExecutionContext,
        has_taint: bool,
        args_sha: str,
        actor_seal: str | None,
        stager: Callable[[PlanStep, tool_gate.ExecutionContext], Mapping[str, Any]] | None,
    ) -> tuple[str, str, StepTrace | None, dict[str, Any] | None, dict[str, Any] | None]:
        if step.risk_tier not in (writeback.TIER_REVERSIBLE, writeback.TIER_IRREVERSIBLE):
            return (
                STOP_FAIL_CLOSED_ESCALATION,
                f"Risk tier inválido {step.risk_tier!r}; cierre fail-closed.",
                None,
                None,
                None,
            )
        gate_dec = self.pre_tool_gate.evaluate(
            step.tool_key,
            ctx,
            args=step.args,
            has_untrusted_ai_taint=has_taint,
        )
        elapsed_step_ms = self._elapsed_ms_since(step_start)
        t_hash = _hash_transition(step.tool_key, step.args, f"write_gate:{gate_dec.reason_code}")
        now_utc = sobre.a_utc(self._utc_now())
        if gate_dec.verdict == tool_gate.GateVerdict.FORBIDDEN:
            stop_reason = STOP_FAIL_CLOSED_ESCALATION
            stop_summary = f"Compuerta previa bloqueó escritura ({gate_dec.reason_code})."
            trace = StepTrace(
                step_index=step_idx,
                phases_completed=("Plan", "Act", "Stop"),
                tool_key=step.tool_key,
                context_tier=step.context_tier,
                gate_verdict=gate_dec.verdict.value,
                gate_reason=gate_dec.reason_code,
                transition_hash=t_hash,
                deficit=(0, 1, 0),
                ok=False,
                error_code=gate_dec.reason_code,
                elapsed_ms=elapsed_step_ms,
                input_tokens=step.input_tokens,
                output_tokens=step.output_tokens,
            )
            evt = _step_event(
                producer=self.producer,
                stream=self.stream,
                tenant=ctx.tenant,
                step_index=step_idx,
                tool_key=step.tool_key,
                context_tier=step.context_tier,
                gate_verdict=gate_dec.verdict.value,
                gate_reason=gate_dec.reason_code,
                stop_reason=stop_reason,
                transition_hash=t_hash,
                args_sha256=args_sha,
                deficit=(0, 1, 0),
                ok=False,
                error_code=gate_dec.reason_code,
                elapsed_ms=elapsed_step_ms,
                input_tokens=step.input_tokens,
                output_tokens=step.output_tokens,
                kind="alert",
                event_type="loop.write_gate.forbidden",
                summary=stop_summary,
                occurred_at=now_utc,
                actor_seal=actor_seal,
                input_file_sha256=step.input_file_sha256,
            )
            return stop_reason, stop_summary, trace, evt, None

        ttl_max = int(writeback.RISK_TIER_TTL_POLICY.max_for(step.risk_tier))
        staged_raw = dict(stager(step, ctx)) if stager is not None else {}
        staged_proposal = {
            "tool_key": step.tool_key,
            "risk_tier": step.risk_tier,
            "ttl_max_seconds": ttl_max,
            "requires_human_signature": True,
            "has_rollback_plan": bool(step.rollback_plan),
            "args_sha256": args_sha,
            **{str(k): v for k, v in staged_raw.items()},
        }
        stop_reason = STOP_AWAITING_HUMAN_SIGN
        stop_summary = (
            f"Propuesta de escritura ({step.risk_tier}) estacionada fuera del bucle "
            f"para firma humana (TTL <= {ttl_max}s)."
        )
        trace = StepTrace(
            step_index=step_idx,
            phases_completed=("Plan", "Act", "Stop"),
            tool_key=step.tool_key,
            context_tier=step.context_tier,
            gate_verdict=gate_dec.verdict.value,
            gate_reason=gate_dec.reason_code,
            transition_hash=t_hash,
            deficit=(0, 0, 0),
            ok=False,
            error_code=STOP_AWAITING_HUMAN_SIGN,
            elapsed_ms=elapsed_step_ms,
            input_tokens=step.input_tokens,
            output_tokens=step.output_tokens,
        )
        evt = _step_event(
            producer=self.producer,
            stream=self.stream,
            tenant=ctx.tenant,
            step_index=step_idx,
            tool_key=step.tool_key,
            context_tier=step.context_tier,
            gate_verdict=gate_dec.verdict.value,
            gate_reason=gate_dec.reason_code,
            stop_reason=stop_reason,
            transition_hash=t_hash,
            args_sha256=args_sha,
            deficit=(0, 0, 0),
            ok=False,
            error_code=STOP_AWAITING_HUMAN_SIGN,
            elapsed_ms=elapsed_step_ms,
            input_tokens=step.input_tokens,
            output_tokens=step.output_tokens,
            kind="proposal",
            event_type="loop.write_gate.staged",
            summary=stop_summary,
            occurred_at=now_utc,
            actor_seal=actor_seal,
            input_file_sha256=step.input_file_sha256,
        )
        return stop_reason, stop_summary, trace, evt, staged_proposal

    def _build_forbidden_step(
        self,
        *,
        step: PlanStep,
        step_idx: int,
        step_start: float,
        ctx: tool_gate.ExecutionContext,
        gate_dec: tool_gate.GateDecision,
        args_sha: str,
        actor_seal: str | None,
    ) -> tuple[str, str, StepTrace, dict[str, Any]]:
        elapsed_step_ms = self._elapsed_ms_since(step_start)
        t_hash = _hash_transition(step.tool_key, step.args, gate_dec.reason_code)
        stop_reason = (
            STOP_NO_PROGRESS_THRASHING
            if gate_dec.reason_code == "max_replan_attempts_exceeded"
            else STOP_FAIL_CLOSED_ESCALATION
        )
        stop_summary = f"PreToolGate bloqueó '{step.tool_key}' ({gate_dec.reason_code})."
        trace = StepTrace(
            step_index=step_idx,
            phases_completed=("Plan", "Act", "Stop"),
            tool_key=step.tool_key,
            context_tier=step.context_tier,
            gate_verdict=gate_dec.verdict.value,
            gate_reason=gate_dec.reason_code,
            transition_hash=t_hash,
            deficit=(0, 1, 0),
            ok=False,
            error_code=gate_dec.reason_code,
            elapsed_ms=elapsed_step_ms,
            input_tokens=step.input_tokens,
            output_tokens=step.output_tokens,
        )
        evt = _step_event(
            producer=self.producer,
            stream=self.stream,
            tenant=ctx.tenant,
            step_index=step_idx,
            tool_key=step.tool_key,
            context_tier=step.context_tier,
            gate_verdict=gate_dec.verdict.value,
            gate_reason=gate_dec.reason_code,
            stop_reason=stop_reason,
            transition_hash=t_hash,
            args_sha256=args_sha,
            deficit=(0, 1, 0),
            ok=False,
            error_code=gate_dec.reason_code,
            elapsed_ms=elapsed_step_ms,
            input_tokens=step.input_tokens,
            output_tokens=step.output_tokens,
            kind="alert",
            event_type="loop.stopped.forbidden",
            summary=stop_summary,
            occurred_at=sobre.a_utc(self._utc_now()),
            actor_seal=actor_seal,
            input_file_sha256=step.input_file_sha256,
        )
        return stop_reason, stop_summary, trace, evt

    def _execute_read_step(
        self,
        *,
        step: PlanStep,
        ctx: tool_gate.ExecutionContext,
        gate_dec: tool_gate.GateDecision,
        actor: Callable[[PlanStep, tool_gate.ExecutionContext], Observation],
        verifier: Callable[[PlanStep, Observation], Observation] | None,
    ) -> tuple[Observation, bool, str, tuple[int, int, int], int]:
        if gate_dec.verdict == tool_gate.GateVerdict.WAITING:
            obs = Observation(
                ok=False,
                error_code=gate_dec.reason_code,
                missing_columns=gate_dec.missing_inputs,
                qa_issues=(),
                violated_laws=(),
                summary=gate_dec.recovery_hint or gate_dec.reason_code,
            )
        else:
            obs = actor(step, ctx)
        if verifier is not None:
            obs = verifier(step, obs)
        verified_ok = _is_verified_ok(obs)
        eff_error = _infer_effective_error(obs, verified_ok)
        deficit = (len(obs.missing_columns), len(obs.qa_issues), len(obs.violated_laws))
        deficit_score = sum(deficit) + (0 if verified_ok or sum(deficit) > 0 else 1)
        return obs, verified_ok, eff_error, deficit, deficit_score

    def _evaluate_replan_halt(
        self,
        *,
        start_mono: float,
        repeat_count: int,
        deficit_score: int,
        prev_deficit_score: int | None,
        stalled_steps: int,
    ) -> tuple[bool, str | None, str | None, int]:
        if (self._clock() - start_mono) > self.budget.max_wall_seconds:
            return (
                True,
                STOP_BUDGET_EXCEEDED,
                f"Presupuesto de reloj ({self.budget.max_wall_seconds:.1f}s) excedido.",
                stalled_steps,
            )
        if repeat_count >= self.budget.max_repeat_transition:
            return (
                True,
                STOP_NO_PROGRESS_THRASHING,
                f"Thrashing detectado: transición idéntica repetida {repeat_count} veces.",
                stalled_steps,
            )
        next_stalled = (
            stalled_steps + 1
            if (prev_deficit_score is not None and deficit_score >= prev_deficit_score)
            else 0
        )
        if next_stalled >= self.budget.max_stalled_steps:
            return (
                True,
                STOP_NO_PROGRESS_THRASHING,
                f"Progreso nulo detectado: {next_stalled} pasos sin reducir déficit.",
                next_stalled,
            )
        return False, None, None, next_stalled

    def _build_verified_step(
        self,
        *,
        step: PlanStep,
        step_idx: int,
        elapsed_step_ms: int,
        ctx: tool_gate.ExecutionContext,
        gate_dec: tool_gate.GateDecision,
        t_hash: str,
        args_sha: str,
        obs: Observation,
        actor_seal: str | None,
    ) -> tuple[str, str, StepTrace, dict[str, Any]]:
        stop_summary = obs.summary or f"'{step.tool_key}' verificado con conservación exacta."
        trace = StepTrace(
            step_index=step_idx,
            phases_completed=LOOP_PHASES,
            tool_key=step.tool_key,
            context_tier=step.context_tier,
            gate_verdict=gate_dec.verdict.value,
            gate_reason=gate_dec.reason_code,
            transition_hash=t_hash,
            deficit=(0, 0, 0),
            ok=True,
            error_code="",
            elapsed_ms=elapsed_step_ms,
            input_tokens=step.input_tokens,
            output_tokens=step.output_tokens,
        )
        evt = _step_event(
            producer=self.producer,
            stream=self.stream,
            tenant=ctx.tenant,
            step_index=step_idx,
            tool_key=step.tool_key,
            context_tier=step.context_tier,
            gate_verdict=gate_dec.verdict.value,
            gate_reason=gate_dec.reason_code,
            stop_reason=STOP_VERIFIED_OK,
            transition_hash=t_hash,
            args_sha256=args_sha,
            deficit=(0, 0, 0),
            ok=True,
            error_code="",
            elapsed_ms=elapsed_step_ms,
            input_tokens=step.input_tokens,
            output_tokens=step.output_tokens,
            kind="record",
            event_type="loop.verified.ok",
            summary=stop_summary,
            occurred_at=sobre.a_utc(self._utc_now()),
            actor_seal=actor_seal,
            input_file_sha256=step.input_file_sha256,
        )
        return STOP_VERIFIED_OK, stop_summary, trace, evt

    def _build_replan_step(
        self,
        *,
        step: PlanStep,
        step_idx: int,
        elapsed_step_ms: int,
        ctx: tool_gate.ExecutionContext,
        gate_dec: tool_gate.GateDecision,
        t_hash: str,
        args_sha: str,
        deficit: tuple[int, int, int],
        eff_error: str,
        halt_now: bool,
        stop_reason: str,
        stop_summary: str,
        obs: Observation,
        actor_seal: str | None,
    ) -> tuple[StepTrace, dict[str, Any]]:
        trace = StepTrace(
            step_index=step_idx,
            phases_completed=LOOP_PHASES if halt_now else ("Plan", "Act", "Observe", "Update", "Verify"),
            tool_key=step.tool_key,
            context_tier=step.context_tier,
            gate_verdict=gate_dec.verdict.value,
            gate_reason=gate_dec.reason_code,
            transition_hash=t_hash,
            deficit=deficit,
            ok=False,
            error_code=eff_error,
            elapsed_ms=elapsed_step_ms,
            input_tokens=step.input_tokens,
            output_tokens=step.output_tokens,
        )
        evt = _step_event(
            producer=self.producer,
            stream=self.stream,
            tenant=ctx.tenant,
            step_index=step_idx,
            tool_key=step.tool_key,
            context_tier=step.context_tier,
            gate_verdict=gate_dec.verdict.value,
            gate_reason=gate_dec.reason_code,
            stop_reason=stop_reason if halt_now else "CONTINUE",
            transition_hash=t_hash,
            args_sha256=args_sha,
            deficit=deficit,
            ok=False,
            error_code=eff_error,
            elapsed_ms=elapsed_step_ms,
            input_tokens=step.input_tokens,
            output_tokens=step.output_tokens,
            kind="alert" if halt_now else "record",
            event_type="loop.stopped.fail_closed" if halt_now else "loop.step.replan",
            summary=stop_summary if halt_now else (obs.summary or f"Replan ({eff_error})."),
            occurred_at=sobre.a_utc(self._utc_now()),
            actor_seal=actor_seal,
            input_file_sha256=step.input_file_sha256,
        )
        return trace, evt

    def _build_terminal_alert_event(
        self,
        *,
        ctx: tool_gate.ExecutionContext,
        step_index: int,
        stop_reason: str,
        stop_summary: str,
        start_mono: float,
        total_in: int,
        total_out: int,
        actor_seal: str | None,
    ) -> dict[str, Any]:
        return _step_event(
            producer=self.producer,
            stream=self.stream,
            tenant=ctx.tenant,
            step_index=step_index,
            tool_key="bounded-loop",
            context_tier=CONTEXT_TIER_C0,
            gate_verdict=tool_gate.GateVerdict.FORBIDDEN.value,
            gate_reason=stop_reason,
            stop_reason=stop_reason,
            transition_hash=_hash_transition("bounded-loop", {}, stop_reason),
            args_sha256=_hash_args({}),
            deficit=(0, 1, 0),
            ok=False,
            error_code=stop_reason,
            elapsed_ms=self._elapsed_ms_since(start_mono),
            input_tokens=total_in,
            output_tokens=total_out,
            kind="alert",
            event_type="loop.stopped.fail_closed",
            summary=stop_summary,
            occurred_at=sobre.a_utc(self._utc_now()),
            actor_seal=actor_seal,
        )

    def _seal_and_verify(self, raw_events: list[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
        sealed = sobre.sellar_flujo(raw_events)
        chain_errors = sobre.verificar_cadena(sealed)
        if chain_errors:
            raise RuntimeError(f"Broken event-envelope/1 chain in BoundedLoopController: {chain_errors}")
        return tuple(sealed)

    def run(
        self,
        *,
        exec_ctx: tool_gate.ExecutionContext,
        planner: Callable[
            [int, tuple[StepTrace, ...], tool_gate.ExecutionContext],
            PlanStep | None,
        ],
        actor: Callable[[PlanStep, tool_gate.ExecutionContext], Observation],
        verifier: Callable[[PlanStep, Observation], Observation] | None = None,
        stager: Callable[[PlanStep, tool_gate.ExecutionContext], Mapping[str, Any]] | None = None,
        actor_credential: str | None = None,
    ) -> BoundedLoopResult:
        start_mono = self._clock()
        actor_seal = sobre.sello(actor_credential, self.seal_key)
        ctx = exec_ctx
        traces: list[StepTrace] = []
        raw_events: list[dict[str, Any]] = []
        transition_counts: dict[str, int] = {}
        prev_deficit_score: int | None = None
        stalled_steps = 0
        total_in = 0
        total_out = 0
        last_obs: Observation | None = None
        staged_proposal: dict[str, Any] | None = None
        stop_reason = STOP_MAX_STEPS
        stop_summary = f"Tope de {self.budget.max_steps} paso(s) alcanzado sin verificación completa."
        ok = False

        for step_idx in range(self.budget.max_steps):
            if (self._clock() - start_mono) > self.budget.max_wall_seconds:
                stop_reason = STOP_BUDGET_EXCEEDED
                stop_summary = f"Presupuesto de reloj ({self.budget.max_wall_seconds:.1f}s) excedido."
                break

            step_start = self._clock()
            step = planner(step_idx, tuple(traces), ctx)
            limit_err = self._check_pre_step_limits(step=step, total_in=total_in, total_out=total_out)
            if limit_err is not None:
                stop_reason, stop_summary = limit_err
                break

            assert step is not None
            total_in += step.input_tokens
            total_out += step.output_tokens
            has_taint = taint.contains_untrusted(step.args)
            args_sha = _hash_args(step.args)

            # External write-gate boundary: NEVER retry mutations inside model loop.
            if step.risk_tier != writeback.TIER_READ:
                stop_reason, stop_summary, w_trace, w_evt, staged_proposal = self._handle_write_gate_step(
                    step=step,
                    step_idx=step_idx,
                    step_start=step_start,
                    ctx=ctx,
                    has_taint=has_taint,
                    args_sha=args_sha,
                    actor_seal=actor_seal,
                    stager=stager,
                )
                if w_trace is not None and w_evt is not None:
                    traces.append(w_trace)
                    raw_events.append(w_evt)
                break

            gate_dec = self.pre_tool_gate.evaluate(
                step.tool_key,
                ctx,
                args=step.args,
                has_untrusted_ai_taint=has_taint,
            )
            if gate_dec.verdict == tool_gate.GateVerdict.FORBIDDEN:
                stop_reason, stop_summary, f_trace, f_evt = self._build_forbidden_step(
                    step=step,
                    step_idx=step_idx,
                    step_start=step_start,
                    ctx=ctx,
                    gate_dec=gate_dec,
                    args_sha=args_sha,
                    actor_seal=actor_seal,
                )
                traces.append(f_trace)
                raw_events.append(f_evt)
                break

            obs, verified_ok, eff_error, deficit, deficit_score = self._execute_read_step(
                step=step,
                ctx=ctx,
                gate_dec=gate_dec,
                actor=actor,
                verifier=verifier,
            )
            t_hash = _hash_transition(step.tool_key, step.args, eff_error)
            transition_counts[t_hash] = transition_counts.get(t_hash, 0) + 1
            elapsed_step_ms = self._elapsed_ms_since(step_start)
            last_obs = obs

            if verified_ok:
                ok = True
                stop_reason, stop_summary, v_trace, v_evt = self._build_verified_step(
                    step=step,
                    step_idx=step_idx,
                    elapsed_step_ms=elapsed_step_ms,
                    ctx=ctx,
                    gate_dec=gate_dec,
                    t_hash=t_hash,
                    args_sha=args_sha,
                    obs=obs,
                    actor_seal=actor_seal,
                )
                traces.append(v_trace)
                raw_events.append(v_evt)
                break

            halt_now, halt_reason, halt_summary, stalled_steps = self._evaluate_replan_halt(
                start_mono=start_mono,
                repeat_count=transition_counts[t_hash],
                deficit_score=deficit_score,
                prev_deficit_score=prev_deficit_score,
                stalled_steps=stalled_steps,
            )
            prev_deficit_score = deficit_score
            if halt_reason is not None and halt_summary is not None:
                stop_reason, stop_summary = halt_reason, halt_summary

            r_trace, r_evt = self._build_replan_step(
                step=step,
                step_idx=step_idx,
                elapsed_step_ms=elapsed_step_ms,
                ctx=ctx,
                gate_dec=gate_dec,
                t_hash=t_hash,
                args_sha=args_sha,
                deficit=deficit,
                eff_error=eff_error,
                halt_now=halt_now,
                stop_reason=stop_reason,
                stop_summary=stop_summary,
                obs=obs,
                actor_seal=actor_seal,
            )
            traces.append(r_trace)
            raw_events.append(r_evt)
            if halt_now:
                break

            ctx = tool_gate.replan_step(step.tool_key, ctx)

        if not raw_events or raw_events[-1]["payload"]["stop_reason"] == "CONTINUE":
            raw_events.append(
                self._build_terminal_alert_event(
                    ctx=ctx,
                    step_index=len(traces),
                    stop_reason=stop_reason,
                    stop_summary=stop_summary,
                    start_mono=start_mono,
                    total_in=total_in,
                    total_out=total_out,
                    actor_seal=actor_seal,
                )
            )

        sealed = self._seal_and_verify(raw_events)
        outcome = _handoff_for_stop(
            stop_reason=stop_reason,
            summary=stop_summary,
            traces=tuple(traces),
            last_obs=last_obs,
            staged_proposal=staged_proposal,
        )
        return BoundedLoopResult(
            stop_reason=stop_reason,
            ok=ok,
            steps_executed=len(traces),
            elapsed_ms=self._elapsed_ms_since(start_mono),
            total_input_tokens=total_in,
            total_output_tokens=total_out,
            traces=tuple(traces),
            final_output=last_obs.output if (ok and last_obs is not None) else None,
            staged_proposal=staged_proposal,
            guided_outcome=outcome,
            envelopes=sealed,
        )


__all__ = [
    "CONTEXT_TIER_C0",
    "CONTEXT_TIER_C1",
    "CONTEXT_TIER_C2",
    "LOOP_PHASES",
    "STOP_AWAITING_HUMAN_SIGN",
    "STOP_BUDGET_EXCEEDED",
    "STOP_FAIL_CLOSED_ESCALATION",
    "STOP_MAX_STEPS",
    "STOP_NO_PROGRESS_THRASHING",
    "STOP_VERIFIED_OK",
    "VALID_CONTEXT_TIERS",
    "VALID_STOP_REASONS",
    "BoundedLoopController",
    "BoundedLoopResult",
    "LoopBudget",
    "Observation",
    "PlanStep",
    "StepTrace",
]
