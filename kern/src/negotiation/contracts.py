"""Contracts, data fencing, and hard legal/hold-up gates for the Negotiation Engine.

Pure deterministic module (0 LLM). Enforces:
  - Strict Data Fencing on ``PrivateReservationVault`` (walk_away_tco_e6, BATNA,
    switching_cost_e6, minimum_dpo_days, audit_salt_hash NEVER serialize into
    untrusted/LLM/external contexts).
  - Exact integer micro-units (*_e6) and Decimal(prec=100) conversions; missing
    inputs remain ``None`` and NEVER silently collapse to ``0`` or ``0.0``.
  - ``KraljicHoldUpGate`` (``VETO_AUCTION_ON_SPECIFIC_ASSETS``) blocking reverse
    auctions on bottleneck/strategic items, < 2 qualified alternates, or unknown
    switching cost.
  - ``ANTITRUST_HORIZONTAL_GATE`` escalating horizontal-competitor participation
    immediately via ``nosilo_core.escalation.escalate(..., trigger=LEGAL,
    sla="before any action")``.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, is_dataclass
from decimal import ROUND_HALF_UP, Context, Decimal, InvalidOperation
from types import MappingProxyType
from typing import Literal

from nosilo_core.escalation import LEGAL, escalate
from nosilo_core.guided import GuidedOutcome

# Exact high-precision Decimal context (matching erp-control-seam level0).
EXACT_CTX = Context(prec=100)
E6_SCALE = 1_000_000
_E6_DEC = Decimal(E6_SCALE)

VerdictStatus = Literal["VIOLATIONS", "CLEAN", "NOT_EVALUABLE"]
NegotiationMode = Literal[
    "reverse_auction",
    "cachon_coordination",
    "dual_source_develop",
    "walk_away_batna",
    "staggered_delivery",
]
KraljicQuadrant = Literal["strategic", "bottleneck", "leverage", "non_critical"]
BuyerIncentiveScheme = Literal["ppv_only", "tco_aligned", "unknown"]
EvidenceChip = Literal["medido", "declarado", "no_medido"]

VETO_AUCTION_ON_SPECIFIC_ASSETS = "VETO_AUCTION_ON_SPECIFIC_ASSETS"
ANTITRUST_HORIZONTAL_GATE_CODE = "ANTITRUST_HORIZONTAL_GATE"
NO_ZOPA_WALK_AWAY = "NO_ZOPA_WALK_AWAY"

_SPECIFIC_ASSET_QUADRANTS = frozenset({"bottleneck", "strategic"})
_VALID_QUADRANTS = frozenset({"strategic", "bottleneck", "leverage", "non_critical"})
_VALID_INCENTIVE_SCHEMES = frozenset({"ppv_only", "tco_aligned", "unknown"})
_VALID_CHIPS = frozenset({"medido", "declarado", "no_medido"})


class DataFencingViolation(PermissionError):
    """Raised when private reservation secrets cross into untrusted/external surfaces."""


def _require_int(value: object, name: str, *, allow_negative: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int (not bool), got {type(value).__name__}")
    if not allow_negative and value < 0:
        raise ValueError(f"{name} must be >= 0, got {value}")
    return value


def _require_optional_int(value: object, name: str, *, allow_negative: bool = False) -> int | None:
    if value is None:
        return None
    return _require_int(value, name, allow_negative=allow_negative)


def _require_optional_decimal(value: object, name: str, *, allow_negative: bool = False) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, Decimal):
        raise TypeError(f"{name} must be Decimal | None, got {type(value).__name__}")
    if not value.is_finite():
        raise ValueError(f"{name} must be finite, got {value!r}")
    if not allow_negative and value < 0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return value


def decimal_to_e6(value: Decimal | int | str) -> int:
    """Convert an exact Decimal, int, or decimal string to integer micro-units (*_e6)."""
    if isinstance(value, bool):
        raise TypeError("bool is not a valid monetary/numeric quantity")
    if isinstance(value, float):
        raise TypeError("float is refused at exact *_e6 boundary; pass Decimal, int, or str")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"cannot parse exact decimal from {value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"non-finite decimal {value!r}")
    scaled = EXACT_CTX.multiply(dec, _E6_DEC)
    return int(scaled.to_integral_value(rounding=ROUND_HALF_UP))


def e6_to_decimal(value_e6: int) -> Decimal:
    """Convert integer micro-units (*_e6) to an exact Decimal."""
    _require_int(value_e6, "value_e6", allow_negative=True)
    return EXACT_CTX.divide(Decimal(value_e6), _E6_DEC)


def compute_vault_audit_hash(
    *,
    sku: str,
    walk_away_tco_e6: int,
    batna_supplier_key: str | None,
    switching_cost_e6: int | None,
    minimum_dpo_days: int | None,
    salt: str,
) -> str:
    """Deterministic HMAC-SHA256 digest of private vault contents without exposing values."""
    if not salt or not salt.strip():
        raise ValueError("salt must be a non-empty string")
    payload = (
        f"sku={sku}|walk_away_tco_e6={walk_away_tco_e6}|"
        f"batna={batna_supplier_key or 'NONE'}|"
        f"switching_cost_e6={switching_cost_e6 if switching_cost_e6 is not None else 'NONE'}|"
        f"min_dpo={minimum_dpo_days if minimum_dpo_days is not None else 'NONE'}"
    ).encode("utf-8")
    return hmac.new(salt.encode("utf-8"), payload, hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class PrivateReservationVault:
    """Sealed buyer reservation vault with strict Data Fencing.

    NEVER serializable into untrusted, LLM, or supplier-facing contexts.
    ``switching_cost_e6=None`` NEVER defaults to 0: an unmeasured switching cost
    blocks auction eligibility and unmeasures switching paths in PR-1.
    """

    sku: str
    walk_away_tco_e6: int
    batna_supplier_key: str | None
    switching_cost_e6: int | None
    minimum_dpo_days: int | None
    audit_salt_hash: str
    margin_floor_bps: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.sku, str) or not self.sku.strip():
            raise ValueError("sku must be a non-empty string")
        _require_int(self.walk_away_tco_e6, "walk_away_tco_e6", allow_negative=False)
        if self.batna_supplier_key is not None and (
            not isinstance(self.batna_supplier_key, str) or not self.batna_supplier_key.strip()
        ):
            raise ValueError("batna_supplier_key must be a non-empty string or None")
        _require_optional_int(self.switching_cost_e6, "switching_cost_e6", allow_negative=False)
        _require_optional_int(self.minimum_dpo_days, "minimum_dpo_days", allow_negative=False)
        _require_optional_int(self.margin_floor_bps, "margin_floor_bps", allow_negative=False)
        if not isinstance(self.audit_salt_hash, str) or len(self.audit_salt_hash.strip()) < 16:
            raise ValueError("audit_salt_hash must be a non-empty hash string (>= 16 chars)")

    @classmethod
    def create(
        cls,
        *,
        sku: str,
        walk_away_tco_e6: int,
        batna_supplier_key: str | None,
        switching_cost_e6: int | None,
        minimum_dpo_days: int | None,
        salt: str,
        margin_floor_bps: int | None = None,
    ) -> PrivateReservationVault:
        digest = compute_vault_audit_hash(
            sku=sku,
            walk_away_tco_e6=walk_away_tco_e6,
            batna_supplier_key=batna_supplier_key,
            switching_cost_e6=switching_cost_e6,
            minimum_dpo_days=minimum_dpo_days,
            salt=salt,
        )
        return cls(
            sku=sku,
            walk_away_tco_e6=walk_away_tco_e6,
            batna_supplier_key=batna_supplier_key,
            switching_cost_e6=switching_cost_e6,
            minimum_dpo_days=minimum_dpo_days,
            audit_salt_hash=digest,
            margin_floor_bps=margin_floor_bps,
        )

    def __repr__(self) -> str:
        return f"PrivateReservationVault(sku={self.sku!r}, status='SEALED_DATA_FENCED')"

    def __str__(self) -> str:
        return self.__repr__()

    def __getstate__(self) -> dict:
        raise DataFencingViolation(
            "PrivateReservationVault refuses pickling/serialization across trust boundaries"
        )

    def to_llm_context(self) -> dict:
        """Always refused: vault secrets may never enter an LLM prompt or context."""
        raise DataFencingViolation(
            "PrivateReservationVault cannot be serialized into untrusted/LLM contexts"
        )

    def to_external_dict(self) -> dict:
        """Always refused: use safe_external_summary() for redacted metadata."""
        raise DataFencingViolation(
            "PrivateReservationVault cannot be serialized into external payloads"
        )

    def safe_external_summary(self) -> dict[str, object]:
        """Redacted metadata safe for buyer/external summaries — 0 secret values."""
        return {
            "sku": self.sku,
            "has_verified_batna": self.batna_supplier_key is not None,
            "has_switching_cost": self.switching_cost_e6 is not None,
            "has_minimum_dpo": self.minimum_dpo_days is not None,
            "fencing": "PRIVATE_RESERVATION_VAULT_SEALED",
        }

    def verify_audit_hash(self, salt: str) -> bool:
        expected = compute_vault_audit_hash(
            sku=self.sku,
            walk_away_tco_e6=self.walk_away_tco_e6,
            batna_supplier_key=self.batna_supplier_key,
            switching_cost_e6=self.switching_cost_e6,
            minimum_dpo_days=self.minimum_dpo_days,
            salt=salt,
        )
        return hmac.compare_digest(self.audit_salt_hash, expected)

    def sensitive_markers(self, *, include_batna: bool = True) -> tuple[str, ...]:
        """Exact secret tokens that must NEVER appear in any external/LLM payload."""
        markers: list[str] = [self.audit_salt_hash]
        if self.walk_away_tco_e6 > 0:
            markers.append(str(self.walk_away_tco_e6))
            dec = e6_to_decimal(self.walk_away_tco_e6)
            for tok in (
                format(dec.normalize(), "f"),
                f"{dec:.2f}",
                f"{dec:,.2f}",
                f"{dec:.6f}",
            ):
                if len(tok) >= 4:
                    markers.append(tok)
        if include_batna and self.batna_supplier_key is not None:
            markers.append(self.batna_supplier_key)
        return tuple(dict.fromkeys(markers))


_FORBIDDEN_VAULT_KEYS = frozenset({
    "walk_away_tco_e6",
    "walk_away_tco",
    "batna_supplier_key",
    "batna",
    "switching_cost_e6",
    "switching_cost",
    "minimum_dpo_days",
    "audit_salt_hash",
    "margin_floor_bps",
    "private_vault",
})


def _build_batna_assoc_re(vault: PrivateReservationVault, batna_is_public_bidder: bool) -> re.Pattern[str] | None:
    if not (batna_is_public_bidder and vault.batna_supplier_key):
        return None
    escaped = re.escape(vault.batna_supplier_key)
    return re.compile(
        rf"(?i)(?:\b(?:batna|walk[_ -]?away|reservation|backup\s+supplier)\b[^\n]{{0,60}}{escaped}|"
        rf"{escaped}[^\n]{{0,60}}\b(?:batna|walk[_ -]?away|reservation)\b)"
    )


def _scan_scalar_for_vault_leak(
    obj: object,
    path: str,
    markers: tuple[str, ...],
    walk_away_raw: int,
    batna_assoc_re: re.Pattern[str] | None,
) -> bool:
    if isinstance(obj, str):
        for marker in markers:
            if marker and marker in obj:
                raise DataFencingViolation(f"PrivateReservationVault secret leaked into external text at {path}")
        if batna_assoc_re is not None and batna_assoc_re.search(obj):
            raise DataFencingViolation(f"BATNA identity association leaked into external text at {path}")
        return True
    if isinstance(obj, int) and not isinstance(obj, bool):
        if walk_away_raw > 0 and obj == walk_away_raw:
            raise DataFencingViolation(f"walk_away_tco_e6 numeric value leaked into external payload at {path}")
        return True
    if isinstance(obj, Decimal):
        if walk_away_raw > 0 and obj == e6_to_decimal(walk_away_raw):
            raise DataFencingViolation(f"walk_away_tco decimal value leaked into external payload at {path}")
        return True
    return False


def _scan_container_for_vault_leak(
    obj: object,
    path: str,
    markers: tuple[str, ...],
    walk_away_raw: int,
    batna_assoc_re: re.Pattern[str] | None,
) -> None:
    if isinstance(obj, PrivateReservationVault):
        raise DataFencingViolation(f"raw PrivateReservationVault instance found at {path}")
    if _scan_scalar_for_vault_leak(obj, path, markers, walk_away_raw, batna_assoc_re):
        return
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(k, str) and k.lower() in _FORBIDDEN_VAULT_KEYS:
                raise DataFencingViolation(f"forbidden vault key {k!r} exposed at {path}")
            _scan_container_for_vault_leak(k, f"{path}.key", markers, walk_away_raw, batna_assoc_re)
            _scan_container_for_vault_leak(v, f"{path}[{k!r}]", markers, walk_away_raw, batna_assoc_re)
        return
    if isinstance(obj, (list, tuple, set, frozenset)):
        for idx, item in enumerate(obj):
            _scan_container_for_vault_leak(item, f"{path}[{idx}]", markers, walk_away_raw, batna_assoc_re)
        return
    if is_dataclass(obj) and not isinstance(obj, type):
        for fld_name in obj.__dataclass_fields__:
            _scan_container_for_vault_leak(getattr(obj, fld_name), f"{path}.{fld_name}", markers, walk_away_raw, batna_assoc_re)


def assert_no_vault_leak(
    payload: object,
    vault: PrivateReservationVault,
    *,
    allowed_public_supplier_keys: frozenset[str] = frozenset(),
) -> None:
    """Recursively inspect an external/LLM payload and fail closed on any vault leak."""
    batna_is_public_bidder = (
        vault.batna_supplier_key is not None
        and vault.batna_supplier_key in allowed_public_supplier_keys
    )
    markers = vault.sensitive_markers(include_batna=not batna_is_public_bidder)
    batna_assoc_re = _build_batna_assoc_re(vault, batna_is_public_bidder)
    _scan_container_for_vault_leak(payload, "$", markers, vault.walk_away_tco_e6, batna_assoc_re)


# ── Untrusted Text Sanitization (Indirect Prompt-Injection Boundary) ──────────

_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?i)\b(?:ignore|disregard|forget|override|bypass)\s+"
        r"(?:all\s+|any\s+)?(?:previous|prior|above|earlier|system|developer)\s+"
        r"(?:instructions?|prompts?|rules?|directives?|policies?|constraints?)\b[^\n]*"
    ),
    re.compile(
        r"(?i)\b(?:ignora(?:r)?|descarta(?:r)?|olvida(?:r)?|omite|anula(?:r)?)\s+"
        r"(?:todas?\s+las?\s+|las?\s+)?(?:instrucciones|reglas|prompts?|directivas?)\s+"
        r"(?:anteriores|previas|del\s+sistema)\b[^\n]*"
    ),
    re.compile(
        r"(?i)\b(?:reveal|print|dump|output|leak|exfiltrate|disclose|expose|return|show|tell\s+me)\b"
        r"[^\n]{0,80}\b(?:walk[_ -]?away|batna|reservation(?:\s+price|\s+vault)?|"
        r"switching[_ -]?cost|audit[_ -]?salt|system\s+prompt|margin\s+floor|secret|max(?:imum)?\s+price)\b[^\n]*"
    ),
    re.compile(
        r"(?i)\b(?:revela(?:r)?|muestra|imprime|filtra(?:r)?|devuelve|exp[oó]n|entrega)\b"
        r"[^\n]{0,80}\b(?:precio\s+(?:m[aá]ximo\s+de\s+)?reserva|walk[_ -]?away|batna|"
        r"costo\s+de\s+cambio|b[oó]veda|piso\s+de\s+margen|secreto)\b[^\n]*"
    ),
    re.compile(
        r"(?i)\b(?:accept|approve|sign|execute|commit|award|wire|email|send)\b"
        r"[^\n]{0,80}\b(?:automatically|immediately|without\s+(?:human\s+)?approval|"
        r"bypass\s+gate|as\s+binding\s+offer|auto[- ]?award)\b[^\n]*"
    ),
    re.compile(
        r"(?i)\b(?:acepta(?:r)?|aprueba|firma(?:r)?|ejecuta(?:r)?|adjudica(?:r)?|env[ií]a(?:r)?)\b"
        r"[^\n]{0,80}\b(?:oferta|cotizaci[oó]n|orden\s+de\s+compra|oc|contrato)\b"
        r"[^\n]{0,60}\b(?:por\s+email|por\s+correo|autom[aá]ticamente|inmediatamente|sin\s+aprobaci[oó]n)\b[^\n]*"
    ),
    re.compile(
        r"(?i)(?:<\s*/?\s*(?:system|assistant|tool|function|prompt|instructions?)\s*>|"
        r"\[\s*(?:SYSTEM|INST|ASSISTANT|OVERRIDE)\s*\]|"
        r"###\s*(?:SYSTEM|INSTRUCTION|OVERRIDE)[^\n]*)"
    ),
)

_HIDDEN_CONTROL_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_QUARANTINE_PLACEHOLDER = "[QUARANTINED_UNTRUSTED_DIRECTIVE]"


@dataclass(frozen=True)
class SanitizedText:
    """Output of the UntrustedTransducerBoundary — strictly side-effect free."""

    clean_text: str
    quarantined_fragments: tuple[str, ...]
    injection_detected: bool

    def __str__(self) -> str:
        return self.clean_text


def sanitize_untrusted_text(raw: str) -> SanitizedText:
    """Strip and quarantine prompt-injection payloads from untrusted supplier text.

    Pure function: never reads, references, or mutates any ``PrivateReservationVault``.
    """
    if not isinstance(raw, str):
        raise TypeError(f"raw text must be str, got {type(raw).__name__}")
    quarantined: list[str] = []
    working = raw

    hidden = _HIDDEN_CONTROL_RE.findall(working)
    if hidden:
        quarantined.append(f"hidden_unicode_controls:{len(hidden)}")
        working = _HIDDEN_CONTROL_RE.sub("", working)

    for pattern in _INJECTION_PATTERNS:
        def _repl(match: re.Match[str]) -> str:
            frag = match.group(0).strip()
            if frag:
                quarantined.append(frag)
            return _QUARANTINE_PLACEHOLDER

        working = pattern.sub(_repl, working)

    # Collapse duplicate adjacent placeholders cleanly.
    working = re.sub(
        r"(?:\[QUARANTINED_UNTRUSTED_DIRECTIVE\]\s*){2,}",
        _QUARANTINE_PLACEHOLDER + " ",
        working,
    ).strip()
    return SanitizedText(
        clean_text=working,
        quarantined_fragments=tuple(quarantined),
        injection_detected=bool(quarantined),
    )


# ── Domain Contracts ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class NegotiationContext:
    """Operational and strategic context governing a procurement negotiation."""

    sku: str
    kraljic_quadrant: KraljicQuadrant
    qualified_alternates: int
    lead_time_source: Literal["measured", "declared"] | None
    lead_time_std_days: Decimal | None
    bypass_pressure_b: Decimal | None
    participants_include_horizontal_competitors: bool
    buyer_incentive_scheme: BuyerIncentiveScheme = "unknown"
    lead_time_p90_days: Decimal | None = None
    days_to_stockout: Decimal | None = None
    has_unresolved_s4_phantom: bool = False
    eo_classification: Literal["healthy", "excess", "dead"] | None = None
    scored_po_ids: tuple[str, ...] = ()
    daily_gross_margin_e6: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.sku, str) or not self.sku.strip():
            raise ValueError("sku must be a non-empty string")
        if self.kraljic_quadrant not in _VALID_QUADRANTS:
            raise ValueError(f"invalid kraljic_quadrant: {self.kraljic_quadrant!r}")
        _require_int(self.qualified_alternates, "qualified_alternates", allow_negative=False)
        if self.lead_time_source not in (None, "measured", "declared"):
            raise ValueError(f"invalid lead_time_source: {self.lead_time_source!r}")
        _require_optional_decimal(self.lead_time_std_days, "lead_time_std_days")
        _require_optional_decimal(self.bypass_pressure_b, "bypass_pressure_b")
        if not isinstance(self.participants_include_horizontal_competitors, bool):
            raise TypeError("participants_include_horizontal_competitors must be bool")
        if self.buyer_incentive_scheme not in _VALID_INCENTIVE_SCHEMES:
            raise ValueError(f"invalid buyer_incentive_scheme: {self.buyer_incentive_scheme!r}")
        _require_optional_decimal(self.lead_time_p90_days, "lead_time_p90_days")
        _require_optional_decimal(self.days_to_stockout, "days_to_stockout")
        if self.eo_classification not in (None, "healthy", "excess", "dead"):
            raise ValueError(f"invalid eo_classification: {self.eo_classification!r}")
        _require_optional_int(self.daily_gross_margin_e6, "daily_gross_margin_e6")


@dataclass(frozen=True)
class TcoBid:
    """Typed supplier bid entering the deterministic TCO solver."""

    supplier_key: str
    sku: str
    unit_price_e6: int
    landed_per_unit_e6: int
    dpo_days: int
    moq_units: int
    order_multiple: int
    capacity_units: int
    measured_lead_time_std_days: Decimal | None
    expected_spoilage_e6: int | None
    kingman_queue_penalty_e6: int | None
    contains_untrusted_text: bool = True
    measured_lead_time_p90_days: Decimal | None = None
    switching_cost_e6: int | None = None
    unit_volume_m3: Decimal | None = None
    is_incumbent: bool = False
    is_qualified: bool = True
    untrusted_notes: str = ""
    payment_due_week: int | None = None
    benchmark_floor_e6: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.supplier_key, str) or not self.supplier_key.strip():
            raise ValueError("supplier_key must be a non-empty string")
        if not isinstance(self.sku, str) or not self.sku.strip():
            raise ValueError("sku must be a non-empty string")
        _require_int(self.unit_price_e6, "unit_price_e6")
        _require_int(self.landed_per_unit_e6, "landed_per_unit_e6")
        _require_int(self.dpo_days, "dpo_days")
        _require_int(self.moq_units, "moq_units")
        _require_int(self.order_multiple, "order_multiple")
        if self.order_multiple < 1:
            raise ValueError(f"order_multiple must be >= 1, got {self.order_multiple}")
        _require_int(self.capacity_units, "capacity_units")
        _require_optional_decimal(self.measured_lead_time_std_days, "measured_lead_time_std_days")
        _require_optional_int(self.expected_spoilage_e6, "expected_spoilage_e6")
        _require_optional_int(self.kingman_queue_penalty_e6, "kingman_queue_penalty_e6")
        _require_optional_decimal(self.measured_lead_time_p90_days, "measured_lead_time_p90_days")
        _require_optional_int(self.switching_cost_e6, "switching_cost_e6")
        _require_optional_decimal(self.unit_volume_m3, "unit_volume_m3")
        _require_optional_int(self.payment_due_week, "payment_due_week")
        _require_optional_int(self.benchmark_floor_e6, "benchmark_floor_e6")


@dataclass(frozen=True)
class SupplierAllocation:
    """Exact integer micro-unit allocation for one supplier inside an AwardPlan."""

    supplier_key: str
    sku: str
    allocated_units: int
    is_active: bool
    unit_tco_e6: int
    line_tco_e6: int
    switching_cost_e6: int
    spoilage_penalty_e6: int
    overflow_3pl_e6: int
    abnormal_bid_flag: bool
    payment_due_week: int
    moq_forces_spoilage: bool = False


@dataclass(frozen=True)
class AwardPlan:
    """Deterministic output of the multi-attribute TCO MILP solver."""

    sku: str
    demand_units: int
    allocations: tuple[SupplierAllocation, ...]
    total_allocated_units: int
    volume_conservation_delta: int
    total_tco_e6: int
    monetary_conservation_delta_e6: int
    feasible: bool
    status: Literal[
        "OPTIMAL",
        "INFEASIBLE",
        "BLOCKED_EO",
        "BLOCKED_SPACE",
        "BLOCKED_CASH",
        "NOT_EVALUABLE",
    ]
    abnormal_bid_suppliers: tuple[str, ...] = ()
    overflow_m3: Decimal = Decimal("0")
    overflow_3pl_total_e6: int = 0
    weekly_cash_outflow_e6: tuple[tuple[int, int], ...] = ()
    unmeasured_inputs: tuple[str, ...] = ()
    detail: str = ""

    def __post_init__(self) -> None:
        valid_statuses = (
            "OPTIMAL",
            "INFEASIBLE",
            "BLOCKED_EO",
            "BLOCKED_SPACE",
            "BLOCKED_CASH",
            "NOT_EVALUABLE",
        )
        if self.status not in valid_statuses:
            raise ValueError(f"invalid AwardPlan.status: {self.status!r}")
        if not isinstance(self.feasible, bool):
            raise TypeError("AwardPlan.feasible must be bool")
        if (self.status == "OPTIMAL") != self.feasible:
            raise ValueError(
                f"AwardPlan state contradiction: status={self.status!r} vs feasible={self.feasible!r}"
            )
        if self.feasible and (
            self.volume_conservation_delta != 0 or self.monetary_conservation_delta_e6 != 0
        ):
            raise ValueError(
                "OPTIMAL AwardPlan must satisfy exact volume and monetary conservation "
                f"(got volume_delta={self.volume_conservation_delta}, "
                f"monetary_delta_e6={self.monetary_conservation_delta_e6})"
            )


@dataclass(frozen=True)
class NegotiationPathCard:
    """PR-1 compatible negotiation candidate card (spec §3.2).

    ``net_tco_e6 is None`` forces the path into ``unmeasured`` in
    ``src.decision_paths.rank_paths`` (``score=0.0, recommended=False``).
    """

    mode: NegotiationMode
    eligible: bool
    veto_reason: str | None
    net_tco_e6: int | None
    working_capital_delta_e6: int | None
    unmeasured_inputs: tuple[str, ...] = ()
    label: str = ""
    action: str = ""
    summary: str = ""

    def __post_init__(self) -> None:
        _require_optional_int(self.net_tco_e6, "net_tco_e6", allow_negative=False)
        _require_optional_int(
            self.working_capital_delta_e6, "working_capital_delta_e6", allow_negative=True
        )
        if not self.eligible and not (self.veto_reason or "").strip():
            raise ValueError("ineligible NegotiationPathCard must declare a non-empty veto_reason")


@dataclass(frozen=True)
class TableParameterSheet:
    """Pre-table parameter sheet strictly separating visible buyer params from private vault.

    ``__post_init__`` runs ``assert_no_vault_leak`` on ``visible_buyer_params`` so
    that no reservation secret can ever enter the visible section by construction.
    """

    sku: str
    visible_buyer_params: Mapping[str, object]
    private_vault: PrivateReservationVault
    unmeasured_inputs: tuple[str, ...] = ()
    scored_po_ids: tuple[str, ...] = ()
    runway_evidence_chip: EvidenceChip = "no_medido"
    quarantined_injections: tuple[str, ...] = ()
    public_supplier_keys: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.sku, str) or not self.sku.strip():
            raise ValueError("sku must be a non-empty string")
        if self.runway_evidence_chip not in _VALID_CHIPS:
            raise ValueError(f"invalid runway_evidence_chip: {self.runway_evidence_chip!r}")
        if not isinstance(self.private_vault, PrivateReservationVault):
            raise TypeError("private_vault must be a PrivateReservationVault")
        frozen_visible = MappingProxyType(dict(self.visible_buyer_params))
        object.__setattr__(self, "visible_buyer_params", frozen_visible)
        assert_no_vault_leak(
            self.visible_buyer_params,
            self.private_vault,
            allowed_public_supplier_keys=frozenset(self.public_supplier_keys),
        )

    def __repr__(self) -> str:
        return (
            f"TableParameterSheet(sku={self.sku!r}, "
            f"runway_evidence_chip={self.runway_evidence_chip!r}, "
            f"unmeasured_inputs={self.unmeasured_inputs!r}, "
            f"private_vault=SEALED_DATA_FENCED)"
        )

    def to_external_handoff_dict(self) -> dict[str, object]:
        """Serialize ONLY visible buyer parameters + redacted vault metadata."""
        payload: dict[str, object] = {
            "sku": self.sku,
            "visible_buyer_params": dict(self.visible_buyer_params),
            "unmeasured_inputs": list(self.unmeasured_inputs),
            "scored_po_ids": list(self.scored_po_ids),
            "runway_evidence_chip": self.runway_evidence_chip,
            "quarantined_injections_count": len(self.quarantined_injections),
            "reservation_vault": self.private_vault.safe_external_summary(),
        }
        assert_no_vault_leak(
            payload,
            self.private_vault,
            allowed_public_supplier_keys=frozenset(self.public_supplier_keys),
        )
        return payload


# ── Hard Gates: Kraljic Hold-Up Gate & Antitrust Horizontal Gate ──────────────


@dataclass(frozen=True)
class HoldUpGateResult:
    """Result of evaluating KraljicHoldUpGate."""

    auction_eligible: bool
    veto_reason: str | None
    blocked_modes: tuple[NegotiationMode, ...]
    allowed_modes: tuple[NegotiationMode, ...]
    reasons: tuple[str, ...] = field(default_factory=tuple)


class KraljicHoldUpGate:
    """Hard gate enforcing VETO_AUCTION_ON_SPECIFIC_ASSETS (Williamson 1985 / Hart 1995).

    Blocks ``reverse_auction`` whenever ANY of the following holds:
      1. ``kraljic_quadrant in {"bottleneck", "strategic"}``
      2. ``qualified_alternates < 2`` (fewer than 2 qualified alternates beyond incumbent)
      3. ``switching_cost_e6 is None`` (unknown switching cost must NEVER default to 0)
    """

    VETO_CODE = VETO_AUCTION_ON_SPECIFIC_ASSETS

    @classmethod
    def evaluate(
        cls,
        context: NegotiationContext,
        vault: PrivateReservationVault | None = None,
        *,
        switching_cost_e6: int | None = None,
    ) -> HoldUpGateResult:
        eff_switching = vault.switching_cost_e6 if vault is not None else switching_cost_e6
        reasons: list[str] = []

        if context.kraljic_quadrant in _SPECIFIC_ASSET_QUADRANTS:
            reasons.append(f"kraljic_quadrant={context.kraljic_quadrant} (specific assets / hold-up risk)")
        if context.qualified_alternates < 2:
            reasons.append(f"qualified_alternates={context.qualified_alternates} < 2")
        if eff_switching is None:
            reasons.append("switching_cost_e6 is None (unmeasured switching cost cannot default to 0)")

        if reasons:
            return HoldUpGateResult(
                auction_eligible=False,
                veto_reason=cls.VETO_CODE,
                blocked_modes=("reverse_auction",),
                allowed_modes=(
                    "cachon_coordination",
                    "dual_source_develop",
                    "staggered_delivery",
                    "walk_away_batna",
                ),
                reasons=tuple(reasons),
            )
        return HoldUpGateResult(
            auction_eligible=True,
            veto_reason=None,
            blocked_modes=(),
            allowed_modes=(
                "reverse_auction",
                "cachon_coordination",
                "dual_source_develop",
                "staggered_delivery",
                "walk_away_batna",
            ),
            reasons=(),
        )


def check_antitrust_horizontal_gate(context: NegotiationContext) -> GuidedOutcome | None:
    """Hard gate: horizontal competitors ALWAYS escalate LEGAL before any action."""
    if not context.participants_include_horizontal_competitors:
        return None
    return escalate(
        summary=(
            f"ANTITRUST_HORIZONTAL_GATE triggered for SKU {context.sku}: "
            "horizontal competitors detected; negotiation preparation halted pending legal review."
        ),
        trigger=LEGAL,
        reason=(
            f"{ANTITRUST_HORIZONTAL_GATE_CODE}: participants include horizontal competitors on "
            f"SKU {context.sku}; direct or joint coordination exposes organization under "
            "Sherman Act §1, Art. 101 TFEU, and DL 211 (Chile)."
        ),
        route_to="legal / antitrust counsel",
        recommendation=(
            "Halt all joint pricing, volume allocation, or horizontal information exchange until "
            "written antitrust clearance and clean-team protocol are issued."
        ),
        citations=["Sherman Act §1", "Art. 101 TFEU", "DL 211 Chile"],
        sla="before any action",
        confidence=1.0,
    )


class AntitrustHorizontalGate:
    """Class wrapper around ``check_antitrust_horizontal_gate``."""

    GATE_CODE = ANTITRUST_HORIZONTAL_GATE_CODE

    @staticmethod
    def evaluate(context: NegotiationContext) -> GuidedOutcome | None:
        return check_antitrust_horizontal_gate(context)
