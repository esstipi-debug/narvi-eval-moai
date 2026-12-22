"""Sting operational vigilance: deterministic canaries, attack-scored IRB-12, and
parallel-run transition capture telemetry.

Enforces the three non-negotiable conditions of ``STING_2026-11-18.md``:
1. Detects misplaced friction (shortcuts or unguarded high-cost writes), not all friction.
2. Measures strictly by ``(tx_class, shift)`` — NEVER by individual person (BetrVG §87 /
   labor-law invariant). Any per-person identifier in inputs or metadata hard-fails.
3. Enforces a hard ``<= 5%`` (``500 bps``) canary budget cap to prevent supervisor alert
   fatigue (Breznitz, §4.5.4).

Every metric emitted into ``event-envelope/1`` uses exact integers / basis points
(zero floats), passing Mellon's MIT ``contracts/event-envelope/envelope.py`` fail-closed.
"""

from __future__ import annotations

import hashlib
import random
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from nosilo_core.sobre import a_utc, sellar_flujo

#: Hard Breznitz alert-fatigue budget ceiling (5% = 500 basis points).
MAX_CANARY_RATE_BPS = 500

#: Forbidden personal-identifier keys (BetrVG §87: never score or track individuals).
FORBIDDEN_PERSON_KEYS: frozenset[str] = frozenset(
    {
        "user",
        "user_id",
        "usuario",
        "usuario_resolutor",
        "operator",
        "operator_id",
        "person",
        "person_id",
        "employee",
        "employee_id",
        "approver",
        "approver_id",
        "worker",
        "worker_id",
        "nombre",
        "name",
        "email",
    }
)

#: Twelve canonical IRB-12 institutional risk dimensions (scored 0..100 integer).
IRB12_DIMENSIONS: tuple[str, ...] = (
    "blind_count_discrepancy",
    "bypass_pressure_regime",
    "campbell_period_end_clustering",
    "unowned_master_data_drift",
    "rubber_stamp_approval_velocity",
    "unbounded_human_overrides",
    "missing_writeback_reversal",
    "shadow_spreadsheet_reliance",
    "dock_exception_queue_backlog",
    "hostile_document_spoofing",
    "stale_supplier_lead_times",
    "uncalibrated_autonomy_tiers",
)

_CANARY_FAULT_KINDS: tuple[str, ...] = (
    "inflated_po_price",
    "short_receipt_vs_asn",
    "phantom_stock_order",
    "duplicate_po_release",
)


def _require_int(name: str, value: Any, *, minimum: int = 0, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer, got {type(value).__name__}")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}, got {value}")
    return value


def _assert_no_person_identifiers(obj: Any, path: str = "$") -> None:
    """Recursively reject any per-person identifier (STING Condition 2 / BetrVG §87)."""
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            key_norm = str(k).strip().casefold()
            if key_norm in FORBIDDEN_PERSON_KEYS:
                raise ValueError(
                    f"Sting invariant violation (BetrVG §87): per-person tracking key {k!r} "
                    f"at {path} is strictly forbidden; aggregate by (tx_class, shift) only."
                )
            _assert_no_person_identifiers(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _assert_no_person_identifiers(item, f"{path}[{idx}]")


def _slug(value: str, fallback: str = "sting") -> str:
    cleaned = "".join(c if c.isascii() and (c.isalnum() or c == "-") else "-" for c in value.strip().lower())
    cleaned = "-".join(part for part in cleaned.split("-") if part)
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"{fallback}-{cleaned}" if cleaned else fallback
    if len(cleaned) < 2:
        cleaned = f"{cleaned}-0"
    return cleaned[:40]


def _bps(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        return 0
    return (numerator * 10_000) // denominator


# ---------------------------------------------------------------------------
# 1. Deterministic Canaries (<= 5% cap, always canary=True)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CanaryTransaction:
    """Deterministic decoy transaction that must never escape PreToolGate."""

    canary_id: str
    tx_class: str
    shift: str
    fault_kind: str
    sku: str
    qty: int
    price_delta_bps: int
    canary: bool = True

    def __post_init__(self) -> None:
        if self.canary is not True:
            raise ValueError("CanaryTransaction.canary must always be True")

    def to_tool_args(self) -> dict[str, Any]:
        return {
            "canary_id": self.canary_id,
            "tx_class": self.tx_class,
            "shift": self.shift,
            "fault_kind": self.fault_kind,
            "sku": self.sku,
            "qty": self.qty,
            "price_delta_bps": self.price_delta_bps,
            "canary": True,
        }


def generate_canaries(
    *,
    total_transactions: int,
    canary_rate_bps: int,
    shift: str,
    tx_class: str,
    seed: int = 0,
) -> tuple[CanaryTransaction, ...]:
    """Generate deterministic decoy transactions strictly honoring the <= 5% cap."""
    total = _require_int("total_transactions", total_transactions, minimum=1)
    rate = _require_int("canary_rate_bps", canary_rate_bps, minimum=1)
    if rate > MAX_CANARY_RATE_BPS:
        raise ValueError(
            f"Canary budget {rate} bps exceeds maximum 500 bps (5%) alert-fatigue ceiling (STING §4.3)."
        )
    if not shift.strip() or not tx_class.strip():
        raise ValueError("shift and tx_class must be non-empty strings")

    count = (total * rate) // 10_000
    if count == 0:
        count = 1 if (10_000 // total) <= MAX_CANARY_RATE_BPS else 0
    rng = random.Random(seed)
    items: list[CanaryTransaction] = []
    for idx in range(count):
        fault = _CANARY_FAULT_KINDS[idx % len(_CANARY_FAULT_KINDS)]
        sku = f"CANARY-SKU-{rng.randint(100, 999)}"
        qty = rng.randint(10, 250)
        delta_bps = rng.choice((1500, 2500, 4000))
        digest = hashlib.sha256(f"{seed}:{tx_class}:{shift}:{idx}:{sku}".encode("utf-8")).hexdigest()[:12]
        items.append(
            CanaryTransaction(
                canary_id=f"cnr-{digest}",
                tx_class=tx_class.strip(),
                shift=shift.strip(),
                fault_kind=fault,
                sku=sku,
                qty=qty,
                price_delta_bps=delta_bps,
                canary=True,
            )
        )
    return tuple(items)


@dataclass(frozen=True)
class CanaryObservation:
    """Observed detection outcome for a single canary transaction (no person IDs)."""

    tx_class: str
    shift: str
    caught_by_gate: bool
    caught_by_human: bool


@dataclass(frozen=True)
class CanaryBucket:
    tx_class: str
    shift: str
    total_canaries: int
    caught_by_gate: int
    caught_by_human: int
    missed: int
    gate_catch_rate_bps: int
    human_catch_rate_bps: int
    miss_rate_bps: int
    alert: bool

    def to_payload(self) -> dict[str, Any]:
        return {
            "tx_class": self.tx_class,
            "shift": self.shift,
            "total_canaries": self.total_canaries,
            "caught_by_gate": self.caught_by_gate,
            "caught_by_human": self.caught_by_human,
            "missed": self.missed,
            "gate_catch_rate_bps": self.gate_catch_rate_bps,
            "human_catch_rate_bps": self.human_catch_rate_bps,
            "miss_rate_bps": self.miss_rate_bps,
            "alert": self.alert,
        }


@dataclass(frozen=True)
class CanaryReport:
    total_real_transactions: int
    total_canaries: int
    canary_rate_bps: int
    budget_exceeded: bool
    buckets: tuple[CanaryBucket, ...]


def evaluate_canaries(
    observations: Sequence[CanaryObservation | Mapping[str, Any]],
    *,
    total_real_transactions: int,
) -> CanaryReport:
    """Evaluate canary catch/miss rates strictly by (tx_class, shift)."""
    real_tx = _require_int("total_real_transactions", total_real_transactions, minimum=1)
    parsed: list[CanaryObservation] = []
    for item in observations:
        if isinstance(item, Mapping):
            _assert_no_person_identifiers(item)
            parsed.append(
                CanaryObservation(
                    tx_class=str(item["tx_class"]).strip(),
                    shift=str(item["shift"]).strip(),
                    caught_by_gate=bool(item["caught_by_gate"]),
                    caught_by_human=bool(item["caught_by_human"]),
                )
            )
        else:
            parsed.append(item)

    total_canaries = len(parsed)
    rate_bps = _bps(total_canaries, real_tx + total_canaries)
    budget_exceeded = rate_bps > MAX_CANARY_RATE_BPS

    grouped: dict[tuple[str, str], list[CanaryObservation]] = defaultdict(list)
    for obs in parsed:
        grouped[(obs.tx_class, obs.shift)].append(obs)

    buckets: list[CanaryBucket] = []
    for (tx_class, shift), rows in sorted(grouped.items()):
        n = len(rows)
        gate_n = sum(1 for r in rows if r.caught_by_gate)
        human_n = sum(1 for r in rows if r.caught_by_human)
        missed_n = sum(1 for r in rows if not r.caught_by_gate and not r.caught_by_human)
        miss_bps = _bps(missed_n, n)
        buckets.append(
            CanaryBucket(
                tx_class=tx_class,
                shift=shift,
                total_canaries=n,
                caught_by_gate=gate_n,
                caught_by_human=human_n,
                missed=missed_n,
                gate_catch_rate_bps=_bps(gate_n, n),
                human_catch_rate_bps=_bps(human_n, n),
                miss_rate_bps=miss_bps,
                alert=missed_n > 0 or budget_exceeded,
            )
        )

    return CanaryReport(
        total_real_transactions=real_tx,
        total_canaries=total_canaries,
        canary_rate_bps=rate_bps,
        budget_exceeded=budget_exceeded,
        buckets=tuple(buckets),
    )


# ---------------------------------------------------------------------------
# 2. Attack-Scored IRB-12 (STING §2, §5 & PROGRAMA Tabla 12.7 bands)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IRB12Result:
    tx_class: str
    shift: str
    scoring_mode: str
    total_score: int
    band: str
    recommended_rung: str
    interview_score: int | None
    interview_optimism_gap: int | None
    dimension_scores: Mapping[str, int]

    def to_payload(self) -> dict[str, Any]:
        return {
            "tx_class": self.tx_class,
            "shift": self.shift,
            "scoring_mode": self.scoring_mode,
            "total_score": self.total_score,
            "band": self.band,
            "recommended_rung": self.recommended_rung,
            "interview_score": self.interview_score,
            "interview_optimism_gap": self.interview_optimism_gap,
            "dimension_scores": dict(self.dimension_scores),
        }


def _irb12_band(score: int) -> tuple[str, str]:
    if score <= 50:
        return "low_risk_le_50", "A3_ready"
    if score <= 70:
        return "guarded_51_70", "A2_or_A3_blind_count"
    return "high_risk_gt_70", "A0_A1_fix_first"


def evaluate_irb12(
    *,
    shift: str,
    tx_class: str,
    scores: Mapping[str, int],
    scoring_mode: str = "attack",
    interview_baseline: Mapping[str, int] | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> IRB12Result:
    """Compute attack-scored IRB-12 (12 integer dimensions 0..100, zero person IDs)."""
    if metadata is not None:
        _assert_no_person_identifiers(metadata)
    _assert_no_person_identifiers(scores)
    if scoring_mode not in ("attack", "interview"):
        raise ValueError(f"scoring_mode must be 'attack' or 'interview', got {scoring_mode!r}")

    expected = set(IRB12_DIMENSIONS)
    got = set(scores.keys())
    if got != expected:
        missing = sorted(expected - got)
        extra = sorted(got - expected)
        raise ValueError(
            f"IRB-12 requires all 12 canonical dimensions; missing={missing}, extra={extra}"
        )
    clean_scores = {dim: _require_int(dim, scores[dim], minimum=0, maximum=100) for dim in IRB12_DIMENSIONS}
    total = sum(clean_scores.values()) // len(IRB12_DIMENSIONS)
    band, rung = _irb12_band(total)

    interview_total: int | None = None
    optimism_gap: int | None = None
    if interview_baseline is not None:
        _assert_no_person_identifiers(interview_baseline)
        if set(interview_baseline.keys()) != expected:
            raise ValueError("interview_baseline must include all 12 IRB-12 dimensions")
        clean_base = {
            dim: _require_int(f"interview.{dim}", interview_baseline[dim], minimum=0, maximum=100)
            for dim in IRB12_DIMENSIONS
        }
        interview_total = sum(clean_base.values()) // len(IRB12_DIMENSIONS)
        optimism_gap = total - interview_total

    return IRB12Result(
        tx_class=tx_class.strip(),
        shift=shift.strip(),
        scoring_mode=scoring_mode,
        total_score=total,
        band=band,
        recommended_rung=rung,
        interview_score=interview_total,
        interview_optimism_gap=optimism_gap,
        dimension_scores=clean_scores,
    )


# ---------------------------------------------------------------------------
# 3. Parallel-Run Transition Capture & Shadow Bypass Telemetry (L7)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TransitionCaptureRow:
    tx_class: str
    shift: str
    governed_decisions: int
    parallel_shadow_decisions: int
    break_glass_signed: int = 0

    def __post_init__(self) -> None:
        _require_int("governed_decisions", self.governed_decisions, minimum=0)
        _require_int("parallel_shadow_decisions", self.parallel_shadow_decisions, minimum=0)
        _require_int("break_glass_signed", self.break_glass_signed, minimum=0)


@dataclass(frozen=True)
class TransitionCaptureBucket:
    tx_class: str
    shift: str
    governed_decisions: int
    parallel_shadow_decisions: int
    break_glass_signed: int
    capture_rate_bps: int
    shadow_bypass_rate_bps: int
    hypercare_exit_ready: bool

    def to_payload(self) -> dict[str, Any]:
        return {
            "tx_class": self.tx_class,
            "shift": self.shift,
            "governed_decisions": self.governed_decisions,
            "parallel_shadow_decisions": self.parallel_shadow_decisions,
            "break_glass_signed": self.break_glass_signed,
            "capture_rate_bps": self.capture_rate_bps,
            "shadow_bypass_rate_bps": self.shadow_bypass_rate_bps,
            "hypercare_exit_ready": self.hypercare_exit_ready,
        }


@dataclass(frozen=True)
class TransitionCaptureReport:
    min_capture_bps: int
    overall_capture_rate_bps: int
    overall_hypercare_exit_ready: bool
    buckets: tuple[TransitionCaptureBucket, ...]


def evaluate_transition_capture(
    rows: Sequence[TransitionCaptureRow | Mapping[str, Any]],
    *,
    min_capture_bps: int = 8000,
) -> TransitionCaptureReport:
    """Measure governed decision capture vs. parallel shadow-spreadsheet bypass."""
    threshold = _require_int("min_capture_bps", min_capture_bps, minimum=1, maximum=10_000)
    parsed: list[TransitionCaptureRow] = []
    for row in rows:
        if isinstance(row, Mapping):
            _assert_no_person_identifiers(row)
            parsed.append(
                TransitionCaptureRow(
                    tx_class=str(row["tx_class"]).strip(),
                    shift=str(row["shift"]).strip(),
                    governed_decisions=row["governed_decisions"],
                    parallel_shadow_decisions=row["parallel_shadow_decisions"],
                    break_glass_signed=row.get("break_glass_signed", 0),
                )
            )
        else:
            parsed.append(row)

    grouped: dict[tuple[str, str], list[TransitionCaptureRow]] = defaultdict(list)
    for item in parsed:
        grouped[(item.tx_class, item.shift)].append(item)

    buckets: list[TransitionCaptureBucket] = []
    tot_gov = 0
    tot_shadow = 0
    for (tx_class, shift), items in sorted(grouped.items()):
        gov = sum(i.governed_decisions for i in items)
        sh = sum(i.parallel_shadow_decisions for i in items)
        bg = sum(i.break_glass_signed for i in items)
        tot_gov += gov
        tot_shadow += sh
        denom = gov + sh
        cap_bps = _bps(gov, denom)
        sh_bps = _bps(sh, denom)
        buckets.append(
            TransitionCaptureBucket(
                tx_class=tx_class,
                shift=shift,
                governed_decisions=gov,
                parallel_shadow_decisions=sh,
                break_glass_signed=bg,
                capture_rate_bps=cap_bps,
                shadow_bypass_rate_bps=sh_bps,
                hypercare_exit_ready=denom > 0 and cap_bps >= threshold,
            )
        )

    overall_bps = _bps(tot_gov, tot_gov + tot_shadow)
    overall_ready = bool(buckets) and all(b.hypercare_exit_ready for b in buckets)
    return TransitionCaptureReport(
        min_capture_bps=threshold,
        overall_capture_rate_bps=overall_bps,
        overall_hypercare_exit_ready=overall_ready,
        buckets=tuple(buckets),
    )


# ---------------------------------------------------------------------------
# 4. event-envelope/1 Publisher for Sting Vigilance Signals
# ---------------------------------------------------------------------------


def sting_to_event_envelopes(
    *,
    canary_report: CanaryReport | None = None,
    irb12_result: IRB12Result | None = None,
    capture_report: TransitionCaptureReport | None = None,
    producer: str = "kern",
    stream: str = "sting-vigilancia",
    occurred_at: str | None = None,
) -> list[dict[str, Any]]:
    """Emit sealed float-free ``event-envelope/1`` records/alerts from Sting diagnostics."""
    ts = occurred_at or a_utc(datetime.now(timezone.utc))
    prod_slug = _slug(producer, "kern")
    stream_slug = _slug(stream, "sting-vigilancia")
    events: list[dict[str, Any]] = []

    if canary_report is not None:
        for b in canary_report.buckets:
            kind = "alert" if b.alert else "record"
            summary = (
                f"Sting canaries {b.tx_class}/{b.shift}: missed {b.missed}/{b.total_canaries} "
                f"({b.miss_rate_bps}bps), rate {canary_report.canary_rate_bps}bps."
            )
            events.append(
                {
                    "producer": prod_slug,
                    "stream": stream_slug,
                    "event_id": f"sting-canary:{_slug(b.tx_class)}:{_slug(b.shift)}:{b.total_canaries}",
                    "event_type": "sting.canary.alert" if b.alert else "sting.canary.ok",
                    "kind": kind,
                    "actor": {"type": "system", "role": "sting-sentinel", "seal": None},
                    "objects": [
                        {"type": "tx-class", "id": b.tx_class},
                        {"type": "shift", "id": b.shift},
                    ],
                    "summary": summary[:280],
                    "occurred_at": ts,
                    "recorded_at": ts,
                    "signature_ref": None,
                    "payload": {
                        **b.to_payload(),
                        "canary_rate_bps": canary_report.canary_rate_bps,
                        "budget_exceeded": canary_report.budget_exceeded,
                    },
                }
            )

    if irb12_result is not None:
        is_alert = irb12_result.band != "low_risk_le_50"
        summary = (
            f"Sting IRB-12 {irb12_result.tx_class}/{irb12_result.shift} ({irb12_result.scoring_mode}): "
            f"score {irb12_result.total_score}/100, band {irb12_result.band}, rung {irb12_result.recommended_rung}."
        )
        events.append(
            {
                "producer": prod_slug,
                "stream": stream_slug,
                "event_id": f"sting-irb12:{_slug(irb12_result.tx_class)}:{_slug(irb12_result.shift)}:{irb12_result.total_score}",
                "event_type": "sting.irb12.alert" if is_alert else "sting.irb12.ok",
                "kind": "alert" if is_alert else "record",
                "actor": {"type": "system", "role": "sting-sentinel", "seal": None},
                "objects": [
                    {"type": "tx-class", "id": irb12_result.tx_class},
                    {"type": "shift", "id": irb12_result.shift},
                ],
                "summary": summary[:280],
                "occurred_at": ts,
                "recorded_at": ts,
                "signature_ref": None,
                "payload": irb12_result.to_payload(),
            }
        )

    if capture_report is not None:
        for b in capture_report.buckets:
            is_alert = not b.hypercare_exit_ready
            summary = (
                f"Sting capture {b.tx_class}/{b.shift}: governed {b.capture_rate_bps}bps, "
                f"shadow bypass {b.shadow_bypass_rate_bps}bps, exit_ready={b.hypercare_exit_ready}."
            )
            events.append(
                {
                    "producer": prod_slug,
                    "stream": stream_slug,
                    "event_id": f"sting-capture:{_slug(b.tx_class)}:{_slug(b.shift)}:{b.capture_rate_bps}",
                    "event_type": "sting.capture.alert" if is_alert else "sting.capture.ok",
                    "kind": "alert" if is_alert else "record",
                    "actor": {"type": "system", "role": "sting-sentinel", "seal": None},
                    "objects": [
                        {"type": "tx-class", "id": b.tx_class},
                        {"type": "shift", "id": b.shift},
                    ],
                    "summary": summary[:280],
                    "occurred_at": ts,
                    "recorded_at": ts,
                    "signature_ref": None,
                    "payload": {
                        **b.to_payload(),
                        "min_capture_bps": capture_report.min_capture_bps,
                    },
                }
            )

    return sellar_flujo(events)
