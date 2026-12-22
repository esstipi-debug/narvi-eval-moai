"""The orchestrator: brief + optional data -> routed, QA-gated deliverable."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from jobs import intake
from nosilo_core import sobre
from nosilo_core.access import Capability
from nosilo_core.bounded_loop import (
    CONTEXT_TIER_C0,
    CONTEXT_TIER_C1,
    STOP_FAIL_CLOSED_ESCALATION,
    BoundedLoopController,
    BoundedLoopResult,
    LoopBudget,
    Observation,
    PlanStep,
)
from nosilo_core.client_lessons import (
    LESSON_COLUMN_ROLE_MAPPING,
    LESSON_DUPLICATE_COLUMN,
    LESSON_SHIFT_CUTOFF,
    LESSON_TIMEZONE_NORM,
    ClientLessonStore,
    LessonError,
    normalize_tenant_id,
)
from nosilo_core.guided import HandoffPacket, Residual, as_handoff, verify_guided
from nosilo_core.llm import LLMProvider, RulesFallback, get_provider, narrative_rewrite
from nosilo_core.registry import Tool, ToolRegistry
from nosilo_core.taint import contains_untrusted
from nosilo_core.tool_gate import ExecutionContext, GateVerdict, PreToolGate, ToolPrecondition
from nosilo_core.types import (
    REASON_AMBIGUOUS_INTENT,
    REASON_ANONYMOUS_WRITE_REFUSED,
    REASON_CORRUPT_CLIENT_PROFILE,
    REASON_INTERNAL_ERROR,
    REASON_INVALID_VERTICAL_PROFILE,
    REASON_MISSING_CLIENT_PARAMS,
    REASON_MISSING_DATA_FILE,
    REASON_OK,
    REASON_PREPARE_NEEDS_CLARIFICATION,
    REASON_PREPARE_NEEDS_DATA,
    REASON_QA_FAILED,
    REASON_SERVER_AUTH_REQUIRED,
    REASON_UNKNOWN_JOB_TYPE,
    REASON_VERTICAL_VETO,
    STATUS_ERROR,
    STATUS_NEEDS_CLARIFICATION,
    STATUS_NEEDS_DATA,
    STATUS_OK,
    STATUS_QA_FAILED,
    JobRequest,
    JobResult,
)
from nosilo_core.writeback import TIER_READ
from src import caller_context, client_profile, vertical_profile
from src.connectors import lectura
from src.connectors.lectura import Reading
from src.sku_dossier import SkuDossier
from src.trunk.dag import OperationalConstraintDAG
from src.trunk.types import VALID_INTENT_KINDS, CoupledDecisionDossier, PerturbationIntent
from src.trunk.world_state import CanonicalWorldState

from . import citation_gate, metrics, server_connection
from . import surface as surface_policy
from .guided_bridge import to_guided_outcome
from .intent import classify
from .knowledge import KnowledgeBase, OntologyContext
from .narrative_critic import review_narrative
from .packages import deck_accepts_readings
from .sku_ontology_bridge import SkuOntologyOverlay, analyze_sku_dossier
from .tools import build_default_registry

logger = logging.getLogger(__name__)


@dataclass
class _Corrida:
    """Lo que ``_run`` deja dicho para la frontera unica de ``run``: que claves del llamador
    no uso, y que herramienta eligio (una negativa que sale por excepcion la nombra)."""

    ignored: list[str] = field(default_factory=list)
    tool: str | None = None
    confianza: float = 0.0


def _como_llamador(server_writes: bool) -> contextlib.AbstractContextManager:
    """Sin clave de API (``server_writes=False``) la corrida entera es de un llamador anonimo
    (P-16, ``src/caller_context.py``): una escritura que dejaria una aprobacion en el servidor
    se niega a si misma, venga por el camino que venga."""
    return contextlib.nullcontext() if server_writes else caller_context.anonymous_caller()


def _negativa_de_escritura(negativa: caller_context.AnonymousWriteRefused, corrida: _Corrida) -> JobResult:
    """La misma forma que el veto de un rubro y que P-15: ``summary`` con el motivo y
    ``clarifications`` con la salida, nombrando la herramienta."""
    return JobResult(
        status=STATUS_NEEDS_CLARIFICATION, tool=corrida.tool, confidence=corrida.confianza,
        deliverables={}, summary=f"{corrida.tool or 'this tool'}: {negativa.reason}",
        clarifications=[negativa.instead], reason_code=REASON_ANONYMOUS_WRITE_REFUSED,
    )


def _intent_reason(job_type_override: str | None) -> str:
    return REASON_UNKNOWN_JOB_TYPE if job_type_override else REASON_AMBIGUOUS_INTENT


def _veto_reason(tool: Tool, server_connections: bool) -> str:
    if not server_connections and server_connection.refusal(tool) is not None:
        return REASON_SERVER_AUTH_REQUIRED
    return REASON_VERTICAL_VETO


def _prepared_reason(status: str) -> str:
    return REASON_PREPARE_NEEDS_DATA if status == STATUS_NEEDS_DATA else REASON_PREPARE_NEEDS_CLARIFICATION


# --- procedencia de libro en el camino SIN GATE --------------------------------------
#
# QUE ES ESTO. El mismo indice de lectura que acompania el deck consolidado del paquete
# (``scm_agent/packages.py``, ver el comentario largo de ``_con_lecturas``) acompania
# tambien el deck de una corrida single-tool. No es una cita y no entra a ``citations``:
# un pasaje no tiene ``node_id``, el grafo L3 sigue siendo la unica fuente de citas.
#
# EN QUE SE DIFERENCIA DEL CAMINO DE PAQUETE, que es lo unico que importa para leer las
# decisiones de abajo: aquel corre al lado de ``citation_gate.filter_citations`` y lo
# arma un operador; este NO tiene ningun gate -- ``_ground`` llama a
# ``ground_citations`` derecho -- y es el que atienden la web, el MCP, la CLI y los
# eventos. Lo que salga mal aca sale para el cliente sin escala. Por eso el cableado es
# el mas conservador posible: no consulta si no hay quien renderice, no toca nada de lo
# que ya se decidio, y no puede dejar una corrida a medias.

#: Cuantos pasajes acompanan el deck de UNA corrida. Menos que los 5 del paquete a
#: proposito: aquel deck consolida hasta 35 analisis y este es uno solo, asi que la
#: seccion es un pie de pagina de procedencia y no un capitulo. Es un presupuesto de
#: RENDER, no un numero medido -- lo medido es el cupo de palabras clave de abajo.
_LECTURAS_POR_DECK = 3

#: Cuantas palabras clave entran a la unica consulta. El numero sale de la medicion
#: contra el indice vivo que esta escrita en ``scm_agent/packages.py``
#: (``_MAX_KEYWORDS_POR_PASO``) y no se vuelve a discutir aca: la busqueda es por VECTOR,
#: asi que la consulta es un centroide -- con 3 terminos canonicos servian 4 de 4
#: pasajes, con 12 sinonimos del mismo tema 1 de 4. Y ``intent_keywords`` es exactamente
#: una lista de sinonimos ordenada de mas a menos canonica ("abc-xyz", "abc xyz",
#: "abc analysis", ...), o sea el peor caso si se manda entera.
_MAX_KEYWORDS_LECTURA = 3

#: Segundos por request del conector (initialize y tool call cuentan por separado, ver
#: ``lectura._stdio_caller``). Acotado a proposito: esto es decoracion sobre un
#: entregable que YA paso QA, asi que un indice que no contesta tiene que degradar a
#: "sin lecturas" en segundos y dejar salir el resultado.
_TIMEOUT_LECTURA_S = 20.0

#: Tipos canónicos de perturbación que exigen recorrido completo de las 7 Leyes (Fase 2).
COUPLED_DECISION_KINDS: frozenset[str] = frozenset(VALID_INTENT_KINDS)

#: Claves de herramientas de ``build_default_registry()`` cuya decisión afecta Q/LT/DPO/MOQ/promo/budget.
COUPLED_DECISION_TOOLS: frozenset[str] = frozenset({
    "inventory_optimization",
    "sop",
    "sourcing",
    "supplier_management",
    "ddmrp",
    "odoo_replenishment",
    "shopify_replenishment",
    "channel_replenishment",
    "excel_replenishment",
    "newsvendor",
    "multi_echelon",
    "transportation",
    "fefo",
    "excess_obsolete",
    "markdown_liquidation",
    "drp",
    "hat_tension",
    "hat_settlement",
    "cross_impact",
    "pricing",
    "repricing",
    "launch_readiness",
})

_COUPLED_L3_KEYWORDS: dict[str, tuple[str, ...]] = {
    "negotiation": ("procurement", "sourcing", "supplier", "contract", "lead time"),
    "replenishment": ("safety stock", "reorder point", "inventory", "eoq"),
    "promo_markdown": ("pricing", "markdown", "demand", "promotion", "sop"),
    "lead_time_shock": ("lead time", "safety stock", "resilience", "disruption"),
    "cash_cut": ("working capital", "cash", "sop", "budget", "inventory"),
    "freight_consolidation": ("transportation", "queuing", "consolidation", "warehouse"),
}

_COUPLED_GATE_TOOL_KEY: dict[str, str] = {
    "negotiation": "sourcing",
    "replenishment": "inventory_optimization",
    "promo_markdown": "pricing",
    "lead_time_shock": "disruption_scan",
    "cash_cut": "financial_kpis",
    "freight_consolidation": "transportation",
}

_CITATIONS_POOL_LIMIT = 16
_CITATIONS_DISPLAY_LIMIT = 5


def _supports_citation_gate(kb: object) -> bool:
    return all(
        callable(getattr(kb, attr, None))
        for attr in ("ground_citations_detailed", "node_exists", "concept_distance")
    )


def _has_untrusted_ai_taint(params: object) -> bool:
    if contains_untrusted(params):
        return True
    stack: list[object] = [params]
    seen: set[int] = set()
    while stack:
        cur = stack.pop()
        if cur is None or isinstance(cur, (str, bytes, int, float, bool)):
            continue
        obj_id = id(cur)
        if obj_id in seen:
            continue
        seen.add(obj_id)
        prov = getattr(cur, "provenance", None)
        if prov is not None:
            level = getattr(prov, "level", None)
            level_name = str(getattr(level, "value", getattr(level, "name", level or ""))).strip().upper()
            if level_name in ("UNTRUSTED_AI", "EXTERNAL_HOSTILE"):
                return True
        if isinstance(cur, dict):
            stack.extend(cur.keys())
            stack.extend(cur.values())
        elif isinstance(cur, (list, tuple, set, frozenset)):
            stack.extend(cur)
    return False


def _default_closed_world_gate(registry: ToolRegistry) -> PreToolGate:
    """Build a closed-world PreToolGate covering every registered capability."""
    preconditions: list[ToolPrecondition] = []
    for tool in registry.list():
        is_write = bool(
            server_connection.connection_systems(tool)
            or server_connection.approval_write_sites(tool)
            or server_connection.store_write_sites(tool)
        )
        req_actions = frozenset({"read", "stage"}) if is_write else frozenset({"read"})
        preconditions.append(
            ToolPrecondition(
                tool_key=tool.key,
                required_actions=req_actions,
                max_replan_attempts=3,
                allows_untrusted_ai_args=False,
                allows_canary=False,
            )
        )
    return PreToolGate(preconditions, closed_world=True)


def _reseal_zdr_stream(events: list[dict], *, stream: str = "bounded-loop") -> tuple[dict, ...]:
    """Re-number and SHA-256 chain a merged list of event-envelope/1 dicts on one stream."""
    if not events:
        return ()
    raw_events = [
        {**{k: v for k, v in ev.items() if k not in ("contract", "seq", "prev_hash", "hash")}, "stream": stream}
        for ev in events
    ]
    sealed = sobre.sellar_flujo(raw_events)
    if sobre.verificar_cadena(sealed):
        raise RuntimeError("failed to seal merged event-envelope/1 stream")
    return tuple(sealed)


def _resolve_input_file_sha(input_file_sha256: str, data_path: str | None) -> str:
    if input_file_sha256 or not data_path:
        return input_file_sha256
    dp = Path(data_path)
    return hashlib.sha256(dp.read_bytes()).hexdigest() if dp.is_file() else ""


def _build_fail_closed_loop_result(
    *,
    tenant: str,
    reason: str,
    summary_text: str,
    file_sha: str,
) -> BoundedLoopResult:
    packet = HandoffPacket(
        title=f"Escalamiento fail-closed ({reason})",
        steps=[summary_text],
        artifact=f"tenant={tenant}; reason={reason}",
        data={"tenant": tenant, "reason": reason},
        risk_if_skipped="Ejecución con identidad de inquilino inválida o contexto inconsistente.",
    )
    outcome = as_handoff(
        summary=summary_text,
        packets=[packet],
        confidence=0.25,
        residuals=[
            Residual(
                description=summary_text,
                risk_if_skipped="Contaminación entre clientes o evasión de controles.",
            )
        ],
    )
    assert verify_guided(outcome) == []
    now_iso = sobre.a_utc(time.time())
    env_base: dict[str, Any] = {
        "producer": "kern",
        "stream": "bounded-loop",
        "event_id": f"loop:blocked:{reason}"[:128],
        "event_type": "loop.blocked.security",
        "kind": "alert",
        "actor": {"type": "system", "role": "bounded-loop", "seal": None},
        "objects": [{"type": "tenant", "id": str(tenant) or "unknown"}],
        "summary": summary_text[:280],
        "occurred_at": now_iso,
        "recorded_at": now_iso,
        "payload": {"reason": reason, "tenant_id": str(tenant)},
        "signature_ref": None,
    }
    if file_sha:
        env_base["attachments"] = [{"type": "source-export", "sha256": file_sha}]
    return BoundedLoopResult(
        stop_reason=STOP_FAIL_CLOSED_ESCALATION,
        ok=False,
        steps_executed=0,
        elapsed_ms=0,
        total_input_tokens=0,
        total_output_tokens=0,
        traces=(),
        final_output=None,
        staged_proposal=None,
        guided_outcome=outcome,
        envelopes=(sobre.sellar(env_base),),
    )


def _merge_column_aliases(base_aliases: Mapping[str, Any], canon: str, raw_hdr: str) -> dict[str, list[str]]:
    merged = dict(base_aliases)
    existing_list = [h for h in merged.get(canon, []) if h != raw_hdr]
    merged[canon] = [raw_hdr, *existing_list]
    return merged


def _apply_lesson_override(les: Any, lesson_overrides: dict[str, Any], existing_overrides: Mapping[str, Any]) -> None:
    if les.lesson_kind == LESSON_COLUMN_ROLE_MAPPING and "column_aliases" not in existing_overrides:
        merged_aliases: Mapping[str, Any] = dict(intake.ALIASES)
        for canon, raw_hdr in les.rule_payload.get("mapping", {}).items():
            merged_aliases = _merge_column_aliases(merged_aliases, canon, raw_hdr)
        lesson_overrides["column_aliases"] = merged_aliases
    elif les.lesson_kind == LESSON_DUPLICATE_COLUMN and "column_aliases" not in existing_overrides:
        role = str(les.rule_payload.get("target_role", ""))
        hdr = str(les.rule_payload.get("selected_header", ""))
        if role and hdr:
            base_aliases = lesson_overrides.get("column_aliases", intake.ALIASES)
            lesson_overrides["column_aliases"] = _merge_column_aliases(base_aliases, role, hdr)
    elif les.lesson_kind == LESSON_TIMEZONE_NORM and "timezone" not in existing_overrides:
        lesson_overrides["timezone"] = str(les.rule_payload["iana_timezone"])
    elif les.lesson_kind == LESSON_SHIFT_CUTOFF and "shift_cutoff_hhmm" not in existing_overrides:
        lesson_overrides["shift_cutoff_hhmm"] = str(les.rule_payload["cutoff_hhmm"])


def _lesson_overrides_from_verified(
    verified_lessons: tuple[Any, ...],
    existing_overrides: Mapping[str, Any],
) -> dict[str, Any]:
    lesson_overrides: dict[str, Any] = {}
    for les in verified_lessons:
        _apply_lesson_override(les, lesson_overrides, existing_overrides)
    return lesson_overrides


def _load_verified_lesson_context(
    *,
    lesson_store: ClientLessonStore | None,
    tenant: str,
    schema_fingerprint: str | None,
    overrides: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any], tuple[Any, ...]]:
    if lesson_store is None:
        return [], {}, ()
    clean_tenant = normalize_tenant_id(tenant)
    if not schema_fingerprint:
        return [], {}, ()
    lookup = lesson_store.fetch_active_lessons(
        clean_tenant,
        schema_fingerprint=schema_fingerprint,
        limit=5,
    )
    verified = lookup.active_verified
    return (
        list(lookup.envelopes),
        _lesson_overrides_from_verified(verified, overrides),
        verified,
    )


def _build_bounded_exec_ctx(
    *,
    execution_context: ExecutionContext | None,
    capability: Capability,
    merged_overrides: Mapping[str, Any],
    data_path: str | None,
    brief: str,
) -> ExecutionContext:
    base_inputs: dict[str, Any] = dict(merged_overrides)
    if data_path:
        base_inputs.setdefault("data_path", data_path)
    if brief and brief.strip():
        base_inputs.setdefault("brief", brief)
    if execution_context is None:
        return ExecutionContext(
            tenant=capability.tenant,
            capability=capability,
            available_inputs=base_inputs,
        )
    return replace(
        execution_context,
        capability=execution_context.capability or capability,
        available_inputs={**base_inputs, **execution_context.available_inputs},
    )


def _build_bounded_context_snapshot(
    *,
    brief: str,
    data_path: str | None,
    merged_overrides: Mapping[str, Any],
    verified_lessons: tuple[Any, ...],
) -> str:
    return json.dumps(
        {
            "brief": brief,
            "has_data_path": bool(data_path),
            "override_keys": sorted(merged_overrides.keys()),
            "verified_lessons": [
                {"lesson_id": les.lesson_id, "kind": les.lesson_kind, "rule": dict(les.rule_payload)}
                for les in verified_lessons
            ],
        },
        ensure_ascii=False,
        sort_keys=True,
    )


def _observation_from_run_result(res: JobResult) -> Observation:
    rep = res.report
    delta_e6 = getattr(rep, "conservation_delta_e6", 0)
    if not isinstance(delta_e6, int) or isinstance(delta_e6, bool):
        delta_e6 = 0
    violated = tuple(getattr(rep, "violated_laws", ()) or ())
    missing = tuple(res.clarifications) if res.status in (STATUS_NEEDS_DATA, STATUS_NEEDS_CLARIFICATION) else ()
    ok_flag = res.status == STATUS_OK and not res.qa_issues and delta_e6 == 0 and not violated
    return Observation(
        ok=ok_flag,
        error_code="" if ok_flag else (res.reason_code or res.status),
        missing_columns=missing,
        qa_issues=tuple(res.qa_issues),
        violated_laws=violated,
        output=res,
        numeric_conservation_ok=True,
        conservation_delta_e6=delta_e6,
        summary=res.summary,
    )


def _make_bounded_planner(
    *,
    orchestrator: Orchestrator,
    brief: str,
    job_type: str | None,
    merged_overrides: Mapping[str, Any],
    verified_lessons: tuple[Any, ...],
    context_snapshot: str,
    risk_tier: str,
    rollback_plan: Mapping[str, Any] | None,
    file_sha: str,
) -> Callable[[int, tuple[Any, ...], ExecutionContext], PlanStep | None]:
    def _default_planner(_step_idx: int, _traces: tuple[Any, ...], _ctx: ExecutionContext) -> PlanStep | None:
        intent = classify(brief, orchestrator.registry, orchestrator.provider, job_type_override=job_type)
        if intent.job_type is None:
            return None
        ctx_tier = (
            CONTEXT_TIER_C0
            if (verified_lessons or isinstance(orchestrator.provider, RulesFallback))
            else CONTEXT_TIER_C1
        )
        return PlanStep(
            tool_key=intent.job_type,
            args={**merged_overrides, **intent.params},
            risk_tier=risk_tier,
            context_tier=ctx_tier,
            context_chars=len(context_snapshot),
            input_tokens=0 if ctx_tier == CONTEXT_TIER_C0 else min(500, max(1, len(context_snapshot) // 4)),
            output_tokens=0 if ctx_tier == CONTEXT_TIER_C0 else 120,
            rollback_plan=rollback_plan,
            input_file_sha256=file_sha,
        )

    return _default_planner


def _make_bounded_actor(
    *,
    orchestrator: Orchestrator,
    brief: str,
    data_path: str | None,
    merged_overrides: Mapping[str, Any],
    client: str,
    strict_params: bool,
    out_dir: str | Path,
    surface: str,
    server_connections: bool,
    server_writes: bool,
) -> Callable[[PlanStep, ExecutionContext], Observation]:
    def _default_actor(step: PlanStep, ctx: ExecutionContext) -> Observation:
        res = orchestrator.run(
            brief,
            data_path=data_path,
            overrides={**merged_overrides, **dict(step.args)},
            job_type=step.tool_key,
            client=client,
            strict_params=strict_params,
            out_dir=out_dir,
            surface=surface,
            server_connections=server_connections,
            server_writes=server_writes,
            capability=ctx.capability,
            execution_context=ctx,
        )
        return _observation_from_run_result(res)

    return _default_actor


class Orchestrator:
    def __init__(
        self,
        registry: ToolRegistry | None = None,
        provider: LLMProvider | None = None,
        knowledge: KnowledgeBase | None = None,
        persona: str = "",
        clients_root: Path | str | None = client_profile.DEFAULT_CLIENTS_ROOT,
        lang: str | None = None,
        gate_citations: bool = True,
        enable_narrative_critic: bool = True,
        pre_tool_gate: PreToolGate | None = None,
        lesson_store: ClientLessonStore | None = None,
    ) -> None:
        self.registry = registry if registry is not None else build_default_registry()
        self.provider = provider if provider is not None else get_provider()
        # L3 domain knowledge. Loads the books graph (committed) + code graph
        # (gitignored). Absent graphs degrade gracefully to no citations.
        self.knowledge = knowledge if knowledge is not None else KnowledgeBase()
        # The operating mode's voice for client-facing narration. Empty => the
        # narrative prompt is unchanged (the deterministic output never depends on it).
        self.persona = persona
        # Where durable per-client parameter profiles live (see src/client_profile.py).
        # None disables profile lookup entirely — the right setting for multi-tenant
        # surfaces (webapp/MCP) where `client` is a caller-supplied display label, not
        # an authenticated identity: honoring it would let one tenant pull another's
        # real cost parameters just by naming them.
        self.clients_root = None if clients_root is None else Path(clients_root)
        # Target language for the LLM narrative rewrite below (src/i18n.py's
        # static labels cover the deterministic path; this is the LLM path).
        # None (default) omits the language clause entirely - preserves this
        # class's exact pre-E4 prompt wording for its existing production
        # callers (webapp/app.py, webapp/mcp_server.py, examples/run_agent.py),
        # none of which have a way to opt into a language yet.
        self.lang = lang
        self.gate_citations = gate_citations
        self.enable_narrative_critic = enable_narrative_critic
        self.pre_tool_gate = pre_tool_gate
        self.lesson_store = lesson_store

    def run(
        self,
        brief: str,
        *,
        data_path: str | None = None,
        overrides: dict | None = None,
        job_type: str | None = None,
        client: str = "Client",
        strict_params: bool = False,
        out_dir: str | Path = "deliverables/agent",
        surface: str = surface_policy.SURFACE_LOCAL,
        server_connections: bool = True,
        server_writes: bool = True,
        capability: Capability | None = None,
        execution_context: ExecutionContext | None = None,
    ) -> JobResult:
        # `server_connections=False` es una entrada publica SIN clave de API (P-15,
        # `scm_agent/server_connection.py`): ahi una herramienta que abre la conexion del
        # servidor no corre. Por omision True: la CLI y los paquetes corren donde vive esa
        # conexion, y la web es la que sabe si el llamador se identifico.
        #
        # `server_writes=False`, la misma entrada (P-16, `src/caller_context.py`): la
        # herramienta corre, pero una escritura que dejaria una aprobacion persistente en el
        # servidor (la de un sitio en `config/sites/`) se niega, y la corrida lo dice.
        #
        # Antes de todo lo demas: una clave que la superficie no acepta no llega ni al
        # clasificador ni al perfil ni al tool (ver scm_agent/surface.py). Lo descartado
        # se nombra al final, en la frontera unica, para que viaje en todas las salidas.
        overrides, blocked = surface_policy.split_params(overrides, surface)
        request = JobRequest(brief=brief, data_path=data_path, job_type=job_type,
                             params=overrides, client=client, strict_params=strict_params)
        # Lo que el contrato del tool no reconoce (ver _by_contract) y la herramienta elegida;
        # se llena dentro de _run y se nombra aca, en la frontera unica, para toda salida.
        corrida = _Corrida()
        started = time.monotonic()
        try:
            with _como_llamador(server_writes):
                result = self._run(
                    request, Path(out_dir), surface=surface, corrida=corrida,
                    server_connections=server_connections,
                    capability=capability,
                    execution_context=execution_context,
                )
        except caller_context.AnonymousWriteRefused as negativa:
            result = _negativa_de_escritura(negativa, corrida)
        except Exception:  # never crash the caller — surface as error status
            logger.error("orchestrator.run failed", exc_info=True)
            result = JobResult(status=STATUS_ERROR, tool=None, confidence=0.0,
                               deliverables={}, summary="An internal error occurred.",
                               reason_code=REASON_INTERNAL_ERROR)
        # Counted here, at the single boundary every path already funnels through,
        # so a new capability is measured without touching this file. Volatile and
        # per-process by design (see scm_agent/metrics.py); it can never raise.
        metrics.record_run(result.tool, result.status, (time.monotonic() - started) * 1000.0)
        # Single boundary: every result leaves with a protected, executable path. A tool may
        # supply its own ranked-options outcome on success (set in _run); otherwise derive the
        # protected fallback. Either way, no result is a dead end.
        return replace(
            result,
            guided=result.guided or to_guided_outcome(result),
            ignored_params=sorted({*blocked, *corrida.ignored, *result.ignored_params}),
        )

    def _run(
        self, request: JobRequest, out_dir: Path, *, surface: str = surface_policy.SURFACE_LOCAL,
        corrida: _Corrida, server_connections: bool = True,
        capability: Capability | None = None,
        execution_context: ExecutionContext | None = None,
    ) -> JobResult:
        intent = classify(request.brief, self.registry, self.provider, job_type_override=request.job_type)
        if intent.job_type is None:
            return JobResult(
                status=STATUS_NEEDS_CLARIFICATION, tool=None, confidence=intent.confidence,
                deliverables={}, summary="Ambiguous request — pick a capability.",
                clarifications=intent.candidates, reason_code=_intent_reason(request.job_type),
            )

        tool = self.registry.get(intent.job_type)
        corrida.tool, corrida.confianza = tool.key, intent.confidence
        request = self._by_contract(tool, request, surface, corrida.ignored)
        params = {**intent.params, **request.params}
        # Client profile fills param gaps only — it never overrides an explicit
        # params/override value (merge_params puts the profile first, params last).
        profile = None
        if self.clients_root is not None:
            try:
                slug = client_profile.slugify_client_id(request.client)
            except ValueError:
                slug = None  # unslugifiable label (punctuation-only, non-Latin) => no profile;
                # the label stays what it always was — display copy on the deliverable.
            if slug is not None:
                try:
                    profile = client_profile.load_profile(slug, root=self.clients_root)
                except ValueError as exc:
                    # A corrupt profile.json must fail loudly and actionably: it is
                    # hand-answered, non-regenerable data, and silently falling back to
                    # generic defaults would give this client wrong numbers.
                    return JobResult(
                        status=STATUS_ERROR, tool=tool.key, confidence=intent.confidence,
                        deliverables={}, summary=str(exc),
                        clarifications=[
                            f"fix or delete clients/{slug}/profile.json, or rewrite it with "
                            "client_profile.upsert_profile(...)",
                        ],
                        reason_code=REASON_CORRUPT_CLIENT_PROFILE,
                    )
        vertical = None
        if profile is not None and profile.vertical:
            try:
                vertical = vertical_profile.load_vertical_profile(profile.vertical)
            except (vertical_profile.VerticalNotConfiguredError, ValueError) as exc:
                # Same rule as the corrupt-profile branch above, for the same
                # reason: this client DECLARED an industry, and the engine's
                # generic defaults (0.95 service level, 0.25 holding rate) are
                # exactly what that industry's pack exists to correct. Falling
                # back would hand them textbook numbers with a confident face.
                # A client with no declared vertical is untouched — the layer is
                # simply absent, which is how this stays behaviour-neutral for
                # every profile written before the field existed.
                return JobResult(
                    status=STATUS_ERROR, tool=tool.key, confidence=intent.confidence,
                    deliverables={}, summary=str(exc),
                    clarifications=[
                        f"add config/verticals/{profile.vertical}.yaml, or clear the "
                        f"'vertical' field on clients/{profile.client_id}/profile.json",
                    ],
                    reason_code=REASON_INVALID_VERTICAL_PROFILE,
                )
        veto = self._veto(tool, vertical, server_connections)
        if veto is not None:
            # No corre, y dice por que. El caso que obliga a esto es alimentos:
            # inventory_optimization y multi_echelon dimensionan buffer sin
            # ninguna nocion de vida util, asi que sobre un catalogo perecible
            # "sube el buffer" convierte capital en merma. El motor SI sabe de
            # vida util (src/lots/expiry.py, jobs/fefo_job.py) pero lo sabe en
            # otra capacidad, desde una columna que estas dos no leen -- no es un
            # parametro que falte, es un calculo que no aplica.
            #
            # Sin pasar por strict_params a proposito: ese interruptor es correcto
            # para "te falto un numero" y equivocado para "este calculo es
            # invalido sobre tu catalogo". Un veto opcional no es un veto.
            return JobResult(
                status=STATUS_NEEDS_CLARIFICATION, tool=tool.key,
                confidence=intent.confidence, deliverables={},
                summary=veto.reason.strip(),
                clarifications=[c for c in (veto.instead.strip(),) if c],
                reason_code=_veto_reason(tool, server_connections),
            )
        params = client_profile.merge_params(params, profile, vertical)
        if vertical is not None and vertical.aliases:
            # DESPUES de merge_params a proposito. Esta es una tabla que ESTE
            # proceso resolvio del rubro declarado por el cliente, no una perilla
            # que el llamador ajusta, asi que un params["column_aliases"] que
            # llegue por /api/jobs (JSON crudo) no puede ganarle: merge_params
            # pone los params del llamador ultimos, y por lo tanto mas altos.
            params = {**params, "column_aliases": vertical.merged_aliases(intake.ALIASES)}
        # prepare() must see the same merged params run() will: several tools bake
        # params into their payload at prepare time (multi_echelon service_level,
        # simulation order_cost, inventory lead_time_days).
        request = replace(request, params=params)

        if tool.requires_data and not request.data_path:
            return JobResult(
                status=STATUS_NEEDS_DATA, tool=tool.key, confidence=intent.confidence,
                deliverables={}, summary=f"{tool.title} needs a data file.",
                clarifications=[f"provide a data file for {tool.title}"],
                reason_code=REASON_MISSING_DATA_FILE,
            )

        if request.strict_params and tool.required_client_params:
            missing = [key for key in tool.required_client_params if key not in params]
            if missing:
                return JobResult(
                    status=STATUS_NEEDS_CLARIFICATION, tool=tool.key, confidence=intent.confidence,
                    deliverables={}, summary=f"{tool.title} needs client-specific parameters before it can run.",
                    clarifications=[
                        f"missing '{key}' for client '{request.client}' — provide it once; "
                        "it will be remembered for every future run" for key in missing
                    ],
                    reason_code=REASON_MISSING_CLIENT_PARAMS,
                )

        prepared, early_result = self._prepare_with_gate(
            tool,
            request,
            params,
            intent.confidence,
            capability=capability,
            execution_context=execution_context,
        )
        if early_result is not None:
            return early_result

        produced = tool.run(prepared.payload, params)
        issues = tool.qa(produced.report)
        if issues:
            return JobResult(
                status=STATUS_QA_FAILED, tool=tool.key, confidence=intent.confidence,
                deliverables={}, summary=f"{tool.title}: QA failed; no deliverables written.",
                qa_issues=issues, reason_code=REASON_QA_FAILED,
            )

        # Ground first: the premium deck weaves the L3 citations in, so they must
        # be resolved before the deliver path runs.
        citations = self._ground(tool, request.brief)
        # Las lecturas, aca y no despues: es el ultimo punto de la corrida con CERO
        # archivos escritos, y de esta llamada hay excepciones que salen a proposito
        # (Ctrl-C). Ver `_lecturas`.
        readings = self._lecturas(tool)
        # Compute the ranked options once: they become JobResult.guided AND the deck's
        # action menu, so the sellable artifact carries the same choices the agent returns.
        guided = tool.options(produced.report) if tool.options else None
        deck_options = list(guided.options) if guided is not None else []
        written = tool.deliver(produced.report, out_dir / tool.key, request.client)
        if tool.deck is not None:
            # Mismo patron que `deck_lang` en `packages.py`: el kwarg SOLO viaja cuando
            # hay algo que mandar, asi que un deck que no lo espera recibe exactamente la
            # llamada que recibia antes de que este campo existiera.
            deck_readings = {"readings": readings} if readings else {}
            deck_files = tool.deck(
                produced.report, out_dir / tool.key, request.client, citations,
                intent.confidence, deck_options, **deck_readings,
            )
            written.update({f"deck_{name}": path for name, path in deck_files.items()})
        # `readings` NO viaja al narrador, y es una decision: ver `_lecturas`.
        summary = self._narrative(produced.summary, tool.title, citations)
        return JobResult(
            status=STATUS_OK, tool=tool.key, confidence=intent.confidence,
            deliverables={name: str(path) for name, path in written.items()}, summary=summary,
            citations=citations, kb_warnings=self.knowledge.warnings(),
            guided=guided, report=produced.report, reason_code=REASON_OK,
        )

    @staticmethod
    def _build_gate_context(
        request: JobRequest,
        avail: dict,
        capability: Capability | None,
        execution_context: ExecutionContext | None,
    ) -> ExecutionContext:
        if execution_context is not None:
            gate_cap = execution_context.capability if execution_context.capability is not None else capability
            return replace(
                execution_context,
                capability=gate_cap,
                available_inputs={**avail, **execution_context.available_inputs},
            )
        effective_cap = capability if capability is not None else Capability(tenant="default", actions=frozenset())
        return ExecutionContext(
            tenant=effective_cap.tenant,
            capability=effective_cap,
            available_inputs=avail,
        )

    def _enforce_pre_tool_gate(
        self,
        tool: Tool,
        request: JobRequest,
        params: dict,
        confidence: float,
        *,
        capability: Capability | None = None,
        execution_context: ExecutionContext | None = None,
    ) -> JobResult | None:
        if self.pre_tool_gate is None:
            return None
        avail = dict(params)
        if request.data_path:
            avail.setdefault("data_path", request.data_path)
        if request.brief and request.brief.strip():
            avail.setdefault("brief", request.brief)
        gate_ctx = self._build_gate_context(request, avail, capability, execution_context)
        decision = self.pre_tool_gate.evaluate(
            tool.key,
            gate_ctx,
            args=avail,
            has_untrusted_ai_taint=_has_untrusted_ai_taint(params),
        )
        if decision.verdict == GateVerdict.WAITING:
            clarifications = list(
                dict.fromkeys(
                    x for x in (decision.recovery_hint, *decision.missing_inputs, *decision.missing_states) if x
                )
            )
            return JobResult(
                status=STATUS_NEEDS_CLARIFICATION,
                tool=tool.key,
                confidence=confidence,
                deliverables={},
                summary=f"{tool.title}: waiting on preconditions ({decision.reason_code}).",
                clarifications=clarifications or [decision.reason_code],
                reason_code="pretool_waiting",
            )
        if decision.verdict == GateVerdict.FORBIDDEN:
            return JobResult(
                status=STATUS_ERROR,
                tool=tool.key,
                confidence=confidence,
                deliverables={},
                summary=f"{tool.title}: blocked by pre-tool gate ({decision.reason_code}).",
                clarifications=[decision.recovery_hint] if decision.recovery_hint else [],
                reason_code="pretool_forbidden",
            )
        return None

    def _prepare_with_gate(
        self,
        tool: Tool,
        request: JobRequest,
        params: dict,
        confidence: float,
        *,
        capability: Capability | None = None,
        execution_context: ExecutionContext | None = None,
    ) -> tuple[object, JobResult | None]:
        blocked = self._enforce_pre_tool_gate(
            tool,
            request,
            params,
            confidence,
            capability=capability,
            execution_context=execution_context,
        )
        if blocked is not None:
            return None, blocked
        prepared = tool.prepare(request, self.provider)
        if prepared.status != STATUS_OK:
            return None, JobResult(
                status=prepared.status, tool=tool.key, confidence=confidence,
                deliverables={}, summary=f"{tool.title}: {prepared.status}.",
                clarifications=prepared.messages, reason_code=_prepared_reason(prepared.status),
            )
        return prepared, None

    @staticmethod
    def _veto(tool: Tool, vertical, server_connections: bool):
        """Lo que no corre aca, con su motivo y su alternativa (``reason`` / ``instead``).

        Dos causas con la misma respuesta: sin clave de API, una herramienta que abre la
        conexion del servidor (P-15, ``scm_agent/server_connection.py``), y lo que el rubro
        del cliente prohibe sobre su catalogo (``src/vertical_profile.py``). La primera va
        primero: no depende de quien sea el cliente.
        """
        if not server_connections:
            negativa = server_connection.refusal(tool)
            if negativa is not None:
                return negativa
        return vertical.forbids(tool.key) if vertical is not None else None

    @staticmethod
    def _by_contract(tool: Tool, request: JobRequest, surface: str, ignored: list[str] | None) -> JobRequest:
        """El contrato de parametros del tool (``scm_agent/surface.py::apply_contract``)
        sobre lo que mando el llamador, antes de mezclar el perfil del cliente."""
        params, fuera = surface_policy.apply_contract(tool.param_specs, request.params, surface)
        if ignored is not None:
            ignored.extend(fuera)
        return replace(request, params=params)

    def _ground(self, tool: Tool, brief: str = "") -> list[str]:
        """Cite domain knowledge for the tool's topic, bridged to the implementing code.

        Uses tool keywords, the client brief, and method-advice hits from the L3
        graph. When ``self.gate_citations`` is True and the knowledge backend supports
        detailed node/distance resolution, gates candidates through
        ``citation_gate.filter_citations`` while preserving code-graph bridge suffixes.
        """
        if self.gate_citations and _supports_citation_gate(self.knowledge):
            candidates = self.knowledge.ground_citations_detailed(
                tool.intent_keywords, brief, limit=_CITATIONS_POOL_LIMIT
            )
            return list(
                citation_gate.filter_citations(self.knowledge, tool.key, candidates).kept[:_CITATIONS_DISPLAY_LIMIT]
            )
        return self.knowledge.ground_citations(tool.intent_keywords, brief, limit=_CITATIONS_DISPLAY_LIMIT)

    def _lecturas(self, tool: Tool) -> tuple[Reading, ...]:
        """Pasajes de libro para el deck de ESTA corrida, o vacio. Nunca levanta.

        SOLO SI HAY QUIEN LOS RENDERICE. Se le pregunta al deck (ver
        ``packages.deck_accepts_readings``) antes de consultar nada, porque la consulta
        no es gratis: levanta y baja el servidor de lectura entero -- 16,8 s con el
        indice frio, ~1,6 GB de RSS. Los 53 decks registrados hoy contestan que si
        (``tests/test_tools_threads_readings_to_decks.py`` lo mantiene asi), asi que la
        pregunta ya no apaga esta rama; la sigue apagando para un tool sin deck, y volveria
        a apagar un tool cuyo deck naciera con la firma vieja. En produccion igual no se
        paga nada: sin ``KERN_LECTURA_PYTHON``, ``read_passages`` contesta
        ``available=False`` sin levantar ningun proceso y el entregable sale byte a byte
        como antes de este cableado.

        UNA SOLA CONSULTA POR CORRIDA, que es todo lo que hace falta: una corrida
        single-tool produce un solo deck. Con las palabras canonicas del tool -- las
        mismas que usa :meth:`_ground` -- pero capadas a :data:`_MAX_KEYWORDS_LECTURA`,
        porque ``intent_keywords`` es una lista de SINONIMOS y mandarla entera es el peor
        caso medido de una busqueda por vector (ver la constante).

        DONDE VA, Y POR QUE ACA. Se llama antes de ``tool.deliver``, con cero archivos
        escritos todavia. El camino de paquete pone su consulta al final, justo antes de
        escribir el deck consolidado, y ahi eso es correcto porque el paquete escribe
        todo junto; aca los archivos los escriben ``deliver`` y ``deck``, asi que la
        UNICA ventana sin archivos puestos es esta. Importa porque la guarda de abajo
        re-lanza ``KeyboardInterrupt``/``SystemExit`` a proposito: hay excepciones que SI
        salen de este metodo, y si salieran despues de escribir dejarian la carpeta del
        cliente a medias y ningun ``JobResult`` devuelto. Y no puede ir mas arriba: corre
        despues de ``tool.qa()``, de modo que una lectura jamas decide si hay entregable.

        LA GUARDA. ``read_passages`` promete no levantar, pero su guarda es
        ``except Exception`` y anyio levanta ``BaseExceptionGroup``, que esa clausula NO
        ve (mismo caso que ``packages._con_lecturas``). El invariante lo sostiene este
        lado, no la promesa del otro repo.

        LO QUE NO HACE, y es deliberado: no toca ``citations`` -- un pasaje no tiene
        ``node_id`` y este camino no pasa por ``filter_citations``, asi que si se colara
        al pool no habria nada rio abajo que lo sacara -- y NO entra al prompt del
        modelo. Esto ultimo no es un olvido y no hay que "arreglarlo":
        ``narrative_rewrite`` concatena crudo lo que se le pasa, asi que un pasaje que
        vuelve de otro proceso seria texto ajeno inyectado en el prompt del unico camino
        sin gate; el resumen dejaria de ser identico con y sin indice (la inercia que
        este cableado entero defiende); y un pasaje vale por su procedencia -- libro y
        pagina fisica --, que parafraseada adentro de una frase se pierde y queda como
        afirmacion nuestra. Su lugar es la seccion de lecturas del deck, con el libro y
        la pagina al lado. Lo fija ``tests/test_orchestrator_lecturas.py``.
        """
        if not deck_accepts_readings(tool.deck):
            return ()
        keywords = [
            p for p in (str(k).strip() for k in (tool.intent_keywords or ())) if p
        ][:_MAX_KEYWORDS_LECTURA]
        if not keywords:
            return ()
        try:
            lecturas = lectura.read_passages(
                keywords, k=_LECTURAS_POR_DECK, timeout_s=_TIMEOUT_LECTURA_S
            )
        except (KeyboardInterrupt, SystemExit):
            raise
        except BaseException:  # noqa: BLE001 - ver "LA GUARDA" arriba
            logger.warning("lectura: el indice fallo; el entregable sale sin lecturas",
                           exc_info=True)
            return ()
        if not lecturas.available:
            return ()
        # El tope de CANTIDAD lo pone Kern, no el otro repo: `k` viaja como pedido y
        # nadie garantiza que se respete. Mismo argumento que el tope de extracto (320) y
        # el del slug -- es texto ajeno y el render no aplica ningun tope propio.
        return tuple(lecturas.readings[:_LECTURAS_POR_DECK])

    def _narrative(self, base_summary: str, tool_title: str, citations: list[str] | None = None) -> str:
        """Optional LLM polish, grounded in the L3 citations when present, in
        ``self.lang``.

        The returned summary is untrusted display text (it echoes the brief and any
        LLM output); escape it at the render site if it is ever shown as HTML.

        Post-checked by ``narrative_critic.review_narrative``: the rewrite only
        ships if every figure of ``base_summary`` survived it, otherwise the
        deterministic summary does. ``narrative_rewrite`` asks the model to
        "Keep every number" and verifies nothing, and it lives in the pinned
        external ``nosilo_core``, so the check belongs here -- see
        scm_agent/narrative_critic.py for the full rationale and the severity
        model (a filter, not a QA veto).
        """
        rewritten = narrative_rewrite(
            self.provider, base_summary, tool_title,
            lang=self.lang, citations=citations, persona=self.persona,
        )
        if not self.enable_narrative_critic:
            return rewritten
        return review_narrative(base_summary, rewritten, label=tool_title).summary

    @staticmethod
    def is_coupled_decision(kind_or_tool: str | PerturbationIntent | Tool) -> bool:
        """Return True if ``kind_or_tool`` names a coupled decision requiring the 7-law DAG."""
        if isinstance(kind_or_tool, PerturbationIntent):
            return kind_or_tool.kind in COUPLED_DECISION_KINDS
        if isinstance(kind_or_tool, Tool):
            key = kind_or_tool.key.strip().lower()
        elif isinstance(kind_or_tool, str):
            key = kind_or_tool.strip().lower()
        else:
            return False
        return key in COUPLED_DECISION_KINDS or key in COUPLED_DECISION_TOOLS

    def ontology_brief(self, topic: str) -> OntologyContext:
        """Return formal SCM ontology context (trade-offs, assumptions, NARVI chasm) for a tool key or topic."""
        try:
            tool = self.registry.get(topic)
            keywords: tuple[str, ...] = tool.intent_keywords
        except (KeyError, AttributeError):
            keywords = ()
        return self.knowledge.ontology_context(keywords, topic)

    def run_coupled(
        self,
        state: CanonicalWorldState,
        intent: PerturbationIntent,
        *,
        now: float | None = None,
        include_l3_citations: bool = False,
    ) -> CoupledDecisionDossier:
        """Execute a coupled decision through ``OperationalConstraintDAG`` (0 LLM in numbers).

        When ``include_l3_citations=True``, attaches L3 bibliographic citations from
        ``self.knowledge`` strictly post-calculation under ``law_context["l3_citations"]``
        and formal SCM ontology context under ``law_context["scm_ontology"]``
        without modifying any verdict, metric, ``pr1_paths``, ``guided_outcome``,
        ``conservation_delta_e6``, or ``sha256_inputs``.
        """
        dossier = OperationalConstraintDAG().evaluate_intent(state, intent, now=now)
        if not include_l3_citations:
            return dossier

        keywords = _COUPLED_L3_KEYWORDS.get(intent.kind, (intent.kind, "supply chain"))
        brief = f"{intent.kind} {' '.join(dossier.violated_laws)}".strip()
        try:
            if self.gate_citations and _supports_citation_gate(self.knowledge):
                candidates = self.knowledge.ground_citations_detailed(
                    keywords, brief, limit=_CITATIONS_POOL_LIMIT
                )
                gate_tool_key = _COUPLED_GATE_TOOL_KEY.get(intent.kind, intent.kind)
                citations = citation_gate.filter_citations(
                    self.knowledge, gate_tool_key, candidates
                ).kept[:_CITATIONS_DISPLAY_LIMIT]
            else:
                citations = tuple(self.knowledge.ground_citations(keywords, brief, limit=_CITATIONS_DISPLAY_LIMIT))
        except Exception:  # L3 provenance is strictly post-calculation and non-blocking
            logger.warning(
                "run_coupled: L3 citation grounding failed; returning dossier without citations",
                exc_info=True,
            )
            citations = ()

        enriched_context = dict(dossier.law_context)
        enriched_context["l3_citations"] = citations
        try:
            ont_ctx = self.knowledge.ontology_context(keywords, brief, limit=4)
            enriched_context["scm_ontology"] = ont_ctx.to_dict()
        except Exception:  # formal ontology enrichment is strictly post-calculation and non-blocking
            logger.warning(
                "run_coupled: SCM ontology enrichment failed; continuing without scm_ontology",
                exc_info=True,
            )
        return replace(dossier, law_context=enriched_context)

    def diagnose_sku_dossier(self, dossier: SkuDossier) -> SkuOntologyOverlay:
        """Overlay formal SCM x NARVI deductions onto a governed ``SkuDossier``."""
        return analyze_sku_dossier(dossier, ontology=self.knowledge._ontology)

    def run_bounded(
        self,
        brief: str,
        *,
        capability: Capability,
        data_path: str | None = None,
        overrides: dict | None = None,
        job_type: str | None = None,
        client: str = "Client",
        strict_params: bool = False,
        out_dir: str | Path = "deliverables/agent",
        surface: str = surface_policy.SURFACE_LOCAL,
        server_connections: bool = True,
        server_writes: bool = True,
        execution_context: ExecutionContext | None = None,
        budget: LoopBudget | None = None,
        schema_fingerprint: str | None = None,
        input_file_sha256: str = "",
        risk_tier: str = TIER_READ,
        rollback_plan: dict | None = None,
        seal_key: bytes | None = None,
        planner: Callable[[int, tuple, ExecutionContext], PlanStep | None] | None = None,
        verifier: Callable[[PlanStep, Observation], Observation] | None = None,
    ) -> BoundedLoopResult:
        """Execute an agent job inside the fail-closed Plan->Act->Observe->Update->Verify->Stop loop."""
        gate = self.pre_tool_gate if self.pre_tool_gate is not None else _default_closed_world_gate(self.registry)
        if not gate.closed_world:
            raise ValueError("Orchestrator.run_bounded requires PreToolGate(closed_world=True)")

        file_sha = _resolve_input_file_sha(input_file_sha256, data_path)
        if execution_context is not None and execution_context.tenant != capability.tenant:
            return _build_fail_closed_loop_result(
                tenant=capability.tenant,
                reason="tenant_mismatch",
                summary_text=(
                    f"Tenant mismatch between execution_context ({execution_context.tenant!r}) "
                    f"and capability ({capability.tenant!r})."
                ),
                file_sha=file_sha,
            )

        raw_overrides = dict(overrides or {})
        try:
            lesson_envelopes, lesson_overrides, verified_lessons = _load_verified_lesson_context(
                lesson_store=self.lesson_store,
                tenant=capability.tenant,
                schema_fingerprint=schema_fingerprint,
                overrides=raw_overrides,
            )
        except LessonError as exc:
            return _build_fail_closed_loop_result(
                tenant=capability.tenant,
                reason=exc.code,
                summary_text=exc.detail,
                file_sha=file_sha,
            )

        merged_overrides = {**lesson_overrides, **raw_overrides}
        exec_ctx = _build_bounded_exec_ctx(
            execution_context=execution_context,
            capability=capability,
            merged_overrides=merged_overrides,
            data_path=data_path,
            brief=brief,
        )
        context_snapshot = _build_bounded_context_snapshot(
            brief=brief,
            data_path=data_path,
            merged_overrides=merged_overrides,
            verified_lessons=verified_lessons,
        )
        eff_planner = (
            planner
            if planner is not None
            else _make_bounded_planner(
                orchestrator=self,
                brief=brief,
                job_type=job_type,
                merged_overrides=merged_overrides,
                verified_lessons=verified_lessons,
                context_snapshot=context_snapshot,
                risk_tier=risk_tier,
                rollback_plan=rollback_plan,
                file_sha=file_sha,
            )
        )
        eff_actor = _make_bounded_actor(
            orchestrator=self,
            brief=brief,
            data_path=data_path,
            merged_overrides=merged_overrides,
            client=client,
            strict_params=strict_params,
            out_dir=out_dir,
            surface=surface,
            server_connections=server_connections,
            server_writes=server_writes,
        )
        controller = BoundedLoopController(
            gate,
            budget=budget if budget is not None else LoopBudget(),
            producer="kern",
            seal_key=seal_key,
        )
        loop_res = controller.run(
            exec_ctx=exec_ctx,
            planner=eff_planner,
            actor=eff_actor,
            verifier=verifier,
            actor_credential=client if client != "Client" else None,
        )
        if lesson_envelopes:
            merged_envelopes = _reseal_zdr_stream([*lesson_envelopes, *loop_res.envelopes], stream="bounded-loop")
            return replace(loop_res, envelopes=merged_envelopes)
        return loop_res
