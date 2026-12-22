"""Minimal 2D-CODP archetype, origin/license, MRO queue contention, and control gate calibration."""

from __future__ import annotations

import math
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from decimal import Context, Decimal, ROUND_HALF_EVEN

from erp_control_seam.adapters.level0.p2p_assertions import CLEAN, NOT_EVALUABLE, VIOLATIONS
from erp_control_seam.adapters.money import MoneyError, parse_decimal_text
from erp_control_seam.autonomy import B_CIRCUIT_BREAKER
from erp_control_seam.charter import OperationEnvelope, SignedCharter, is_reserved_principal
from erp_control_seam.crypto import MAX_IRREVERSIBLE_TTL_SECONDS
from erp_control_seam.proofs import check_untrusted_ai_sod
from erp_control_seam.wire import RiskTier, Taint

EXACT_CTX = Context(prec=100, rounding=ROUND_HALF_EVEN)
VALID_STREAMS = frozenset({"MRO_BAYS", "MTS_PANOL", "ETO", "ATO"})
PURE_MRO_STREAMS = frozenset({"MRO_BAYS", "MTS_PANOL"})
VALID_CODP_CONFIGS = frozenset({"C", "H", "E", "G", "A", "D", "F", "B", "I"})
ETO_EXCLUSIVE_CONFIGS = frozenset({"C", "H", "E", "G"})

NON_DEGRADABLE_HARD_STOPS = frozenset({
    "TIER_IRREVERSIBLE",
    "UNTRUSTED_AI_WRITEBACK",
    "GL_CONSERVATION",
    "LICENSE_BOUNDARY",
    "ORIGIN_VMNO",
    "NON_NEGATIVE_DOMAIN_FIELD",
})
DEGRADABLE_FLOW_CONTROLS = frozenset({
    "FLOOR_WORKFLOW_PROMPT",
    "REVERSIBLE_IN_BAND_REVIEW",
    "COMPLETE_KIT_ADVISORY",
})
ALLOWED_METRIC_SCOPES = frozenset({"transaction_class", "shift", "order", "asset"})


def to_exact_decimal(value: object) -> Decimal:
    """Convert int/str/Decimal into exact Decimal, strictly refusing bool, float, and non-finite inputs."""
    if isinstance(value, (bool, float)):
        raise MoneyError("FLOAT_REFUSED", f"Exact decimal required, got {type(value).__name__}.")
    if isinstance(value, Decimal):
        num = value
    elif isinstance(value, int):
        num = Decimal(value)
    elif isinstance(value, str):
        num = parse_decimal_text(value)
    else:
        raise MoneyError("NUMBER_UNREADABLE", f"Cannot parse exact decimal from {value!r}.")
    if not num.is_finite():
        raise MoneyError("NUMBER_NOT_FINITE", f"Non-finite decimal refused: {value!r}.")
    return EXACT_CTX.plus(num)


def is_finite_real(value: object) -> bool:
    """Return True only for non-bool finite int/float scalars."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_valid_collection(value: object) -> bool:
    return isinstance(value, Collection) and not isinstance(value, (str, bytes, bytearray))


@dataclass(frozen=True)
class ArchetypeResult:
    status: str
    archetype: str | None
    reason: str | None = None
    eto_codp_grade: str | None = None
    ato_mapping_grade: str | None = None


def classify_archetype(
    streams: Collection[str],
    codp_configs: Collection[str] = (),
) -> ArchetypeResult:
    """Partition Pure MRO/Maestranza vs Mixed ETO/ATO/MTS/MRO preserving Pero & Cannas [D] vs ATO [I]."""
    if not _is_valid_collection(streams) or not _is_valid_collection(codp_configs):
        return ArchetypeResult(NOT_EVALUABLE, None, "UNKNOWN_OR_EMPTY_CODP_STREAMS")
    stream_set = {s.strip().upper() for s in streams if isinstance(s, str) and s.strip()}
    codp_set = {c.strip().upper() for c in codp_configs if isinstance(c, str) and c.strip()}
    if not stream_set or len(stream_set) != len(streams) or len(codp_set) != len(codp_configs):
        return ArchetypeResult(NOT_EVALUABLE, None, "UNKNOWN_OR_EMPTY_CODP_STREAMS")
    if not (stream_set <= VALID_STREAMS) or not (codp_set <= VALID_CODP_CONFIGS):
        return ArchetypeResult(NOT_EVALUABLE, None, "UNKNOWN_OR_EMPTY_CODP_STREAMS")
    if stream_set <= PURE_MRO_STREAMS:
        if codp_set:
            return ArchetypeResult(NOT_EVALUABLE, None, "INCONSISTENT_PURE_MRO_CODP")
        return ArchetypeResult(CLEAN, "PURE_MRO_MAESTRANZA")
    if "ETO" in stream_set:
        return ArchetypeResult(CLEAN, "MIXED_ETO_ATO_MTS_MRO", eto_codp_grade="D", ato_mapping_grade="I")
    if codp_set & ETO_EXCLUSIVE_CONFIGS:
        return ArchetypeResult(NOT_EVALUABLE, None, "INCONSISTENT_ATO_CODP")
    return ArchetypeResult(CLEAN, "MIXED_ATO_MTS_MRO", eto_codp_grade=None, ato_mapping_grade="I")


@dataclass(frozen=True)
class OriginLicenseResult:
    status: str
    reason: str
    territory: str | None = None
    vmno_ratio: Decimal | None = None


def check_origin_and_license(
    *,
    territory: str | None,
    allowed_territories: Collection[str],
    non_origin_value: Decimal | int | str | None,
    fob_value: Decimal | int | str | None,
    max_vmno: Decimal | int | str = Decimal("0.40"),
) -> OriginLicenseResult:
    """Enforce non-fungible territorial license and ACE 35 VMNO origin ceiling without division rounding."""
    vmno_limit = to_exact_decimal(max_vmno)
    if vmno_limit <= Decimal("0") or vmno_limit > Decimal("1"):
        raise ValueError("OUT_OF_RANGE_MAX_VMNO")
    if not _is_valid_collection(allowed_territories):
        return OriginLicenseResult(NOT_EVALUABLE, "TERRITORY_MISSING")
    terr = territory.strip().upper() if isinstance(territory, str) else ""
    allowed = {t.strip().upper() for t in allowed_territories if isinstance(t, str) and t.strip()}
    if not terr or not allowed:
        return OriginLicenseResult(NOT_EVALUABLE, "TERRITORY_MISSING")
    if terr not in allowed:
        return OriginLicenseResult(VIOLATIONS, "TERRITORY_LICENSE_VIOLATION", territory=terr)
    if non_origin_value is None or fob_value is None:
        return OriginLicenseResult(NOT_EVALUABLE, "ORIGIN_VALUE_MISSING", territory=terr)
    non_orig = to_exact_decimal(non_origin_value)
    fob = to_exact_decimal(fob_value)
    if fob <= Decimal("0") or non_orig < Decimal("0") or non_orig > fob:
        return OriginLicenseResult(NOT_EVALUABLE, "ORIGIN_VALUE_INVALID", territory=terr)
    ratio = EXACT_CTX.divide(non_orig, fob)
    if EXACT_CTX.multiply(vmno_limit, fob) < non_orig:
        return OriginLicenseResult(VIOLATIONS, "VMNO_ORIGIN_EXCEEDED", territory=terr, vmno_ratio=ratio)
    return OriginLicenseResult(CLEAN, "ORIGIN_AND_LICENSE_OK", territory=terr, vmno_ratio=ratio)


@dataclass(frozen=True)
class QueueClass:
    name: str
    priority: int
    arrival_rate: float
    service_rate: float
    cv_arrival: float
    cv_service: float
    setup_time: float = 0.0
    batch_size: int = 1


@dataclass(frozen=True)
class QueueContentionResult:
    status: str
    reason: str
    rho_effective: float | None = None
    availability: float | None = None
    wq_np: dict[str, float] | None = None
    w_pr: dict[str, float] | None = None


def _validate_queue_classes(classes: Sequence[QueueClass]) -> str | None:
    if not _is_valid_collection(classes) or not classes:
        return "INVALID_QUEUE_PARAMS"
    names: set[str] = set()
    priorities: set[int] = set()
    for item in classes:
        if not isinstance(item, QueueClass) or not isinstance(item.name, str) or not item.name.strip():
            return "INVALID_QUEUE_PARAMS"
        clean_name = item.name.strip()
        if clean_name in names:
            return "DUPLICATE_CLASS_NAME"
        names.add(clean_name)
        if not isinstance(item.priority, int) or isinstance(item.priority, bool):
            return "INVALID_QUEUE_PARAMS"
        if item.priority in priorities:
            return "DUPLICATE_PRIORITY_CLASS"
        priorities.add(item.priority)
        if not _valid_class_scalars(item):
            return "INVALID_QUEUE_PARAMS"
    return None


def _valid_class_scalars(item: QueueClass) -> bool:
    reals_pos = is_finite_real(item.arrival_rate) and is_finite_real(item.service_rate)
    reals_nonneg = (
        is_finite_real(item.cv_arrival)
        and is_finite_real(item.cv_service)
        and is_finite_real(item.setup_time)
    )
    batch_ok = isinstance(item.batch_size, int) and not isinstance(item.batch_size, bool) and item.batch_size >= 1
    return (
        reals_pos
        and reals_nonneg
        and batch_ok
        and item.arrival_rate > 0
        and item.service_rate > 0
        and item.cv_arrival >= 0
        and item.cv_service >= 0
        and item.setup_time >= 0
    )


def _validate_preemption_and_utils(
    mtbf: float | None,
    mttr: float | None,
    cv_r: float,
    base_t0: float | None,
    scalars_nonneg: tuple[float, ...],
    worker_util: float | None,
    machine_util: float | None,
    duration_expected_share: float,
) -> str | None:
    if any(not is_finite_real(x) or x < 0 for x in scalars_nonneg) or not is_finite_real(cv_r) or cv_r < 0:
        return "INVALID_QUEUE_PARAMS"
    if not is_finite_real(duration_expected_share) or not 0.0 <= duration_expected_share <= 1.0:
        return "INVALID_QUEUE_PARAMS"
    for util in (worker_util, machine_util):
        if util is not None and (not is_finite_real(util) or not 0.0 <= util <= 1.5):
            return "INVALID_QUEUE_PARAMS"
    if (mtbf is None) != (mttr is None):
        return "INVALID_PREEMPTION_PARAMS"
    if mtbf is not None and (
        not is_finite_real(mtbf)
        or not is_finite_real(mttr)
        or not is_finite_real(base_t0)
        or mtbf <= 0
        or mttr < 0
        or base_t0 <= 0
    ):
        return "INVALID_PREEMPTION_PARAMS"
    return None


def _check_capacity_abstention(
    aggregated_only: bool,
    dur_share: float,
    worker_util: float | None,
    machine_util: float | None,
) -> str | None:
    if aggregated_only or dur_share > 0.05:
        return "BACKFILLED_OR_AGGREGATED_CAPACITY"
    present = [u for u in (worker_util, machine_util) if u is not None]
    if (
        worker_util is not None
        and machine_util is not None
        and abs(worker_util - machine_util) >= 0.04
        and max(present) >= 0.85
    ):
        return "BACKFILLED_OR_AGGREGATED_CAPACITY"
    if present and max(present) >= 0.90:
        return "CONGESTION_PRICE_OR_ECO"
    return None


def _compute_effective_stats(
    ordered: list[QueueClass],
    mtbf: float | None,
    mttr: float | None,
    cv_r: float,
    base_t0: float | None,
) -> tuple[float, list[tuple[str, float, float, float, float]]] | None:
    avail = mtbf / (mtbf + mttr) if (mtbf is not None and mttr is not None) else 1.0
    if not math.isfinite(avail) or avail <= 0.0:
        return None
    stats: list[tuple[str, float, float, float, float]] = []
    for item in ordered:
        mean_nom = (1.0 / item.service_rate) + (item.setup_time / item.batch_size)
        e_s = mean_nom / avail
        if mtbf is not None and mttr is not None and base_t0 is not None and (1.0 - avail) > 0.0:
            c2_e = item.cv_service**2 + (1.0 + cv_r**2) * avail * (1.0 - avail) * (mttr / base_t0)
        else:
            c2_e = item.cv_service**2
        if not math.isfinite(e_s) or not math.isfinite(c2_e):
            return None
        stats.append((item.name.strip(), item.arrival_rate, e_s, item.cv_arrival**2, c2_e))
    return avail, stats


def _compute_priority_delays(
    stats: list[tuple[str, float, float, float, float]],
    ovh_rho: float,
) -> tuple[dict[str, float], dict[str, float]]:
    # ponytail: analytical steady-state Cobham/PR + Whitt arrival-CV scaling; switch to discrete sim at rho_eff >= 0.95.
    num_all = 0.5 * sum(lam * (1.0 + c2_e) * (e_s**2) for _, lam, e_s, _, c2_e in stats)
    wq_np: dict[str, float] = {}
    w_pr: dict[str, float] = {}
    sigma_prev = 0.0
    num_cum = 0.0
    for idx, (name, lam, e_s, c2_a, c2_e) in enumerate(stats):
        rho_k = lam * e_s
        ovh_above = ovh_rho if idx >= 1 else 0.0
        sigma_prev_eff = sigma_prev + ovh_above
        sigma_cur_eff = sigma_prev_eff + rho_k
        num_cum += 0.5 * lam * (1.0 + c2_e) * (e_s**2)
        cv_scale = (c2_a + c2_e) / (1.0 + c2_e)
        denom_np = (1.0 - sigma_prev_eff) * (1.0 - sigma_cur_eff)
        wq_np[name] = cv_scale * num_all / denom_np
        w_pr[name] = (sigma_prev_eff * e_s) / (1.0 - sigma_prev_eff) + cv_scale * num_cum / denom_np
        sigma_prev += rho_k
    return wq_np, w_pr


def evaluate_mro_contention(
    classes: Sequence[QueueClass],
    *,
    preemption_mtbf: float | None = None,
    preemption_mttr: float | None = None,
    preemption_cv_repair: float = 1.0,
    base_t0: float | None = None,
    preemption_rate: float = 0.0,
    setup_per_preemption: float = 0.0,
    repeat_rate: float = 0.0,
    repeat_loss_per_preemption: float = 0.0,
    worker_util: float | None = None,
    machine_util: float | None = None,
    duration_expected_share: float = 0.0,
    aggregated_only: bool = False,
) -> QueueContentionResult:
    """Compute Kleinrock/Boxma-Groenendijk MRO contention and enforce dual-resource utilization guards."""
    err = _validate_queue_classes(classes) or _validate_preemption_and_utils(
        preemption_mtbf,
        preemption_mttr,
        preemption_cv_repair,
        base_t0,
        (preemption_rate, setup_per_preemption, repeat_rate, repeat_loss_per_preemption),
        worker_util,
        machine_util,
        duration_expected_share,
    )
    if err:
        return QueueContentionResult(NOT_EVALUABLE, err)
    ordered = sorted(classes, key=lambda c: c.priority)
    computed = _compute_effective_stats(
        ordered, preemption_mtbf, preemption_mttr, preemption_cv_repair, base_t0
    )
    if computed is None:
        return QueueContentionResult(NOT_EVALUABLE, "INVALID_PREEMPTION_PARAMS")
    avail, stats = computed
    ovh_rho = preemption_rate * setup_per_preemption + repeat_rate * repeat_loss_per_preemption
    rho_eff = sum(lam * e_s for _, lam, e_s, _, _ in stats) + ovh_rho
    abstain = _check_capacity_abstention(aggregated_only, duration_expected_share, worker_util, machine_util)
    if abstain:
        return QueueContentionResult(NOT_EVALUABLE, abstain, rho_effective=rho_eff, availability=avail)
    if not math.isfinite(rho_eff) or rho_eff >= 1.0:
        return QueueContentionResult("OVERLOADED_UNSTABLE", "QUEUE_UNSTABLE_OVERLOAD", rho_eff, avail)
    if rho_eff >= 0.90:
        return QueueContentionResult(NOT_EVALUABLE, "CONGESTION_PRICE_OR_ECO", rho_eff, avail)
    wq_np, w_pr = _compute_priority_delays(stats, ovh_rho)
    if not all(math.isfinite(val) for val in (*wq_np.values(), *w_pr.values())):
        return QueueContentionResult("OVERLOADED_UNSTABLE", "QUEUE_UNSTABLE_OVERLOAD", rho_eff, avail)
    status = "F4_IDENTIFIABLE_REGIME" if rho_eff >= 0.50 else "LOW_LOAD_STABLE"
    reason = "LTS_SENSITIVITY_WINDOW" if rho_eff >= 0.50 else "SUB_LTS_STABLE"
    return QueueContentionResult(status, reason, rho_eff, avail, wq_np, w_pr)


@dataclass(frozen=True)
class ControlGateDecision:
    action: str
    reason: str
    regime: str
    t1_paused: bool
    llm_disabled: bool


def _classify_bypass_regime(bypass_b: float) -> tuple[bool, str, bool, bool, str]:
    if not is_finite_real(bypass_b) or bypass_b < 0.0:
        return False, "CIRCUIT_BREAKER", True, True, "INVALID_BYPASS_PRESSURE"
    if bypass_b < B_CIRCUIT_BREAKER:
        return True, "SUBCRITICAL", False, False, "SUBCRITICAL_ENFORCED"
    if bypass_b < 1.0:
        return True, "CIRCUIT_BREAKER", True, True, "CIRCUIT_BREAKER_SOFTENED"
    return True, "SUPERCRITICAL_BYPASS", True, True, "BYPASS_SUPERCRITICAL_CAPACITY_REQUIRED"


def _verify_ai_sod_binding(
    *,
    source_taint: Taint,
    charter: SignedCharter | None,
    envelope: OperationEnvelope | None,
    initiator_id: str | None,
    approver_clean: str,
    sod_override_reason: str | None,
) -> str | None:
    if (
        not isinstance(charter, SignedCharter)
        or not isinstance(envelope, OperationEnvelope)
        or not charter.require_sod_for_untrusted_ai
        or not charter.signers
        or approver_clean not in charter.signers
        or envelope not in charter.envelopes
    ):
        return "SOD_CHARTER_REQUIRED"
    if initiator_id is not None and not isinstance(initiator_id, str):
        return "SOD_INITIATOR_REQUIRED"
    if sod_override_reason is not None and not isinstance(sod_override_reason, str):
        return "SOD_SELF_APPROVAL_FORBIDDEN"
    initiator_clean = initiator_id.strip() if isinstance(initiator_id, str) else None
    sod_err = check_untrusted_ai_sod(
        charter=charter,
        envelope=envelope,
        source_taint=source_taint,
        initiator_id=initiator_clean,
        approver_id=approver_clean,
        sod_override_reason=sod_override_reason,
    )
    return None if sod_err is None else sod_err[0]


def _check_irreversible_or_ai_gate(
    *,
    control_type: str,
    risk_tier: RiskTier,
    source_taint: Taint,
    ttl_seconds: float | None,
    charter: SignedCharter | None,
    envelope: OperationEnvelope | None,
    initiator_id: str | None,
    approver_id: str | None,
    sod_override_reason: str | None,
) -> str | None:
    if control_type == "UNTRUSTED_AI_WRITEBACK" and source_taint != Taint.UNTRUSTED_AI:
        return "UNTRUSTED_AI_TAINT_MISMATCH"
    needs_gate = (
        control_type in {"TIER_IRREVERSIBLE", "UNTRUSTED_AI_WRITEBACK"}
        or risk_tier == RiskTier.IRREVERSIBLE
        or source_taint == Taint.UNTRUSTED_AI
    )
    if not needs_gate:
        return None
    if not isinstance(approver_id, str) or is_reserved_principal(approver_id):
        return "RESERVED_SIGNER_FORBIDDEN"
    if not is_finite_real(ttl_seconds) or ttl_seconds <= 0.0 or ttl_seconds > MAX_IRREVERSIBLE_TTL_SECONDS:
        return "TTL_EXCEEDS_120S"
    if source_taint == Taint.UNTRUSTED_AI or control_type == "UNTRUSTED_AI_WRITEBACK":
        return _verify_ai_sod_binding(
            source_taint=source_taint,
            charter=charter,
            envelope=envelope,
            initiator_id=initiator_id,
            approver_clean=approver_id.strip(),
            sod_override_reason=sod_override_reason,
        )
    return None


def calibrate_control_gate(
    *,
    control_type: str,
    metric_scope: str,
    bypass_b: float,
    risk_tier: RiskTier = RiskTier.REVERSIBLE_DRAFT,
    source_taint: Taint = Taint.TRUSTED_CORE,
    ttl_seconds: float | None = None,
    charter: SignedCharter | None = None,
    envelope: OperationEnvelope | None = None,
    initiator_id: str | None = None,
    approver_id: str | None = None,
    sod_override_reason: str | None = None,
) -> ControlGateDecision:
    """Calibrate Hard Stop vs Soft Warning under C_Hard_Stop_Calibration, B circuit breaker, TTL 120s, and LAW_5."""
    valid_b, regime, t1_paused, llm_disabled, soft_reason = _classify_bypass_regime(bypass_b)
    if not valid_b:
        return ControlGateDecision("BLOCK", soft_reason, regime, t1_paused, llm_disabled)
    if not isinstance(control_type, str) or control_type not in (NON_DEGRADABLE_HARD_STOPS | DEGRADABLE_FLOW_CONTROLS):
        return ControlGateDecision("BLOCK", "UNKNOWN_CONTROL_TYPE", regime, t1_paused, llm_disabled)
    if not isinstance(risk_tier, RiskTier) or not isinstance(source_taint, Taint):
        return ControlGateDecision("BLOCK", "INVALID_RISK_OR_TAINT", regime, t1_paused, llm_disabled)
    if not isinstance(metric_scope, str) or metric_scope not in ALLOWED_METRIC_SCOPES:
        return ControlGateDecision("BLOCK", "WORKER_SCORING_FORBIDDEN", regime, t1_paused, llm_disabled)
    block_reason = _check_irreversible_or_ai_gate(
        control_type=control_type,
        risk_tier=risk_tier,
        source_taint=source_taint,
        ttl_seconds=ttl_seconds,
        charter=charter,
        envelope=envelope,
        initiator_id=initiator_id,
        approver_id=approver_id,
        sod_override_reason=sod_override_reason,
    )
    if block_reason is not None:
        return ControlGateDecision("BLOCK", block_reason, regime, t1_paused, llm_disabled)
    if (
        control_type in NON_DEGRADABLE_HARD_STOPS
        or risk_tier == RiskTier.IRREVERSIBLE
        or source_taint == Taint.UNTRUSTED_AI
    ):
        return ControlGateDecision("HARD_STOP", "HARD_STOP_REQUIRED", regime, t1_paused, llm_disabled)
    if t1_paused:
        return ControlGateDecision("SOFT_WARNING", soft_reason, regime, t1_paused, llm_disabled)
    return ControlGateDecision("HARD_STOP", soft_reason, regime, t1_paused, llm_disabled)
