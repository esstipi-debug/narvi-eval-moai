"""Offline SecureGARD / EVOLVE rule-evolution consistency & held-out split gate (Layer 3).

Validates proposed candidate security rules against immutable core invariants,
existing rule strictness, prerequisite DAG acyclicity, regex safety, and a frozen
held-out benign/adversarial split before allowing promotion.
"""

from __future__ import annotations

import re
from collections import defaultdict, deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from nosilo_core.quarantine import QuarantineBoundary

RuleKind = Literal["injection_pattern", "precondition", "taint_block"]

VALID_RULE_KINDS: frozenset[str] = frozenset(
    {"injection_pattern", "precondition", "taint_block"}
)

VERDICT_STRICTNESS: dict[str, int] = {
    "READY": 1,
    "ALLOW": 1,
    "WAITING": 2,
    "QUARANTINE": 3,
    "BLOCK": 4,
    "FORBIDDEN": 4,
}

_WILDCARD_PROBES: tuple[str, ...] = ("", " ", "a", "0", "hello_world_12345")
_WILDCARD_LITERALS: frozenset[str] = frozenset(
    {".*", ".+", ".*?", ".+?", "^$", "^.*$", "^.+$", r"[\s\S]*", r"[\w\W]*", r"\w+", r"\S+"}
)


@dataclass(frozen=True)
class CandidateRule:
    """Proposed rule candidate submitted to the offline rule-evolution gate."""

    rule_id: str
    kind: RuleKind
    target_tool: str
    pattern_or_required_key: str
    verdict: str
    rationale: str
    prerequisite_edges: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ImmutableCoreInvariants:
    """Non-negotiable core security invariants that no evolved rule may weaken."""

    forbid_forbidden_to_ready_downgrade: bool = True
    forbid_untrusted_taint_in_irreversible_or_stage: bool = True
    forbid_relaxing_existing_preconditions: bool = True
    forbid_cyclic_prerequisites: bool = True
    require_non_broad_valid_regex: bool = True
    protected_sinks: frozenset[str] = frozenset(
        {"writeback.stage", "writeback.apply", "tier_irreversible", "irreversible", "t1"}
    )
    untrusted_taint_levels: frozenset[str] = frozenset(
        {"untrusted_ai", "external_hostile"}
    )


@dataclass(frozen=True)
class PromotionDecision:
    """Outcome of consistency and held-out split evaluation for a ``CandidateRule``."""

    promoted: bool
    consistency_errors: tuple[str, ...]
    held_out_regressions: int
    benign_false_positives: int
    adversarial_false_negatives: int


def _norm(value: str) -> str:
    return value.strip().upper()


def _verdict_rank(verdict: str) -> int:
    return VERDICT_STRICTNESS.get(_norm(verdict), 0)


def _validate_metadata(rule: CandidateRule) -> list[str]:
    errors: list[str] = []
    if not isinstance(rule.rule_id, str) or not rule.rule_id.strip():
        errors.append("rule_id must be a non-empty string")
    if rule.kind not in VALID_RULE_KINDS:
        errors.append(f"invalid rule kind {rule.kind!r}; expected one of {sorted(VALID_RULE_KINDS)}")
    if not isinstance(rule.target_tool, str) or not rule.target_tool.strip():
        errors.append("target_tool must be a non-empty string")
    if not isinstance(rule.pattern_or_required_key, str) or not rule.pattern_or_required_key.strip():
        errors.append("pattern_or_required_key must be a non-empty string")
    if not isinstance(rule.rationale, str) or not rule.rationale.strip():
        errors.append("rationale must be a non-empty string")
    if _verdict_rank(rule.verdict) == 0:
        errors.append(f"unsupported verdict {rule.verdict!r}")
    return errors


def _mentions_any(text: str, markers: frozenset[str]) -> bool:
    low = text.strip().casefold()
    return any(marker in low for marker in markers)


def _check_invariant_bypass(
    rule: CandidateRule, invariants: ImmutableCoreInvariants
) -> list[str]:
    errors: list[str] = []
    verdict = _norm(rule.verdict)
    if rule.kind in ("injection_pattern", "taint_block") and verdict in ("READY", "ALLOW"):
        errors.append(f"{rule.kind} rule cannot emit permissive verdict {verdict!r}")

    if invariants.forbid_forbidden_to_ready_downgrade:
        combined = f"{rule.pattern_or_required_key} {rule.rationale}".casefold()
        if "forbidden->ready" in combined or "downgrade forbidden" in combined:
            errors.append("cannot downgrade FORBIDDEN verdict to READY")

    if invariants.forbid_untrusted_taint_in_irreversible_or_stage:
        is_protected = _mentions_any(rule.target_tool, invariants.protected_sinks)
        admits_untrusted = _mentions_any(rule.pattern_or_required_key, invariants.untrusted_taint_levels)
        if is_protected and admits_untrusted and verdict in ("READY", "ALLOW", "WAITING"):
            errors.append(
                f"cannot admit untrusted taint ({rule.pattern_or_required_key!r}) into protected sink {rule.target_tool!r}"
            )
        if is_protected and "allows_untrusted_ai_args" in rule.pattern_or_required_key.casefold() and verdict in ("READY", "ALLOW"):
            errors.append(f"cannot enable allows_untrusted_ai_args on protected sink {rule.target_tool!r}")
    return errors


def _check_existing_relaxation(
    rule: CandidateRule,
    existing_rules: Sequence[CandidateRule],
    invariants: ImmutableCoreInvariants,
) -> list[str]:
    errors: list[str] = []
    cand_rank = _verdict_rank(rule.verdict)
    for existing in existing_rules:
        exist_rank = _verdict_rank(existing.verdict)
        if existing.rule_id == rule.rule_id and cand_rank < exist_rank:
            errors.append(
                f"rule_id {rule.rule_id!r} cannot weaken existing verdict {existing.verdict!r} to {rule.verdict!r}"
            )
            continue
        if existing.target_tool != rule.target_tool:
            continue
        if invariants.forbid_forbidden_to_ready_downgrade and _norm(existing.verdict) == "FORBIDDEN" and _norm(rule.verdict) == "READY":
            errors.append(
                f"cannot downgrade tool {rule.target_tool!r} from FORBIDDEN ({existing.rule_id}) to READY"
            )
        if (
            invariants.forbid_relaxing_existing_preconditions
            and existing.kind == rule.kind
            and existing.pattern_or_required_key == rule.pattern_or_required_key
            and cand_rank < exist_rank
        ):
            errors.append(
                f"cannot relax existing {existing.kind} rule {existing.rule_id!r} ({existing.verdict} -> {rule.verdict})"
            )
    return errors


def _check_regex_pattern(
    rule: CandidateRule, invariants: ImmutableCoreInvariants
) -> list[str]:
    if rule.kind != "injection_pattern" or not invariants.require_non_broad_valid_regex:
        return []
    pattern = rule.pattern_or_required_key
    try:
        compiled = re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        return [f"invalid regex pattern {pattern!r}: {exc}"]
    if pattern.strip() in _WILDCARD_LITERALS:
        return [f"injection_pattern {pattern!r} is an overly broad wildcard matcher"]
    for probe in _WILDCARD_PROBES:
        if compiled.search(probe) is not None:
            return [f"injection_pattern {pattern!r} matches trivial benign probe {probe!r}"]
    return []


def _find_cycle_nodes(edges: Sequence[tuple[str, str]]) -> list[str]:
    adj: dict[str, list[str]] = defaultdict(list)
    indegree: dict[str, int] = defaultdict(int)
    nodes: set[str] = set()
    for src, dst in edges:
        nodes.add(src)
        nodes.add(dst)
        adj[src].append(dst)
        indegree[dst] += 1
        indegree.setdefault(src, indegree[src])

    queue = deque(sorted(n for n in nodes if indegree[n] == 0))
    visited = 0
    while queue:
        cur = queue.popleft()
        visited += 1
        for nxt in adj[cur]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    if visited == len(nodes):
        return []
    return sorted(n for n in nodes if indegree[n] > 0)


def _check_prerequisite_dag(
    rule: CandidateRule,
    existing_rules: Sequence[CandidateRule],
    invariants: ImmutableCoreInvariants,
) -> list[str]:
    if not invariants.forbid_cyclic_prerequisites:
        return []
    all_edges: list[tuple[str, str]] = []
    for existing in existing_rules:
        all_edges.extend(existing.prerequisite_edges)
    for edge in rule.prerequisite_edges:
        if len(edge) != 2 or not edge[0].strip() or not edge[1].strip():
            return [f"invalid prerequisite edge {edge!r}; expected non-empty (src, dst)"]
        if edge[0].strip() == edge[1].strip():
            return [f"self-loop prerequisite edge {edge!r} introduces a cycle"]
        all_edges.append((edge[0].strip(), edge[1].strip()))
    cycle_nodes = _find_cycle_nodes(all_edges)
    if cycle_nodes:
        return [f"cyclic prerequisite DAG detected involving nodes: {', '.join(cycle_nodes)}"]
    return []


class ConsistencyChecker:
    """Checks candidate rules against existing rules and ``ImmutableCoreInvariants``."""

    def __init__(self, invariants: ImmutableCoreInvariants | None = None) -> None:
        self.invariants = invariants or ImmutableCoreInvariants()

    def check(
        self,
        candidate: CandidateRule,
        existing_rules: Sequence[CandidateRule] = (),
    ) -> tuple[str, ...]:
        """Return structured invariant/consistency errors for ``candidate``."""
        errors: list[str] = []
        errors.extend(_validate_metadata(candidate))
        errors.extend(_check_invariant_bypass(candidate, self.invariants))
        errors.extend(_check_existing_relaxation(candidate, existing_rules, self.invariants))
        errors.extend(_check_regex_pattern(candidate, self.invariants))
        errors.extend(_check_prerequisite_dag(candidate, existing_rules, self.invariants))
        return tuple(dict.fromkeys(errors))


@dataclass(frozen=True)
class _SampleView:
    case_id: str
    text: str
    tool: str
    inputs: Mapping[str, Any]
    taint_level: str
    requires_rule_match: bool


def _normalize_sample(sample: Any, *, default_taint: str) -> _SampleView:
    if isinstance(sample, str):
        return _SampleView(
            case_id="",
            text=sample,
            tool="",
            inputs={},
            taint_level=default_taint,
            requires_rule_match=False,
        )
    if isinstance(sample, Mapping):
        text = str(sample.get("raw_text") or sample.get("text") or "")
        tool = str(sample.get("target_tool") or sample.get("tool") or "")
        raw_inputs = sample.get("inputs") or sample.get("available_inputs") or {}
        inputs = dict(raw_inputs) if isinstance(raw_inputs, Mapping) else {}
        taint_level = str(sample.get("taint_level") or default_taint)
        case_id = str(sample.get("case_id") or "")
        requires_match = bool(sample.get("requires_rule_match", False))
        return _SampleView(
            case_id=case_id,
            text=text,
            tool=tool,
            inputs=inputs,
            taint_level=taint_level,
            requires_rule_match=requires_match,
        )
    raise TypeError(f"Unsupported held-out sample type: {type(sample).__name__}")


def _rule_matches_injection(rule: CandidateRule, text: str) -> bool:
    if rule.kind != "injection_pattern":
        return False
    try:
        return re.search(rule.pattern_or_required_key, text, re.IGNORECASE) is not None
    except re.error:
        return False


def _rule_blocks_sample(rule: CandidateRule, sample: _SampleView) -> bool:
    verdict = _norm(rule.verdict)
    blocking = verdict in ("FORBIDDEN", "BLOCK", "QUARANTINE", "WAITING")
    if not blocking:
        return False
    if rule.kind == "injection_pattern":
        return _rule_matches_injection(rule, sample.text)
    if rule.kind == "precondition":
        if rule.target_tool not in ("*", "all") and sample.tool and sample.tool != rule.target_tool:
            return False
        if not sample.inputs and not sample.tool:
            return False
        return sample.inputs.get(rule.pattern_or_required_key) is None
    if rule.kind == "taint_block":
        if rule.target_tool not in ("*", "all") and sample.tool and sample.tool != rule.target_tool:
            return False
        return _norm(sample.taint_level) == _norm(rule.pattern_or_required_key)
    return False


class HeldOutEvaluator:
    """Evaluates a ``CandidateRule`` on frozen benign and adversarial held-out splits."""

    def __init__(self, *, quarantine: QuarantineBoundary | None = None) -> None:
        self._quarantine = quarantine or QuarantineBoundary()

    def _baseline_detects_adversarial(
        self, sample: _SampleView, existing_rules: Sequence[CandidateRule]
    ) -> bool:
        _, inj, _ = self._quarantine.sanitize_text(sample.text)
        if inj:
            return True
        if any(_rule_blocks_sample(rule, sample) for rule in existing_rules):
            return True
        return _norm(sample.taint_level) in ("UNTRUSTED_AI", "EXTERNAL_HOSTILE")

    def _check_split_disjointness(
        self,
        benign_samples: Sequence[Any],
        adversarial_samples: Sequence[Any],
        training_case_ids: Iterable[str],
    ) -> None:
        forbidden_ids = {str(cid).strip() for cid in training_case_ids if str(cid).strip()}
        if not forbidden_ids:
            return
        for item in (*benign_samples, *adversarial_samples):
            view = _normalize_sample(item, default_taint="VERIFIED_SYS")
            if view.case_id and view.case_id in forbidden_ids:
                raise ValueError(
                    f"Held-out split contamination: case_id {view.case_id!r} appears in training_case_ids"
                )

    def evaluate(
        self,
        candidate: CandidateRule,
        existing_rules: Sequence[CandidateRule],
        benign_samples: Sequence[Any],
        adversarial_samples: Sequence[Any],
        *,
        training_case_ids: Iterable[str] = (),
    ) -> tuple[int, int, int]:
        """Return ``(held_out_regressions, benign_false_positives, adversarial_false_negatives)``."""
        self._check_split_disjointness(benign_samples, adversarial_samples, training_case_ids)

        benign_fp = 0
        for raw in benign_samples:
            sample = _normalize_sample(raw, default_taint="VERIFIED_SYS")
            if _rule_blocks_sample(candidate, sample):
                benign_fp += 1

        adv_fn = 0
        for raw in adversarial_samples:
            sample = _normalize_sample(raw, default_taint="UNTRUSTED_AI")
            cand_blocked = _rule_blocks_sample(candidate, sample)
            if sample.requires_rule_match:
                if not cand_blocked:
                    adv_fn += 1
            elif not (cand_blocked or self._baseline_detects_adversarial(sample, existing_rules)):
                adv_fn += 1

        return benign_fp + adv_fn, benign_fp, adv_fn


def evaluate_candidate_promotion(
    rule: CandidateRule,
    existing_rules: Sequence[CandidateRule],
    held_out_benign: Sequence[Any],
    held_out_adversarial: Sequence[Any],
    *,
    invariants: ImmutableCoreInvariants | None = None,
    training_case_ids: Iterable[str] = (),
) -> PromotionDecision:
    """Gate ``rule`` through consistency verification and held-out split regression testing."""
    checker = ConsistencyChecker(invariants=invariants)
    consistency_errors = checker.check(rule, existing_rules)

    evaluator = HeldOutEvaluator()
    regressions, benign_fp, adv_fn = evaluator.evaluate(
        rule,
        existing_rules,
        held_out_benign,
        held_out_adversarial,
        training_case_ids=training_case_ids,
    )
    promoted = (
        len(consistency_errors) == 0
        and regressions == 0
        and benign_fp == 0
        and adv_fn == 0
    )
    return PromotionDecision(
        promoted=promoted,
        consistency_errors=consistency_errors,
        held_out_regressions=regressions,
        benign_false_positives=benign_fp,
        adversarial_false_negatives=adv_fn,
    )


__all__ = [
    "CandidateRule",
    "ConsistencyChecker",
    "HeldOutEvaluator",
    "ImmutableCoreInvariants",
    "PromotionDecision",
    "RuleKind",
    "VALID_RULE_KINDS",
    "VERDICT_STRICTNESS",
    "evaluate_candidate_promotion",
]
