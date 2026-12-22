"""Request/result DTOs for the orchestrator."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .state_machine import StateMachineSpec, StateSnapshot

if TYPE_CHECKING:
    from .guided import GuidedOutcome

STATUS_OK = "ok"
STATUS_NEEDS_CLARIFICATION = "needs_clarification"
STATUS_NEEDS_DATA = "needs_data"
STATUS_QA_FAILED = "qa_failed"
STATUS_ERROR = "error"

STATE_RECEIVED = "received"

REASON_OK = "ok"
REASON_AMBIGUOUS_INTENT = "ambiguous_intent"
REASON_UNKNOWN_JOB_TYPE = "unknown_job_type"
REASON_MISSING_CLIENT_PARAMS = "missing_client_params"
REASON_VERTICAL_VETO = "vertical_veto"
REASON_SERVER_AUTH_REQUIRED = "server_connection_auth_required"
REASON_ANONYMOUS_WRITE_REFUSED = "anonymous_write_refused"
REASON_MISSING_DATA_FILE = "missing_data_file"
REASON_PREPARE_NEEDS_DATA = "prepare_needs_data"
REASON_PREPARE_NEEDS_CLARIFICATION = "prepare_needs_clarification"
REASON_QA_FAILED = "qa_failed"
REASON_CORRUPT_CLIENT_PROFILE = "corrupt_client_profile"
REASON_INVALID_VERTICAL_PROFILE = "invalid_vertical_profile"
REASON_INTERNAL_ERROR = "internal_error"

ORCHESTRATOR_MACHINE = StateMachineSpec(
    name="orchestrator_job",
    states=(
        STATE_RECEIVED,
        STATUS_OK,
        STATUS_NEEDS_CLARIFICATION,
        STATUS_NEEDS_DATA,
        STATUS_QA_FAILED,
        STATUS_ERROR,
    ),
    initial=STATE_RECEIVED,
    transitions={
        STATE_RECEIVED: (
            STATUS_OK,
            STATUS_NEEDS_CLARIFICATION,
            STATUS_NEEDS_DATA,
            STATUS_QA_FAILED,
            STATUS_ERROR,
        ),
        STATUS_OK: (),
        STATUS_NEEDS_CLARIFICATION: (STATE_RECEIVED,),
        STATUS_NEEDS_DATA: (STATE_RECEIVED,),
        STATUS_QA_FAILED: (STATE_RECEIVED,),
        STATUS_ERROR: (STATE_RECEIVED,),
    },
    terminal=frozenset({STATUS_OK}),
    actions={
        "complete": ((STATE_RECEIVED,), STATUS_OK),
        "request_clarification": ((STATE_RECEIVED,), STATUS_NEEDS_CLARIFICATION),
        "request_data": ((STATE_RECEIVED,), STATUS_NEEDS_DATA),
        "veto_qa": ((STATE_RECEIVED,), STATUS_QA_FAILED),
        "fail": ((STATE_RECEIVED,), STATUS_ERROR),
        "resubmit_with_clarification": ((STATUS_NEEDS_CLARIFICATION,), STATE_RECEIVED),
        "resubmit_with_data": ((STATUS_NEEDS_DATA,), STATE_RECEIVED),
        "fix_inputs_and_rerun": ((STATUS_QA_FAILED,), STATE_RECEIVED),
        "retry": ((STATUS_ERROR,), STATE_RECEIVED),
    },
)

_DEFAULT_RECOVERY: dict[str, str] = {
    STATUS_NEEDS_CLARIFICATION: "Select one of clarifications / supply missing parameter and re-run",
    STATUS_NEEDS_DATA: "Provide the required tabular data / columns and re-run",
    STATUS_QA_FAILED: "Inspect qa_issues, repair source data, and re-run",
    STATUS_ERROR: "Check configuration or retry request",
}


@dataclass(frozen=True)
class JobRequest:
    """A unit of work: a free-form brief, optional data, optional explicit routing."""

    brief: str
    data_path: str | None = None
    job_type: str | None = None
    params: dict = field(default_factory=dict)
    client: str = "Client"
    # Opt-in gate: when True, a tool whose required_client_params (see
    # nosilo_core/registry.py) aren't resolvable from params+client profile returns
    # needs_clarification instead of silently taking the engine's generic default.
    strict_params: bool = False


@dataclass(frozen=True)
class JobResult:
    """The outcome the orchestrator returns for a request."""

    status: str
    tool: str | None
    confidence: float
    deliverables: dict[str, str]
    summary: str
    qa_issues: list[str] = field(default_factory=list)
    clarifications: list[str] = field(default_factory=list)
    citations: list[str] = field(default_factory=list)  # L3 domain grounding (book/chapter)
    kb_warnings: list[str] = field(default_factory=list)  # surfaced when a knowledge graph is degraded
    guided: GuidedOutcome | None = None  # never-unprotected contract (Guided Execution Layer)
    # The tool's structured report (e.g. jobs.inventory_optimization.JobReport), for an
    # in-process caller that needs the numbers rather than the files (the harness in
    # src/simworld/). It is an arbitrary object: NEVER assume it is serializable, and
    # NEVER include it in an HTTP/MCP payload.
    report: object | None = None
    # Claves de ``params`` que el llamador mando y la corrida NO uso, en orden
    # alfabetico. Hoy: las que una superficie publica no acepta (conexion, identidad,
    # evidencia). Nombrarlas es la diferencia entre "se uso mi valor" y "se descarto".
    ignored_params: list[str] = field(default_factory=list)
    # Disambiguates overloaded statuses (e.g. why STATUS_NEEDS_CLARIFICATION fired)
    # for UI rendering and autonomous MCP/API callers without breaking status strings.
    reason_code: str | None = None

    def lifecycle(self) -> StateSnapshot:
        """Return the canonical machine-readable lifecycle snapshot for this result."""
        state = self.status if self.status in ORCHESTRATOR_MACHINE.states else STATUS_ERROR
        blockers = tuple(self.qa_issues or self.clarifications)
        code = self.reason_code or (REASON_OK if state == STATUS_OK else state)
        recovery = self.clarifications[0] if self.clarifications else _DEFAULT_RECOVERY.get(state)
        return ORCHESTRATOR_MACHINE.snapshot(
            state,
            blocking_reasons=() if state == STATUS_OK else blockers,
            reason_code=code,
            recovery_action=None if state == STATUS_OK else recovery,
        )
