"""Declarative Phase-3 Capability Manifest for the Narvi Canonical Operational Trunk.

Single source of truth for every coupled operational decision capability across:
  - ``src.trunk.dag``
  - ``src.trunk.adapters``
  - ``src.negotiation.mesa``
  - ``scm_agent.orchestrator`` (``Orchestrator.run_coupled``)

Eliminates manual multi-file mirror drift (``documentation/GRAPH_LESSONS.md:107``)
by making capability registration declarative and mechanically verifiable via
:func:`validate_manifest` and :func:`manifest_fingerprint`.

Pure, deterministic, 0 LLM, 0 network I/O.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from nosilo_core.writeback import TIER_IRREVERSIBLE, TIER_READ, TIER_REVERSIBLE
from src.trunk.dag import TOPOLOGICAL_ORDERS
from src.trunk.types import ALL_LAWS, VALID_INTENT_KINDS, IntentKind, LawId

AutonomyTier = Literal["T1", "T2", "T3"]

VALID_AUTONOMY_TIERS: tuple[str, ...] = ("T1", "T2", "T3")
VALID_RISK_TIERS: tuple[str, ...] = (TIER_READ, TIER_REVERSIBLE, TIER_IRREVERSIBLE)

_CAPABILITY_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{1,63}$")
_EVENT_TYPE_RE = re.compile(r"^[a-z][a-z0-9_.-]{1,63}$")


@dataclass(frozen=True)
class CoupledCapabilitySpec:
    """Declarative specification for one Trunk-coupled operational decision capability."""

    capability_id: str
    intent_kinds: tuple[IntentKind, ...]
    required_laws: tuple[LawId, ...]
    autonomy_tier: AutonomyTier
    risk_tier: str
    entrypoint_module: str
    entrypoint_callable: str
    emits_event_type: str
    description: str


COUPLED_CAPABILITY_MANIFEST: tuple[CoupledCapabilitySpec, ...] = (
    CoupledCapabilitySpec(
        capability_id="trunk.evaluate_intent",
        intent_kinds=VALID_INTENT_KINDS,
        required_laws=ALL_LAWS,
        autonomy_tier="T1",
        risk_tier=TIER_READ,
        entrypoint_module="src.trunk.dag",
        entrypoint_callable="evaluate_intent",
        emits_event_type="trunk.decision.evaluated",
        description=(
            "Evaluate any PerturbationIntent through OperationalConstraintDAG across all 7 "
            "Conservation Laws, producing a deterministic CoupledDecisionDossier."
        ),
    ),
    CoupledCapabilitySpec(
        capability_id="trunk.dag.evaluate_intent",
        intent_kinds=VALID_INTENT_KINDS,
        required_laws=ALL_LAWS,
        autonomy_tier="T1",
        risk_tier=TIER_READ,
        entrypoint_module="src.trunk.dag",
        entrypoint_callable="OperationalConstraintDAG.evaluate_intent",
        emits_event_type="trunk.dag.evaluated",
        description=(
            "Topological DAG evaluator enforcing exact conservation, honest Level-0 "
            "degradation, PR-1 counterfactual ranking, and GuidedOutcome verification."
        ),
    ),
    CoupledCapabilitySpec(
        capability_id="trunk.adapter.sop_integrated_plan",
        intent_kinds=("replenishment", "promo_markdown", "cash_cut"),
        required_laws=ALL_LAWS,
        autonomy_tier="T2",
        risk_tier=TIER_REVERSIBLE,
        entrypoint_module="src.trunk.adapters",
        entrypoint_callable="evaluate_sop_integrated_plan",
        emits_event_type="trunk.adapter.sop_plan",
        description=(
            "Couple src.sop_engine.engine.IntegratedPlanReport (purchase plan, weekly cash "
            "schedule, budget deferrals, coherence checks) through all 7 Conservation Laws."
        ),
    ),
    CoupledCapabilitySpec(
        capability_id="trunk.adapter.hat_decision",
        intent_kinds=(
            "replenishment",
            "negotiation",
            "promo_markdown",
            "cash_cut",
            "freight_consolidation",
        ),
        required_laws=ALL_LAWS,
        autonomy_tier="T2",
        risk_tier=TIER_REVERSIBLE,
        entrypoint_module="src.trunk.adapters",
        entrypoint_callable="evaluate_hat_decision",
        emits_event_type="trunk.adapter.hat_decision",
        description=(
            "Couple src.hat_council.TensionMap or src.cross_impact.CrossImpact proposals "
            "through the 7-law OperationalConstraintDAG before cross-functional settlement."
        ),
    ),
    CoupledCapabilitySpec(
        capability_id="trunk.adapter.compra_paths",
        intent_kinds=("replenishment", "cash_cut"),
        required_laws=ALL_LAWS,
        autonomy_tier="T2",
        risk_tier=TIER_REVERSIBLE,
        entrypoint_module="src.trunk.adapters",
        entrypoint_callable="evaluate_compra_paths_coupled",
        emits_event_type="trunk.adapter.compra_paths",
        description=(
            "Couple src.decision_paths.compra_paths PR-1 purchase evaluation with "
            "OperationalConstraintDAG across physical, cash, and authority laws."
        ),
    ),
    CoupledCapabilitySpec(
        capability_id="trunk.adapter.negotiation_coupled",
        intent_kinds=("negotiation",),
        required_laws=ALL_LAWS,
        autonomy_tier="T3",
        risk_tier=TIER_IRREVERSIBLE,
        entrypoint_module="src.trunk.adapters",
        entrypoint_callable="evaluate_negotiation_coupled",
        emits_event_type="trunk.adapter.negotiation",
        description=(
            "Unified Level-1 facade coupling procurement negotiation preparation "
            "(prepare_negotiation_table) with a verified 7-law CoupledDecisionDossier."
        ),
    ),
    CoupledCapabilitySpec(
        capability_id="negotiation.prepare_table",
        intent_kinds=("negotiation",),
        required_laws=ALL_LAWS,
        autonomy_tier="T3",
        risk_tier=TIER_IRREVERSIBLE,
        entrypoint_module="src.negotiation.mesa",
        entrypoint_callable="prepare_negotiation_table",
        emits_event_type="negotiation.table.prepared",
        description=(
            "Deterministic pre-table negotiation preparation enforcing Antitrust gate, "
            "Kraljic hold-up veto, data-fenced PrivateReservationVault, and T15 handoff."
        ),
    ),
    CoupledCapabilitySpec(
        capability_id="negotiation.stage_award",
        intent_kinds=("negotiation",),
        required_laws=ALL_LAWS,
        autonomy_tier="T3",
        risk_tier=TIER_IRREVERSIBLE,
        entrypoint_module="src.negotiation.mesa",
        entrypoint_callable="stage_award_changeset",
        emits_event_type="negotiation.award.staged",
        description=(
            "Stage a TIER_IRREVERSIBLE procurement award Changeset bound to a verified "
            "7-law CoupledDecisionDossier prior to out-of-band HMAC human approval."
        ),
    ),
    CoupledCapabilitySpec(
        capability_id="orchestrator.run_coupled",
        intent_kinds=VALID_INTENT_KINDS,
        required_laws=ALL_LAWS,
        autonomy_tier="T2",
        risk_tier=TIER_REVERSIBLE,
        entrypoint_module="scm_agent.orchestrator",
        entrypoint_callable="Orchestrator.run_coupled",
        emits_event_type="orchestrator.coupled.evaluated",
        description=(
            "Orchestrator entry point executing OperationalConstraintDAG deterministically "
            "(0 LLM in numbers) with optional post-calculation L3 bibliographic citations."
        ),
    ),
)


def resolve_entrypoint(spec: CoupledCapabilitySpec) -> Callable[..., Any]:
    """Import ``spec.entrypoint_module`` and resolve dotted ``spec.entrypoint_callable``."""
    if not isinstance(spec.entrypoint_module, str) or not spec.entrypoint_module.strip():
        raise ValueError(f"{spec.capability_id}: empty entrypoint_module")
    if not isinstance(spec.entrypoint_callable, str) or not spec.entrypoint_callable.strip():
        raise ValueError(f"{spec.capability_id}: empty entrypoint_callable")

    module = importlib.import_module(spec.entrypoint_module)
    target: Any = module
    for attr in spec.entrypoint_callable.split("."):
        if not attr:
            raise AttributeError(
                f"{spec.capability_id}: malformed entrypoint_callable {spec.entrypoint_callable!r}"
            )
        target = getattr(target, attr)
    if not callable(target):
        raise TypeError(
            f"{spec.capability_id}: resolved entrypoint "
            f"{spec.entrypoint_module}.{spec.entrypoint_callable} is not callable"
        )
    return target


def get_capability(
    capability_id: str,
    manifest: Sequence[CoupledCapabilitySpec] = COUPLED_CAPABILITY_MANIFEST,
) -> CoupledCapabilitySpec:
    """Return the manifest entry with matching ``capability_id`` or raise ``KeyError``."""
    for spec in manifest:
        if spec.capability_id == capability_id:
            return spec
    raise KeyError(f"unknown coupled capability_id: {capability_id!r}")


def capabilities_for_intent(
    kind: IntentKind,
    manifest: Sequence[CoupledCapabilitySpec] = COUPLED_CAPABILITY_MANIFEST,
) -> tuple[CoupledCapabilitySpec, ...]:
    """Return all declared coupled capabilities handling ``kind``."""
    if kind not in VALID_INTENT_KINDS:
        raise ValueError(f"unknown IntentKind {kind!r}; expected one of {VALID_INTENT_KINDS}")
    return tuple(spec for spec in manifest if kind in spec.intent_kinds)


def _validate_spec_identity(
    spec: CoupledCapabilitySpec,
    idx: int,
    seen_ids: set[str],
    seen_entrypoints: set[tuple[str, str]],
) -> tuple[str, list[str]]:
    errors: list[str] = []
    cid = spec.capability_id
    label = cid if isinstance(cid, str) and cid.strip() else f"entry[{idx}]"
    if not isinstance(cid, str) or not _CAPABILITY_ID_RE.match(cid):
        errors.append(f"{label}: invalid capability_id {cid!r} (must match {_CAPABILITY_ID_RE.pattern})")
    elif cid in seen_ids:
        errors.append(f"{label}: duplicate capability_id {cid!r}")
    else:
        seen_ids.add(cid)

    ep_key = (spec.entrypoint_module, spec.entrypoint_callable)
    if ep_key in seen_entrypoints:
        errors.append(f"{label}: duplicate entrypoint {spec.entrypoint_module}.{spec.entrypoint_callable}")
    else:
        seen_entrypoints.add(ep_key)

    try:
        resolve_entrypoint(spec)
    except Exception as exc:  # noqa: BLE001
        errors.append(
            f"{label}: entrypoint {spec.entrypoint_module}.{spec.entrypoint_callable} "
            f"failed to resolve: {type(exc).__name__}: {exc}"
        )
    return label, errors


def _validate_spec_contracts(
    spec: CoupledCapabilitySpec,
    label: str,
    covered_intents: set[str],
) -> list[str]:
    errors: list[str] = []
    if not isinstance(spec.intent_kinds, tuple) or not spec.intent_kinds:
        errors.append(f"{label}: intent_kinds must be a non-empty tuple of IntentKind")
    else:
        if len(set(spec.intent_kinds)) != len(spec.intent_kinds):
            errors.append(f"{label}: duplicate entries in intent_kinds {spec.intent_kinds!r}")
        for kind in spec.intent_kinds:
            if kind not in VALID_INTENT_KINDS or kind not in TOPOLOGICAL_ORDERS:
                errors.append(f"{label}: invalid intent_kind {kind!r} (expected one of {VALID_INTENT_KINDS})")
            else:
                covered_intents.add(kind)

    if not isinstance(spec.required_laws, tuple) or spec.required_laws != ALL_LAWS:
        errors.append(f"{label}: required_laws must equal ALL_LAWS ({ALL_LAWS}), got {spec.required_laws!r}")
    if spec.autonomy_tier not in VALID_AUTONOMY_TIERS:
        errors.append(f"{label}: invalid autonomy_tier {spec.autonomy_tier!r} (expected one of {VALID_AUTONOMY_TIERS})")
    if spec.risk_tier not in VALID_RISK_TIERS:
        errors.append(f"{label}: invalid risk_tier {spec.risk_tier!r} (expected one of {VALID_RISK_TIERS})")
    if spec.risk_tier == TIER_IRREVERSIBLE and spec.autonomy_tier == "T1":
        errors.append(f"{label}: TIER_IRREVERSIBLE capability cannot run under autonomy_tier='T1'")
    if not isinstance(spec.emits_event_type, str) or not _EVENT_TYPE_RE.match(spec.emits_event_type):
        errors.append(
            f"{label}: emits_event_type {spec.emits_event_type!r} does not match "
            f"event-envelope/1 pattern {_EVENT_TYPE_RE.pattern}"
        )
    if not isinstance(spec.description, str) or not spec.description.strip():
        errors.append(f"{label}: description must be a non-empty string")
    return errors


def validate_manifest(
    manifest: Sequence[CoupledCapabilitySpec] | None = None,
    *,
    require_full_intent_coverage: bool | None = None,
) -> list[str]:
    """Mechanically validate a capability manifest; returns empty list when valid."""
    specs = COUPLED_CAPABILITY_MANIFEST if manifest is None else manifest
    check_full_coverage = (manifest is None) if require_full_intent_coverage is None else require_full_intent_coverage
    if not specs:
        return ["manifest cannot be empty"]

    errors: list[str] = []
    seen_ids: set[str] = set()
    seen_entrypoints: set[tuple[str, str]] = set()
    covered_intents: set[str] = set()

    for idx, spec in enumerate(specs):
        if not isinstance(spec, CoupledCapabilitySpec):
            errors.append(f"entry[{idx}]: expected CoupledCapabilitySpec, got {type(spec).__name__}")
            continue
        label, id_errs = _validate_spec_identity(spec, idx, seen_ids, seen_entrypoints)
        errors.extend(id_errs)
        errors.extend(_validate_spec_contracts(spec, label, covered_intents))

    if check_full_coverage:
        missing_intents = [k for k in VALID_INTENT_KINDS if k not in covered_intents]
        if missing_intents:
            errors.append(f"manifest does not cover all VALID_INTENT_KINDS: missing {missing_intents}")
    return errors


def manifest_fingerprint(
    manifest: Sequence[CoupledCapabilitySpec] = COUPLED_CAPABILITY_MANIFEST,
) -> str:
    """Return a deterministic lowercase hex SHA-256 fingerprint of the capability manifest."""
    canonical_rows = [
        {
            "capability_id": spec.capability_id,
            "intent_kinds": list(spec.intent_kinds),
            "required_laws": list(spec.required_laws),
            "autonomy_tier": spec.autonomy_tier,
            "risk_tier": spec.risk_tier,
            "entrypoint_module": spec.entrypoint_module,
            "entrypoint_callable": spec.entrypoint_callable,
            "emits_event_type": spec.emits_event_type,
            "description": spec.description,
        }
        for spec in manifest
    ]
    blob = json.dumps(
        canonical_rows,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()
