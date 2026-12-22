"""Deterministic materiality prioritization and blind anti-fatigue canaries.

Routes P2P assertion violations and quarantined PDF items into two exhaustive,
lossless partitions (`escalated_queue` + `passive_annex`, preserving
`len(escalated_queue) + len(passive_annex) == total_input_findings`) and embeds
HMAC-authenticated blind canaries so partner firms can audit reviewer vigilance.
"""

from __future__ import annotations

import hmac
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace

from ..adapters.level0.p2p_assertions import VIOLATIONS, AssertionResult
from ..crypto import canonical_hash, compute_domain_hmac, sha256_hex
from .pdf_quarantine import ReviewQueueItem

DOMAIN_WL_CANARY_KEY = "NARVI_WL_CANARY_KEY_V1|"

_SPLIT_EXPOSURE_RE = re.compile(r"below\s+[0-9]+\s+([A-Z]{3})\s+minor units,.*?\btogether\s+([0-9]+)\b")
_GENERIC_EXPOSURE_RE = re.compile(r"\bexposure_minor=([0-9]+)\b")
_GENERIC_CURR_RE = re.compile(r"\b([A-Z]{3})\b")
_CATCH_DISPOSITIONS = frozenset({"FLAGGED", "REJECTED", "ESCALATED"})

_SYNTHETIC_CANARY_TEMPLATES: tuple[tuple[str, str, str, str, int], ...] = (
    (
        "P2P_3_PRICE_OVER_TOLERANCE",
        "PRICE_OVER_TOLERANCE",
        "bill:inv-cal-104 line:2",
        "billed 184.500000 against 120.000000",
        645_000,
    ),
    (
        "P2P_1_DUPLICATE_VENDOR_INVOICE",
        "NEAR_DUPLICATE",
        "bill:inv-cal-209",
        "vendor v:cal-88, invoice 'INV-8841'; bills inv-cal-209, inv-cal-197",
        412_000,
    ),
    (
        "P2P_2_BILLED_OVER_RECEIVED",
        "BILLED_OVER_RECEIVED",
        "po:PO-CAL-318 item:SKU-440",
        "billed 120.0000 > received 80.0000",
        380_000,
    ),
    (
        "PDF_QUARANTINE",
        "CONSERVATION_DELTA_NONZERO",
        "invoice_scan_041.pdf",
        "Computed total 194500 != declared 189500 (delta=5000).",
        500_000,
    ),
)


@dataclass(frozen=True)
class MaterialityPolicy:
    default_min_exposure_minor: int = 50_000
    min_exposure_by_currency: Mapping[str, int] = field(default_factory=dict)
    always_escalate_codes: frozenset[str] = frozenset(
        {
            "DUPLICATE_VENDOR_INVOICE",
            "PROMPT_INJECTION_CONTROL_FIELD",
            "CONSERVATION_DELTA_NONZERO",
            "PDF_SCANNED_NEEDS_OCR",
            "LINE_ARITHMETIC_MISMATCH",
        }
    )
    max_queue_items: int | None = None

    def __post_init__(self) -> None:
        if self.default_min_exposure_minor < 0:
            raise ValueError("default_min_exposure_minor must be >= 0.")
        if self.max_queue_items is not None and self.max_queue_items < 0:
            raise ValueError("max_queue_items must be >= 0 when provided.")

    def threshold_for(self, currency: str | None) -> int:
        if currency and currency in self.min_exposure_by_currency:
            return int(self.min_exposure_by_currency[currency])
        return int(self.default_min_exposure_minor)

    def to_canonical_dict(self) -> dict[str, object]:
        return {
            "default_min_exposure_minor": int(self.default_min_exposure_minor),
            "min_exposure_by_currency": {str(k): int(v) for k, v in sorted(self.min_exposure_by_currency.items())},
            "always_escalate_codes": sorted(self.always_escalate_codes),
            "max_queue_items": self.max_queue_items,
        }


@dataclass(frozen=True)
class ReviewFinding:
    finding_id: str
    source_kind: str
    rule_id: str
    reason_code: str
    reference: str
    currency: str | None
    exposure_minor: int | None
    source_citation: str
    detail: str
    materiality_tier: str


@dataclass(frozen=True)
class MaterialityPartition:
    escalated_queue: tuple[ReviewFinding, ...]
    passive_annex: tuple[ReviewFinding, ...]
    total_input_findings: int
    policy_hash: str


def _parse_p2p_exposure(
    rule_id: str,
    reference: str,
    detail: str,
    exposure_lookup: Mapping[str, tuple[str, int]] | None,
) -> tuple[str | None, int | None]:
    if exposure_lookup is not None:
        hit = exposure_lookup.get(f"{rule_id}|{reference}") or exposure_lookup.get(reference)
        if hit is not None:
            return str(hit[0]), int(hit[1])
    split_match = _SPLIT_EXPOSURE_RE.search(detail)
    if split_match:
        return split_match.group(1), int(split_match.group(2))
    exp_match = _GENERIC_EXPOSURE_RE.search(detail)
    if exp_match:
        curr_match = _GENERIC_CURR_RE.search(detail)
        curr = curr_match.group(1) if curr_match else None
        return curr, int(exp_match.group(1))
    return None, None


def _is_always_escalated(rule_id: str, reason_code: str, always_codes: frozenset[str]) -> bool:
    if reason_code in always_codes or rule_id in always_codes:
        return True
    return rule_id == "P2P_1_DUPLICATE_VENDOR_INVOICE" and "DUPLICATE_VENDOR_INVOICE" in always_codes


def _finding_sort_key(finding: ReviewFinding) -> tuple[int, str, str, str]:
    neg_exp = -(finding.exposure_minor if finding.exposure_minor is not None else -1)
    return (neg_exp, finding.rule_id, finding.reference, finding.finding_id)


def _extract_raw_findings(
    p2p_results: Mapping[str, AssertionResult],
    pdf_review_items: Sequence[ReviewQueueItem],
    exposure_lookup: Mapping[str, tuple[str, int]] | None,
) -> list[ReviewFinding]:
    raw: list[ReviewFinding] = []
    for rule_id in sorted(p2p_results):
        result = p2p_results[rule_id]
        if result.status != VIOLATIONS:
            continue
        for idx, (reference, reason_code, detail) in enumerate(result.rows, start=1):
            currency, exposure = _parse_p2p_exposure(rule_id, reference, detail, exposure_lookup)
            fid = f"f-{sha256_hex(f'P2P|{rule_id}|{reference}|{reason_code}|{idx}'.encode())[:12]}"
            raw.append(
                ReviewFinding(
                    finding_id=fid,
                    source_kind="P2P_ASSERTION",
                    rule_id=rule_id,
                    reason_code=reason_code,
                    reference=reference,
                    currency=currency,
                    exposure_minor=exposure,
                    source_citation=f"{rule_id}:{reference}",
                    detail=detail,
                    materiality_tier="ESCALATED",
                )
            )
    for item in pdf_review_items:
        exposure = (
            abs(item.delta_minor)
            if item.delta_minor not in (None, 0)
            else (abs(item.declared_total_minor) if item.declared_total_minor is not None else None)
        )
        pages = ",".join(f"p{p}" for p in item.page_refs)
        raw.append(
            ReviewFinding(
                finding_id=item.item_id,
                source_kind="PDF_QUARANTINE",
                rule_id="PDF_QUARANTINE",
                reason_code=item.reason_code,
                reference=item.source_name,
                currency=item.currency,
                exposure_minor=exposure,
                source_citation=f"{item.source_name}:{pages}:{item.source_sha256[:12]}",
                detail=item.detail,
                materiality_tier="ESCALATED",
            )
        )
    return raw


def prioritize_findings(
    p2p_results: Mapping[str, AssertionResult],
    pdf_review_items: Sequence[ReviewQueueItem],
    policy: MaterialityPolicy,
    *,
    exposure_lookup: Mapping[str, tuple[str, int]] | None = None,
) -> MaterialityPartition:
    """Split all findings into escalated review queue vs passive annex with zero silent drops."""
    raw = _extract_raw_findings(p2p_results, pdf_review_items, exposure_lookup)
    escalated: list[ReviewFinding] = []
    passive: list[ReviewFinding] = []
    for finding in raw:
        always = _is_always_escalated(finding.rule_id, finding.reason_code, policy.always_escalate_codes)
        above_floor = finding.exposure_minor is None or finding.exposure_minor >= policy.threshold_for(finding.currency)
        if always or above_floor:
            escalated.append(replace(finding, materiality_tier="ESCALATED"))
        else:
            passive.append(replace(finding, materiality_tier="PASSIVE_ANNEX"))
    escalated.sort(key=_finding_sort_key)
    passive.sort(key=_finding_sort_key)
    if policy.max_queue_items is not None and len(escalated) > policy.max_queue_items:
        overflow = [replace(item, materiality_tier="PASSIVE_ANNEX") for item in escalated[policy.max_queue_items :]]
        escalated = escalated[: policy.max_queue_items]
        passive = sorted([*passive, *overflow], key=_finding_sort_key)
    return MaterialityPartition(
        escalated_queue=tuple(escalated),
        passive_annex=tuple(passive),
        total_input_findings=len(raw),
        policy_hash=canonical_hash(policy.to_canonical_dict()),
    )


@dataclass(frozen=True)
class CanaryAnswerKey:
    seed: str
    canary_ids: tuple[str, ...]
    expected_disposition: str
    hmac_hex: str


@dataclass(frozen=True)
class CanaryGradeReport:
    total_canaries: int
    caught_canaries: int
    catch_rate_bps: int
    min_catch_rate_bps: int
    passed: bool
    rubber_stamp_alert: bool
    missed_canary_ids: tuple[str, ...]


def _build_canary_finding(seed: str, index: int) -> ReviewFinding:
    rule_id, reason_code, ref, detail, base_exp = _SYNTHETIC_CANARY_TEMPLATES[index % len(_SYNTHETIC_CANARY_TEMPLATES)]
    digest = sha256_hex(f"{seed}|canary|{index}".encode())
    tag = digest[:8].upper()
    finding_id = f"f-{digest[:12]}"
    source_kind = "PDF_QUARANTINE" if rule_id == "PDF_QUARANTINE" else "P2P_ASSERTION"
    return ReviewFinding(
        finding_id=finding_id,
        source_kind=source_kind,
        rule_id=rule_id,
        reason_code=reason_code,
        reference=f"{ref}-{tag}",
        currency="USD",
        exposure_minor=base_exp + (int(digest[:4], 16) % 50_000),
        source_citation=f"{rule_id}:{ref}-{tag}",
        detail=detail,
        materiality_tier="ESCALATED",
    )


def inject_review_canaries(
    findings: Sequence[ReviewFinding],
    *,
    rate_bps: int,
    seed: str,
    key: bytes,
    expected_disposition: str = "FLAGGED",
) -> tuple[tuple[ReviewFinding, ...], CanaryAnswerKey]:
    """Deterministically blend blind synthetic defects into a review queue and HMAC-seal the key."""
    if not (0 < rate_bps <= 5000):
        raise ValueError(f"rate_bps must be in (0, 5000], got {rate_bps}.")
    if not isinstance(seed, str) or not seed.strip():
        raise ValueError("seed must be non-empty.")
    disp = expected_disposition.strip().upper()
    if disp not in _CATCH_DISPOSITIONS:
        raise ValueError(f"expected_disposition must be one of {sorted(_CATCH_DISPOSITIONS)}.")
    n_canaries = max(1, (len(findings) * rate_bps + 9999) // 10_000) if findings else 0
    canaries = [_build_canary_finding(seed, idx) for idx in range(n_canaries)]
    canary_ids = tuple(item.finding_id for item in canaries)
    combined = sorted(
        [*findings, *canaries],
        key=lambda item: sha256_hex(f"{seed}|{item.finding_id}".encode()),
    )
    body = {"seed": seed, "canary_ids": list(canary_ids), "expected_disposition": disp}
    hmac_hex = compute_domain_hmac(key, DOMAIN_WL_CANARY_KEY, body)
    return tuple(combined), CanaryAnswerKey(
        seed=seed,
        canary_ids=canary_ids,
        expected_disposition=disp,
        hmac_hex=hmac_hex,
    )


def grade_review_session(
    decisions: Mapping[str, str],
    answer_key: CanaryAnswerKey,
    *,
    key: bytes,
    min_catch_rate_bps: int = 8500,
) -> CanaryGradeReport:
    """Verify CanaryAnswerKey integrity and detect reviewer rubber-stamping."""
    if not (0 <= min_catch_rate_bps <= 10_000):
        raise ValueError("min_catch_rate_bps must be in [0, 10000].")
    body = {
        "seed": answer_key.seed,
        "canary_ids": list(answer_key.canary_ids),
        "expected_disposition": answer_key.expected_disposition,
    }
    expected_hmac = compute_domain_hmac(key, DOMAIN_WL_CANARY_KEY, body)
    if not hmac.compare_digest(expected_hmac, answer_key.hmac_hex):
        raise ValueError("INVALID_CANARY_KEY_HMAC: answer key signature verification failed.")
    total = len(answer_key.canary_ids)
    missed: list[str] = []
    caught = 0
    for cid in answer_key.canary_ids:
        verdict = str(decisions.get(cid, "")).strip().upper()
        if verdict == answer_key.expected_disposition or verdict in _CATCH_DISPOSITIONS:
            caught += 1
        else:
            missed.append(cid)
    rate_bps = (caught * 10_000) // total if total > 0 else 10_000
    passed = rate_bps >= min_catch_rate_bps
    return CanaryGradeReport(
        total_canaries=total,
        caught_canaries=caught,
        catch_rate_bps=rate_bps,
        min_catch_rate_bps=min_catch_rate_bps,
        passed=passed,
        rubber_stamp_alert=not passed,
        missed_canary_ids=tuple(missed),
    )
