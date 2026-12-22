"""Kern's read-only MCP server (Phase A go-to-market — see linchpin-monetization-plan).

Exposes the read-only analysis tools in `webapp/mcp_tool_specs.py` (39 tools:
36 linchpin_* plus the kern_iso_* observation family) of the 57 registered
agent tools to remote MCP clients (other AI agents, via Streamable HTTP):
analysis only, no writeback. `odoo_replenishment`
and `excel_replenishment` mutate a client's system of record and are
deliberately NOT exposed here — that stays for direct clients only, gated by the
audited writeback safety plane (`nosilo_core/writeback.py`), not by anything in this
file. `leadership_chain` and `warehouse_layout` are also off this surface: they
don't consume tabular rows, so the bridge below has nothing to feed them.

The tool surface itself lives in `webapp/mcp_tool_specs.py` (one spec per tool:
name, job_type, title, calling contract) — this module just registers each spec
against the shared bridge.

Bridge design: an MCP tool call carries data inline (JSON rows), but every
underlying job's `prepare()` reads a CSV path (`Orchestrator.run(data_path=...)`).
`_run_analysis_tool` is the one shared seam that writes `rows` to a throwaway
temp CSV, calls the SAME orchestrator entry point `webapp/app.py`'s
`POST /api/jobs` uses, and reads back the markdown report `deliver()` already
writes — reusing the existing client-ready deliverable formatting instead of
inventing a second serialization path. `job_type` is passed explicitly, so the
orchestrator's brief-based intent classifier is bypassed entirely (confidence=1.0,
see `scm_agent/intent.py::classify`'s `job_type_override` path) — each tool call
deterministically hits the tool it names, no NLU guessing.

Parameters (plan `specs/003-frontera-determinista/plan.md`, PR-2b): a tool that declares
its contract in `scm_agent/tool_params.py` publishes `params` as a typed schema built from
it -- only its public keys, every one optional -- and a call with any other key, or a value
of the wrong shape, fails with an error that names the key or the field and never repeats
the value. Only what the caller sent travels on (`exclude_unset`; `null` means "not sent"):
a schema default arriving as if the caller had set it would cover the client profile,
which only fills gaps. The schema is published from the contract, but validated here and
not by FastMCP, because FastMCP's error text repeats the rejected input -- a connection
secret sent by mistake would come back in the error and land in the server log. Tools
without a contract keep the free `params` dict; what they do not use comes back in
`ignored_params`.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Annotated, Any

import pandas as pd
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    WithJsonSchema,
    create_model,
    field_validator,
)

from nosilo_core.registry import EXPOSURE_PUBLIC, ParamSpec, Tool, ToolRegistry
from scm_agent import Orchestrator
from scm_agent import surface as surface_policy
from scm_agent.tools import build_default_registry
from webapp import security
from webapp.mcp_tool_specs import TOOL_SPECS, MCPToolSpec

SERVER_NAME = "linchpin_mcp"

# FastMCP auto-enables DNS-rebinding Host-header checking whenever it's built
# with `host="127.0.0.1"` (the default), but its own auto-allowlist only
# covers localhost/127.0.0.1/::1 - so a deployed instance would 421 every
# single real request regardless of a valid API key, since the client's Host
# header is the deploy's real hostname, not "127.0.0.1". The per-client
# X-API-Key gate (webapp/mcp_auth.py) already authenticates every request to
# this mount, so Host-based DNS-rebinding protection is redundant defense in
# depth here, not the primary control - but it still needs to actually allow
# the real deploy host rather than silently blocking everyone. Comma-separated,
# e.g. "linchpin.fly.dev,linchpin.example.com"; unset -> localhost-only (safe
# local-dev default, matches FastMCP's own auto-enable behavior).
_EXTRA_ALLOWED_HOSTS = [h.strip() for h in os.environ.get("LINCHPIN_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]

_READ_ONLY_ANALYSIS_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}


class KernAnalysisInput(BaseModel):
    """Shared input shape for every read-only analysis tool on this server."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    rows: list[dict[str, Any]] = Field(
        ...,
        description=(
            "Tabular input data, one dict per row (like CSV rows as JSON objects). "
            "Column names are matched flexibly (case/spacing-tolerant aliases), but "
            "see each tool's own description for the canonical columns it expects."
        ),
        min_length=1,
    )
    params: dict[str, Any] = Field(
        default_factory=dict,
        description="Optional tool-specific parameters (e.g. service_level, cost_ratio) - see the tool description for what it reads.",
    )
    # A tool with a declared contract replaces this field's published schema with its own
    # and types it `Any`, so that the bridge, not FastMCP, validates it (`_contrato_mcp`).
    client_label: str = Field(
        default="MCP client",
        description="Cosmetic label shown in the generated report's client field.",
        max_length=100,
    )

    @field_validator("client_label")
    @classmethod
    def _non_empty_label(cls, v: str) -> str:
        return v or "MCP client"


#: Suffixes of a params key whose value names a location on the server's disk. `_dir` and
#: `_file` joined `_path` on 2026-10-30, when a sweep found `config_dir` / `sites_config_dir`
#: (price_watch's approved-sites registry) and `crawl_output_file` (where price_watch and
#: seo_audit WRITE their crawl) reaching jobs through POST /api/jobs.
FILESYSTEM_KEY_SUFFIXES = ("_path", "_dir", "_file")


def strip_filesystem_params(overrides: dict[str, Any]) -> dict[str, Any]:
    """Drop any override that a job would interpret as a server-side file location.

    Applied by BOTH external entries that hand caller-typed JSON to a job: this MCP
    bridge (a remote client holding an issued key) and ``POST /api/jobs``
    (``webapp/app.py`` -- closed without an API key since 2026-11-14, open to anyone
    under the development switch ``LINCHPIN_ALLOW_OPEN_API``). On either one the ONLY data a caller may supply is what lands in a
    per-call temp file under our control (MCP ``rows``, the HTTP upload). A job that
    also reads a secondary file from `params` (`org_friction_audit`'s optional
    `history_path`, `launch_readiness`'s `inventory_path`, ...) would otherwise turn
    a passthrough override into a way to read the server's files -- not by returning
    the file, but by leaking its existence and contents through the job's own error
    text (`missing required column(s): ...`, `could not convert string to float: ...`).

    Defense in depth, NOT the primary control: it matches key NAMES, which is how
    `vehicle_routing`'s `distance_matrix` -- a str read as a CSV path when it named an
    existing file -- slipped past the `_path`-only version of this filter. A job must
    not read a path out of a param value in the first place (see
    `jobs/vehicle_routing_job.py::_parse_distance_matrix`).

    Dropped rather than rejected on purpose: on MCP every such param is optional by
    construction (a tool that needs a second file is not exposed there), so the call
    still runs, just without the feature that param unlocks -- each affected tool's
    spec description says which detector goes quiet. On POST /api/jobs the tools
    that REQUIRE one (`launch_readiness`, `integrated_plan`, `seo_priority`) answer
    needs_data with their own message: a single upload has no legitimate way to hand
    them a second file, and a server path was never one.

    On MCP, a tool with a declared contract never gets this far with such a key: its
    schema rejects every key the tool does not declare public, a filesystem key included
    (see `_ContratoMCP`). Declaring `org_friction_audit` or `vehicle_routing` turns the
    drop of `history_path` / an unknown key into that rejection, and their tests that
    expect the call to still run will have to say so.
    """
    return {k: v for k, v in overrides.items() if not k.endswith(FILESYSTEM_KEY_SUFFIXES)}


# -- the declared contract, as an MCP schema (PR-2b) --------------------------------------

def _numero(valor: Any) -> Any:
    """The schema's ``number``, no more: an integer is one, a bool or a text is not.

    pydantic's lax float took ``True`` as 1.0, ``"0.9"`` as 0.9 and let ``nan`` and ``inf``
    through -- accepting what the published schema rejects, the gap this surface closes.
    """
    if isinstance(valor, bool) or not isinstance(valor, (int, float)):
        raise ValueError("expected a number")
    if not math.isfinite(valor):
        raise ValueError("expected a finite number")
    return valor


#: The pydantic shape of each ``ParamSpec.kind``, as strict as the schema it publishes. A
#: ``date`` travels as ISO text: the tool parses it in one place
#: (``scm_agent/tools.py::_fecha_param``), and a second parser here could disagree with it.
_TIPO_POR_KIND: dict[str, Any] = {
    "float": Annotated[float, BeforeValidator(_numero)],
    "int": StrictInt, "bool": StrictBool, "str": StrictStr, "date": StrictStr,
    "mapping": dict[str, Any], "sequence": list[Any], "object": Any,
}


def _descripcion(spec: ParamSpec) -> str:
    """The contract's own sentence, plus the default the tool applies when the key is absent."""
    if spec.default is None:
        return spec.description
    try:
        defecto = json.dumps(spec.default)
    except TypeError:
        defecto = repr(spec.default)
    return f"{spec.description} (default {defecto} when not sent)"


def _ajuste_de_esquema(formato: str | None) -> Callable[[dict[str, Any]], None]:
    """One type per key and no ``default``: ``anyOf`` with ``null`` trips clients with partial
    JSON Schema support, and ``"type": "number", "default": null`` contradicts itself. A
    ``null`` is still accepted -- as "not sent", see ``_ContratoMCP.validar``."""
    def ajustar(esquema: dict[str, Any]) -> None:
        esquema.pop("default", None)
        if formato:
            esquema["format"] = formato
    return ajustar


def _campo(spec: ParamSpec) -> tuple[Any, Any]:
    formato = "date" if spec.kind == "date" else None
    return _TIPO_POR_KIND[spec.kind], Field(
        default=None, description=_descripcion(spec), json_schema_extra=_ajuste_de_esquema(formato),
    )


def _errores_sin_valores(exc: ValidationError) -> str:
    """pydantic's errors with location and message only: ``include_input=False`` is the line
    that keeps a rejected value -- a secret, a client's data -- out of the reply and the log."""
    partes = []
    for error in exc.errors(include_url=False, include_context=False, include_input=False):
        lugar = ".".join(str(x) for x in error["loc"])
        partes.append(f"params.{lugar}: {error['msg']}" if lugar else error["msg"])
    return "; ".join(partes)


@dataclass(frozen=True)
class _ContratoMCP:
    """What one tool accepts on this surface: its public ``ParamSpec`` set, as pydantic."""

    herramienta: str
    #: The typed ``params``: one optional field per public key, nothing else.
    modelo: type[BaseModel]
    #: ``KernAnalysisInput`` with ``params`` publishing ``modelo``'s schema. The field is
    #: typed ``Any`` so FastMCP never validates it, not even as a dict: its error text
    #: would repeat the value (``input_value='...'``).
    entrada: type[BaseModel]
    #: Keys that exist, but not here: declared ``local``/``internal``, or blocked on every
    #: public surface (``scm_agent/surface.py``). They get their own reason in the error.
    de_otra_superficie: frozenset[str]

    def validar(self, params: object) -> dict[str, Any]:
        """What travels on: only the keys the caller sent, typed; ``ValueError`` otherwise."""
        if not isinstance(params, dict):
            raise ValueError(
                f"{self.herramienta}: params must be an object of parameter names to values"
            )
        aceptadas = sorted(self.modelo.model_fields)
        ajenas = sorted(set(params) - set(aceptadas))
        if ajenas:
            raise ValueError(self._rechazo(ajenas, aceptadas))
        enviados = {k: v for k, v in params.items() if v is not None}  # null: not sent
        try:
            limpio = self.modelo.model_validate(enviados)
        except ValidationError as exc:
            # `from None`: the ValidationError's own text carries the input values.
            raise ValueError(f"{self.herramienta} params rejected: {_errores_sin_valores(exc)}") from None
        return limpio.model_dump(exclude_unset=True)

    def _rechazo(self, ajenas: list[str], aceptadas: list[str]) -> str:
        reservadas = [k for k in ajenas if k in self.de_otra_superficie]
        desconocidas = [k for k in ajenas if k not in self.de_otra_superficie]
        motivos = []
        if desconocidas:
            motivos.append(f"unknown param(s) {desconocidas}")
        if reservadas:
            motivos.append(f"param(s) {reservadas} are not accepted on this public surface")
        return f"{'; '.join(motivos)}. {self.herramienta} accepts: {', '.join(aceptadas)}"


def _contrato_mcp(nombre: str, tool: Tool | None) -> _ContratoMCP | None:
    """The tool's declared contract as an MCP schema, or ``None`` for a tool without one."""
    if tool is None or tool.param_specs is None:
        return None
    publicas = [p for p in tool.param_specs if p.exposure == EXPOSURE_PUBLIC]
    modelo = create_model(
        f"{nombre}_params", __config__=ConfigDict(extra="forbid"),
        **{p.name: _campo(p) for p in publicas},
    )
    entrada = create_model(
        f"{nombre}_input", __base__=KernAnalysisInput,
        params=(
            Annotated[Any, WithJsonSchema(modelo.model_json_schema())],
            Field(
                default_factory=dict,
                description=(
                    "Optional parameters this tool accepts. Every key is optional; a key not "
                    "listed is rejected with an error that names it; null means not sent."
                ),
            ),
        ),
    )
    reservadas = {p.name for p in tool.param_specs if p.exposure != EXPOSURE_PUBLIC}
    return _ContratoMCP(
        herramienta=nombre, modelo=modelo, entrada=entrada,
        de_otra_superficie=frozenset(reservadas | set(surface_policy.PUBLIC_BLOCKED)),
    )


def _tool_de(registro: ToolRegistry, job_type: str) -> Tool | None:
    """The registered tool, or ``None`` -- never a boot crash. A spec naming a job type the
    registry does not have gets the free dict here, and the call itself answers
    ``needs_clarification`` (``scm_agent/intent.py::classify``), so nothing reaches a tool
    on the strength of the missing contract."""
    try:
        return registro.get(job_type)
    except KeyError:
        return None


def _run_analysis_tool_sync(orchestrator: Orchestrator, job_type: str, params: KernAnalysisInput) -> str:
    """Blocking implementation: rows -> temp CSV -> orchestrator.run() -> JSON string.

    Runs off the event loop (see the `asyncio.to_thread` callers below) since both
    the CSV write and the actual analysis are CPU/disk-bound, not network I/O.
    """
    with tempfile.TemporaryDirectory(prefix="linchpin_mcp_") as tmp:
        tmp_dir = Path(tmp)
        data_path = tmp_dir / "input.csv"
        try:
            pd.DataFrame(params.rows).to_csv(data_path, index=False)
        except (ValueError, TypeError) as exc:
            return json.dumps({"status": "error", "summary": f"Could not read rows as tabular data: {exc}"})

        result = orchestrator.run(
            f"MCP analysis request ({job_type})",
            data_path=str(data_path),
            overrides=strip_filesystem_params(params.params),
            job_type=job_type,
            client=params.client_label,
            out_dir=tmp_dir / "out",
            # Caller-typed JSON from a remote agent: connection, tenant and evidence keys
            # are dropped and named back in `ignored_params` (scm_agent/surface.py).
            surface="public",
            # The same rules as POST /api/jobs: with no operator API key, a tool that opens
            # this server's own connection does not run (P-15), and nothing leaves a
            # persistent approval on the server (P-16). Neither kind of tool is exposed here
            # today; this keeps both rules true the day one is.
            server_connections=bool(security.API_KEY),
            server_writes=bool(security.API_KEY),
        )

        report_markdown = None
        for name, path in result.deliverables.items():
            if name == "report" or str(path).lower().endswith(".md"):
                try:
                    report_markdown = Path(path).read_text(encoding="utf-8")
                except OSError:
                    pass
                break

        response = {
            "status": result.status,
            "reason_code": getattr(result, "reason_code", None),
            "tool": result.tool,
            "confidence": result.confidence,
            "summary": result.summary,
            "qa_issues": result.qa_issues,
            "clarifications": result.clarifications,
            "citations": result.citations,
            # Params the caller sent and the run did not use (dropped by the public surface).
            "ignored_params": result.ignored_params,
            "report_markdown": report_markdown,
            "guided": asdict(result.guided) if result.guided is not None else None,
            "lifecycle": result.lifecycle().to_dict() if hasattr(result, "lifecycle") else None,
        }
        return json.dumps(response, indent=2, default=str)


def build_mcp_server(orchestrator: Orchestrator | None = None) -> FastMCP:
    """Construct the MCP server. Pass an existing ``Orchestrator`` (e.g. from
    ``webapp/app.py``'s own singleton) to avoid loading the knowledge graph twice
    when this is mounted into the same process; a fresh one is built otherwise
    (used by tests and standalone runs)."""
    orch = orchestrator if orchestrator is not None else Orchestrator()
    # streamable_http_path="/": FastMCP's own default ("/mcp") is meant for
    # standalone use. Mounted under "/mcp" in webapp/app.py, that default would
    # make the real route "/mcp/mcp" - one path segment more than the documented
    # client URL (docs/MCP_SERVER.md: POST .../mcp/) and every existing test.
    # Rooting the sub-app at "/" makes the mount's own path the whole story.
    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*", *_EXTRA_ALLOWED_HOSTS],
        allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
    )
    mcp = FastMCP(SERVER_NAME, streamable_http_path="/", transport_security=transport_security)

    async def _run(job_type: str, params: KernAnalysisInput) -> str:
        return await asyncio.to_thread(_run_analysis_tool_sync, orch, job_type, params)

    # The contracts come from the orchestrator's own registry, so the schema a client reads
    # is the one the run applies; a stand-in without a real one (a test double, a
    # MagicMock) gets the default registry, never an empty contract.
    registro = getattr(orch, "registry", None)
    if not isinstance(registro, ToolRegistry):
        registro = build_default_registry()

    def _register(spec: MCPToolSpec) -> None:
        # A fresh closure per spec (late-binding-safe); FastMCP reads the tool's
        # description from __doc__ and its input schema from the signature: the shared
        # KernAnalysisInput, or for a tool with a declared contract, that shape with
        # `params` publishing the contract's schema.
        contrato = _contrato_mcp(spec.name, _tool_de(registro, spec.job_type))

        async def _tool(params: KernAnalysisInput) -> str:
            if contrato is not None:
                params = params.model_copy(update={"params": contrato.validar(params.params)})
            return await _run(spec.job_type, params)

        _tool.__annotations__ = {
            "params": contrato.entrada if contrato is not None else KernAnalysisInput,
            "return": str,
        }
        _tool.__name__ = spec.name
        _tool.__doc__ = spec.description
        mcp.tool(
            name=spec.name,
            annotations={"title": spec.title, **_READ_ONLY_ANALYSIS_ANNOTATIONS},
        )(_tool)

    for spec in TOOL_SPECS:
        _register(spec)

    return mcp


if __name__ == "__main__":
    build_mcp_server().run(transport="streamable_http")
