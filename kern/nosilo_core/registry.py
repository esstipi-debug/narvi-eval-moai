"""Capability registry — tools self-describe and the orchestrator drives their
four stages (prepare -> run -> qa -> deliver). Adding a capability = registering
a Tool; no routing edits."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .guided import GuidedOutcome
from .llm import LLMProvider
from .types import JobRequest


@dataclass(frozen=True)
class Prepared:
    """Output of Tool.prepare. status 'ok' lets the orchestrator proceed to run;
    'needs_data'/'needs_clarification' short-circuit with `messages`."""

    status: str
    payload: object = None
    messages: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Produced:
    """Output of Tool.run: the report object + a human summary line."""

    report: object
    summary: str


#: Quien puede mandar un parametro. ``public``: cualquier llamador, tambien por las
#: superficies publicas (HTTP, MCP). ``local``: solo el operador en proceso -- rutas,
#: conexiones, identidad --; una superficie publica lo descarta. ``internal``: lo pone el
#: propio codigo (un pack vertical, un paquete, un objeto inyectado).
EXPOSURE_PUBLIC = "public"
EXPOSURE_LOCAL = "local"
EXPOSURE_INTERNAL = "internal"
EXPOSURES = (EXPOSURE_PUBLIC, EXPOSURE_LOCAL, EXPOSURE_INTERNAL)

#: La forma de un valor, para quien lo manda (un cliente MCP es otro modelo que adivina).
PARAM_KINDS = ("float", "int", "bool", "str", "date", "mapping", "sequence", "object")


@dataclass(frozen=True)
class ParamSpec:
    """Un parametro que una herramienta acepta, declarado como dato y no como prosa.

    ``default`` es lo que la herramienta usa cuando el parametro no llega -- el mismo
    literal que lee el codigo, y un test lo compara. ``None`` es "sin default: el motor
    decide o la funcion queda apagada".
    """

    name: str
    kind: str
    default: object = None
    description: str = ""
    exposure: str = EXPOSURE_PUBLIC

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("ParamSpec needs a name")
        if self.kind not in PARAM_KINDS:
            raise ValueError(f"ParamSpec {self.name!r}: kind {self.kind!r} not in {PARAM_KINDS}")
        if self.exposure not in EXPOSURES:
            raise ValueError(f"ParamSpec {self.name!r}: exposure {self.exposure!r} not in {EXPOSURES}")


@dataclass(frozen=True)
class Tool:
    key: str
    title: str
    description: str
    intent_keywords: tuple[str, ...]
    requires_data: bool
    prepare: Callable[[JobRequest, LLMProvider], Prepared]
    run: Callable[[object, dict], Produced]
    qa: Callable[[object], list[str]]
    deliver: Callable[[object, Path, str], dict[str, Path]]
    # Optional premium deck (the "artifacts that sell" Deliverable), emitted alongside
    # the operational files. Receives the L3 citations + confidence + the ranked options
    # the orchestrator computed (rendered as the deck's action menu). None => operational only.
    deck: Callable[[object, Path, str, list, float, list], dict[str, Path]] | None = None
    # Optional ranked, executable options on SUCCESS (the Guided Execution Layer's OPTIONS
    # outcome). When set, the orchestrator surfaces this GuidedOutcome as JobResult.guided
    # instead of the generic "executed" — so the tool offers >=2 ranked choices to act with
    # a recommended default. None => the result is reported as executed (deliverables only).
    options: Callable[[object], GuidedOutcome] | None = None
    # Client-profile param keys (see src/client_profile.py) this tool cares enough about to
    # ask for once, rather than silently take the engine's generic default — only enforced
    # when the caller opts in via JobRequest.strict_params. Empty => never blocks (default).
    required_client_params: tuple[str, ...] = ()
    # The tool's data contract, stated as data rather than buried in prepare().
    # `required_columns` are canonical names whose absence makes prepare() refuse;
    # `optional_columns` improve the result when present. Both empty means the tool
    # has not declared yet -- `intake_scan` reports such a tool as `no_declarado`,
    # never as runnable. Declaring is done in batches; see
    # tests/test_tool_data_contract.py::UNDECLARED_TOOLS.
    required_columns: tuple[str, ...] = ()
    optional_columns: tuple[str, ...] = ()
    # The tool's parameter contract, the same idea for ``params``: every key it reads, with
    # its kind, default and who may send it. ``None`` = not declared yet (the tool accepts
    # anything, as before); ``()`` = it accepts none. Declared in batches; see
    # tests/test_param_contract.py::UNDECLARED_PARAM_TOOLS.
    param_specs: tuple[ParamSpec, ...] | None = None


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        if tool.key in self._tools:
            raise ValueError(f"tool already registered: {tool.key}")
        self._tools[tool.key] = tool

    def get(self, key: str) -> Tool:
        return self._tools[key]

    def list(self) -> list[Tool]:
        return list(self._tools.values())

    def match(self, brief: str) -> list[tuple[Tool, float]]:
        """Rank tools by keyword-hit count against the lowercased brief.

        Matches on whole-word/phrase boundaries, not raw substring containment:
        a plain ``in`` check let "upc" match inside "upcoming" and "ean" match
        inside "ocean", misrouting briefs that never mentioned the keyword's
        actual word at all.
        """
        text = brief.lower()
        scored = [
            (tool, float(sum(1 for kw in tool.intent_keywords if _keyword_matches(kw, text))))
            for tool in self._tools.values()
        ]
        scored.sort(key=lambda pair: pair[1], reverse=True)
        return scored


_PLURAL_SUFFIX = r"(?:e?s)?"  # tolerate a trailing simple English plural ("kpi"/"kpis")


def _keyword_matches(keyword: str, lowered_text: str) -> bool:
    """Whether ``keyword`` appears in ``lowered_text`` as a whole word/phrase.

    Word-bounded on both sides (so "upc" cannot match inside "upcoming" and "ean"
    cannot match inside "ocean"), but tolerant of a trailing simple plural, since
    keywords are written in a base form ("waiting line", "financial kpi") while a
    brief just as naturally pluralizes ("waiting lines", "financial KPIs") - a raw
    ``\\b...\\b`` would silently stop matching those without every keyword needing
    a hand-duplicated plural entry.
    """
    pattern = r"\b" + re.escape(keyword.lower()) + _PLURAL_SUFFIX + r"\b"
    return re.search(pattern, lowered_text) is not None
