"""Deterministic outbound LLM egress guardrail (pure stdlib, fail-closed).

Inspects, redacts, or blocks outbound payloads before network transport to
external language-model providers. Enforces zero raw-value leakage into errors
or ``event-envelope/1`` audit records, deep normalization across JSON/Base64
layers and binary PDF attachments, and double-pass verify-after-redact checks.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from types import MappingProxyType
from typing import Any

from .sobre import a_utc, sellar_flujo
from .taint import TaintedValue, TaintLevel

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_REDACT_MARKER_RE = re.compile(r"^\[REDACTED:[a-z_]+:[A-Z0-9_]+\]$")
_REDACT_INLINE_RE = re.compile(r"\[REDACTED:[a-z_]+:[A-Z0-9_]+\]")

_CREDENTIAL_KEYS: frozenset[str] = frozenset(
    {
        "api_key",
        "x-api-key",
        "anthropic_api_key",
        "narvi_anthropic_api_key",
        "authorization",
        "auth_token",
        "secret",
        "password",
        "passwd",
        "private_key",
        "signing_key",
        "webhook_secret",
        "access_token",
        "refresh_token",
    }
)

_VAULT_KEYS: frozenset[str] = frozenset(
    {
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
        "reservation_price",
        "precio_reserva",
    }
)

_PRICING_KEYS: frozenset[str] = frozenset(
    {
        "unit_cost",
        "costo_unitario",
        "cost_per_unit",
        "supplier_price",
        "precio_proveedor",
        "landed_per_unit_e6",
        "unit_price",
        "unit_price_e6",
        "negotiated_unit_price_e6",
        "baseline_unit_price_e6",
        "unit_margin_e6",
        "margin",
        "margen",
        "gross_margin",
        "freight_minor",
        "lot_penalty_usd",
    }
)

_PII_KEYS: frozenset[str] = frozenset(
    {
        "rut",
        "dni",
        "tax_id",
        "email",
        "correo",
        "phone",
        "telefono",
        "celular",
        "mobile",
        "bank_account",
        "iban",
        "cuenta_bancaria",
    }
)

_DOLLAR = chr(36)
_CUR = rf"(?:USD|CLP|EUR|UF|\{_DOLLAR})"

_CRED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("CRED_API_KEY_PREFIX", re.compile(r"\b(?:sk-ant-|sk-proj-|sk-live-)[A-Za-z0-9_-]{8,}")),
    ("CRED_GH_TOKEN", re.compile(r"\bghp_[A-Za-z0-9]{16,}")),
    ("CRED_AWS_ACCESS_KEY", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("CRED_BEARER", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}")),
    ("CRED_JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
)

_PRICING_COST_RE = re.compile(
    rf"(?i)\b(?:unit\s+cost|costo\s+unitario|precio\s+unitario|"
    rf"precio\s+(?:de\s+|del\s+)?proveedor|supplier\s+price)\b"
    rf"(?:\s+(?:de|del|proveedor|unitario)){{0,3}}\s*[:=]?\s*"
    rf"(?:{_CUR}\s*\d[\d.,]*|\d[\d.,]*\s*(?:%|USD|CLP|EUR|UF|\{_DOLLAR})|\d[\d.,]*)"
)

_PRICING_MARGIN_RE = re.compile(
    rf"(?i)\b(?:margen(?:\s+(?:bruto|neto|de\s+proveedor))?|gross\s+margin|margin)\b"
    rf"\s*[:=]?\s*"
    rf"(?:{_CUR}\s*\d[\d.,]*|\d[\d.,]*\s*(?:%|USD|CLP|EUR|UF|\{_DOLLAR}))"
)

_CURRENCY_AMOUNT_RE = re.compile(
    rf"(?i)(?:{_CUR}\s*\d[\d.,]*|\b\d[\d.,]*\s*(?:USD|CLP|EUR|UF|pesos|d[oó]lares)\b)"
)

_RUT_LABELED_RE = re.compile(r"(?i)\bRUT\s*[:#]?\s*(\d{1,2}\.?\d{3}\.?\d{3}-[\dkK])(?![A-Za-z0-9])")
_RUT_UNLABELED_RE = re.compile(r"(?<![A-Za-z0-9-])(\d{1,2}\.?\d{3}\.?\d{3}-[\dkK])(?![A-Za-z0-9-])")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_CL_RE = re.compile(r"(?<!\d)\+56\s*9[\s.-]?\d{4}[\s.-]?\d{4}(?!\d)")
_PHONE_LABELED_RE = re.compile(
    r"(?i)\b(?:tel[eé]fono|fono|cel(?:ular)?|whatsapp|phone|mobile)\s*[:#]?\s*\+?[\d\s().-]{8,16}\d"
)

_BASE64_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9+/_-])([A-Za-z0-9+/]{16,}={0,2})(?![A-Za-z0-9+/=_-])")
_DIGIT_RE = re.compile(r"\d")


class SensitivityClass(str, Enum):
    """Data classes inspected before any payload leaves to an external model."""

    SUPPLIER_PRICING = "supplier_pricing"
    PII = "pii"
    PRIVATE_VAULT = "private_vault"
    CREDENTIALS = "credentials"
    UNVERIFIED_ATTACHMENT = "unverified_attachment"


class EgressAction(str, Enum):
    """Deterministic ordered gate decisions."""

    ALLOW = "ALLOW"
    REDACT = "REDACT"
    BLOCK = "BLOCK"


_ACTION_RANK: dict[EgressAction, int] = {
    EgressAction.ALLOW: 0,
    EgressAction.REDACT: 1,
    EgressAction.BLOCK: 2,
}


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _slug(value: str, fallback: str = "narvi") -> str:
    cleaned = "".join(c if c.isascii() and (c.isalnum() or c == "-") else "-" for c in value.strip().lower())
    cleaned = "-".join(part for part in cleaned.split("-") if part)
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"{fallback}-{cleaned}" if cleaned else fallback
    if len(cleaned) < 2:
        cleaned = f"{cleaned}-0"
    return cleaned[:40].rstrip("-") or fallback


def is_valid_cl_rut(candidate: str) -> bool:
    """Validate Chilean RUT via standard Modulo 11 check digit (series 2..7)."""
    cleaned = re.sub(r"[.\-\s]", "", str(candidate or "")).upper()
    if len(cleaned) < 8 or len(cleaned) > 9:
        return False
    body, check = cleaned[:-1], cleaned[-1]
    if not body.isdigit() or body.strip("0") == "":
        return False
    if check not in "0123456789K":
        return False
    total = 0
    mult = 2
    for ch in reversed(body):
        total += int(ch) * mult
        mult = 2 if mult == 7 else mult + 1
    rem = 11 - (total % 11)
    expected = "0" if rem == 11 else ("K" if rem == 10 else str(rem))
    return check == expected


@dataclass(frozen=True)
class EgressFinding:
    """Auditable egress detection record carrying zero raw values."""

    rule_id: str
    sensitivity_class: SensitivityClass
    action: EgressAction
    field_path: str
    value_sha256: str
    encoding_depth: int = 0
    redacted_token: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.rule_id, str) or not self.rule_id.strip():
            raise ValueError("EgressFinding.rule_id must be a non-empty string")
        if not isinstance(self.field_path, str) or not self.field_path.strip():
            raise ValueError("EgressFinding.field_path must be a non-empty string")
        if not isinstance(self.sensitivity_class, SensitivityClass):
            object.__setattr__(self, "sensitivity_class", SensitivityClass(self.sensitivity_class))
        if not isinstance(self.action, EgressAction):
            object.__setattr__(self, "action", EgressAction(self.action))
        if not isinstance(self.value_sha256, str) or not _HEX64_RE.match(self.value_sha256):
            raise ValueError("EgressFinding.value_sha256 must be 64 lowercase hex characters")
        if isinstance(self.encoding_depth, bool) or not isinstance(self.encoding_depth, int) or self.encoding_depth < 0:
            raise ValueError("EgressFinding.encoding_depth must be an integer >= 0")
        if self.action == EgressAction.REDACT and (
            not isinstance(self.redacted_token, str) or not self.redacted_token.strip()
        ):
            raise ValueError("EgressFinding.redacted_token is required when action == REDACT")


def _normalize_actions(raw: Mapping[SensitivityClass, EgressAction]) -> MappingProxyType[SensitivityClass, EgressAction]:
    normalized: dict[SensitivityClass, EgressAction] = {}
    for cls in SensitivityClass:
        val = raw.get(cls, EgressAction.BLOCK)
        normalized[cls] = val if isinstance(val, EgressAction) else EgressAction(val)
    return MappingProxyType(normalized)


def _normalize_hashes(items: Iterable[str]) -> frozenset[str]:
    clean: set[str] = set()
    for raw in items:
        h = str(raw).strip().lower()
        if not _HEX64_RE.match(h):
            raise ValueError(f"verified_attachment_sha256s entry must be 64 lowercase hex chars, got {raw!r}")
        clean.add(h)
    return frozenset(clean)


@dataclass(frozen=True)
class EgressPolicy:
    """Declarative immutable policy governing outbound LLM inspection."""

    policy_id: str
    class_actions: Mapping[SensitivityClass, EgressAction]
    forbidden_markers: tuple[str, ...] = ()
    verified_attachment_sha256s: frozenset[str] = frozenset()
    allow_unverified_attachments: bool = False
    block_all_currency_amounts: bool = False
    max_decode_depth: int = 3
    block_on_tainted_hostile: bool = True
    emit_audit_on_allow: bool = False
    allowed_numeric_keys: frozenset[str] = frozenset(
        {"sku", "product_id", "quantity", "qty", "lead_time_days", "days_since_last_sale", "max_tokens"}
    )

    def __post_init__(self) -> None:
        if not isinstance(self.policy_id, str) or not self.policy_id.strip():
            raise ValueError("EgressPolicy.policy_id must be a non-empty string")
        object.__setattr__(self, "policy_id", self.policy_id.strip())
        if not isinstance(self.class_actions, Mapping):
            raise TypeError("EgressPolicy.class_actions must be a Mapping")
        object.__setattr__(self, "class_actions", _normalize_actions(self.class_actions))
        markers = tuple(str(m).strip() for m in self.forbidden_markers if str(m).strip())
        object.__setattr__(self, "forbidden_markers", markers)
        object.__setattr__(self, "verified_attachment_sha256s", _normalize_hashes(self.verified_attachment_sha256s))
        if isinstance(self.max_decode_depth, bool) or not isinstance(self.max_decode_depth, int) or self.max_decode_depth < 1:
            raise ValueError("EgressPolicy.max_decode_depth must be an integer >= 1")
        allowed_keys = frozenset(str(k).strip().lower() for k in self.allowed_numeric_keys if str(k).strip())
        object.__setattr__(self, "allowed_numeric_keys", allowed_keys)

    def action_for(self, cls: SensitivityClass) -> EgressAction:
        return self.class_actions.get(cls, EgressAction.BLOCK)


_BLOCK_EXCEPT_PII: dict[SensitivityClass, EgressAction] = {
    SensitivityClass.CREDENTIALS: EgressAction.BLOCK,
    SensitivityClass.PRIVATE_VAULT: EgressAction.BLOCK,
    SensitivityClass.UNVERIFIED_ATTACHMENT: EgressAction.BLOCK,
    SensitivityClass.SUPPLIER_PRICING: EgressAction.BLOCK,
    SensitivityClass.PII: EgressAction.REDACT,
}

_ALL_BLOCK: dict[SensitivityClass, EgressAction] = {cls: EgressAction.BLOCK for cls in SensitivityClass}

STRICT_DEFAULT_POLICY = EgressPolicy(policy_id="strict-default", class_actions=_BLOCK_EXCEPT_PII)
DELIVERABLE_EGRESS_POLICY = EgressPolicy(policy_id="deliverable-strict", class_actions=_ALL_BLOCK)
NO_MONEY_TEXT_POLICY = EgressPolicy(
    policy_id="no-money-text",
    class_actions=_ALL_BLOCK,
    block_all_currency_amounts=True,
)
PII_REDACT_POLICY = EgressPolicy(policy_id="pii-redact", class_actions=_BLOCK_EXCEPT_PII)
DOCUMENT_EXTRACTION_POLICY = EgressPolicy(
    policy_id="document-extraction",
    class_actions=_BLOCK_EXCEPT_PII,
    allow_unverified_attachments=False,
)


def policy_with_verified_attachments(base: EgressPolicy, sha256s: Iterable[str]) -> EgressPolicy:
    """Return a derived policy registering additional verified SHA-256 attachment hashes."""
    merged = set(base.verified_attachment_sha256s) | _normalize_hashes(sha256s)
    return EgressPolicy(
        policy_id=base.policy_id,
        class_actions=base.class_actions,
        forbidden_markers=base.forbidden_markers,
        verified_attachment_sha256s=frozenset(merged),
        allow_unverified_attachments=base.allow_unverified_attachments,
        block_all_currency_amounts=base.block_all_currency_amounts,
        max_decode_depth=base.max_decode_depth,
        block_on_tainted_hostile=base.block_on_tainted_hostile,
        emit_audit_on_allow=base.emit_audit_on_allow,
        allowed_numeric_keys=base.allowed_numeric_keys,
    )


@dataclass(frozen=True)
class EgressVerdict:
    """Complete inspection verdict over an outbound LLM payload."""

    action: EgressAction
    policy_id: str
    provider_target: str
    findings: tuple[EgressFinding, ...]
    sanitized_payload: Any
    input_sha256: str
    output_sha256: str | None
    blocked_classes: tuple[SensitivityClass, ...]
    redacted_classes: tuple[SensitivityClass, ...]
    reason_codes: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.policy_id, str) or not self.policy_id.strip():
            raise ValueError("EgressVerdict.policy_id must be a non-empty string")
        if not isinstance(self.provider_target, str) or not self.provider_target.strip():
            raise ValueError("EgressVerdict.provider_target must be a non-empty string")
        if self.action == EgressAction.BLOCK:
            object.__setattr__(self, "sanitized_payload", None)
            object.__setattr__(self, "output_sha256", None)

    @property
    def allowed(self) -> bool:
        return self.action in (EgressAction.ALLOW, EgressAction.REDACT)

    def to_safe_dict(self) -> dict[str, Any]:
        """Serialize metadata and SHA-256 fingerprints with zero raw values."""
        return {
            "action": self.action.value,
            "policy_id": self.policy_id,
            "provider_target": self.provider_target,
            "finding_count": len(self.findings),
            "input_sha256": self.input_sha256,
            "output_sha256": self.output_sha256,
            "blocked_classes": [c.value for c in self.blocked_classes],
            "redacted_classes": [c.value for c in self.redacted_classes],
            "reason_codes": list(self.reason_codes),
            "findings": [
                {
                    "rule_id": f.rule_id,
                    "sensitivity_class": f.sensitivity_class.value,
                    "action": f.action.value,
                    "field_path": f.field_path,
                    "value_sha256": f.value_sha256,
                    "encoding_depth": f.encoding_depth,
                }
                for f in self.findings
            ],
        }


class EgressBlockedError(PermissionError):
    """Fail-closed error raised when outbound LLM payload violates policy."""

    def __init__(self, verdict: EgressVerdict) -> None:
        self.verdict = verdict
        paths = ", ".join(f"{f.rule_id}@{f.field_path}[{f.value_sha256[:12]}]" for f in verdict.findings[:5])
        super().__init__(
            f"LLM egress blocked by policy={verdict.policy_id!r} "
            f"target={verdict.provider_target!r} findings=[{paths}]"
        )


def _json_safe_repr(obj: Any) -> Any:
    if isinstance(obj, bytes):
        return f"<bytes:{hashlib.sha256(obj).hexdigest()[:16]}>"
    if isinstance(obj, TaintedValue):
        return {"tainted": obj.provenance.level.value, "value": obj.value}
    if hasattr(obj, "to_llm_context") or hasattr(obj, "sensitive_markers"):
        return f"<sealed:{type(obj).__name__}>"
    return f"<obj:{type(obj).__name__}>"


def _hash_payload(value: Any) -> str:
    dumped = json.dumps(value, default=_json_safe_repr, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return _sha256_text(dumped)


def _is_vault_object(obj: Any) -> bool:
    if obj is None or isinstance(obj, (str, bytes, int, float, bool, Mapping, list, tuple, set, frozenset, TaintedValue)):
        return False
    return callable(getattr(obj, "to_llm_context", None)) or callable(getattr(obj, "sensitive_markers", None))


def _is_redaction_marker(value: Any) -> bool:
    return isinstance(value, str) and bool(_REDACT_MARKER_RE.match(value))


def _scalar_has_numeric(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, str):
        return bool(_DIGIT_RE.search(value)) and not _is_redaction_marker(value)
    return False


def _make_finding(
    *,
    rule_id: str,
    cls: SensitivityClass,
    policy: EgressPolicy,
    path: str,
    raw_value: str,
    depth: int,
    force_block: bool = False,
) -> EgressFinding:
    action = EgressAction.BLOCK if force_block else policy.action_for(cls)
    token = f"[REDACTED:{cls.value}:{rule_id}]" if action == EgressAction.REDACT else None
    return EgressFinding(
        rule_id=rule_id,
        sensitivity_class=cls,
        action=action,
        field_path=path,
        value_sha256=_sha256_text(raw_value),
        encoding_depth=depth,
        redacted_token=token,
    )


def _has_forbidden_marker(text: str, marker: str) -> bool:
    return bool(marker) and marker.casefold() in text.casefold()


def _collect_text_matches(
    text: str,
    *,
    policy: EgressPolicy,
    schema_only: bool,
) -> list[tuple[str, SensitivityClass, str, tuple[int, int]]]:
    hits: list[tuple[str, SensitivityClass, str, tuple[int, int]]] = []
    for rule_id, pat in _CRED_PATTERNS:
        for m in pat.finditer(text):
            hits.append((rule_id, SensitivityClass.CREDENTIALS, m.group(0), m.span()))
    lowered = text.casefold()
    for marker in policy.forbidden_markers:
        if marker and marker.casefold() in lowered:
            idx = lowered.find(marker.casefold())
            hits.append(("VAULT_FORBIDDEN_MARKER", SensitivityClass.PRIVATE_VAULT, marker, (idx, idx + len(marker))))
    if schema_only:
        return hits
    _collect_pricing_matches(text, policy, hits)
    _collect_pii_matches(text, hits)
    return hits


def _collect_pricing_matches(
    text: str,
    policy: EgressPolicy,
    hits: list[tuple[str, SensitivityClass, str, tuple[int, int]]],
) -> None:
    for m in _PRICING_COST_RE.finditer(text):
        hits.append(("PRICING_COST_CONTEXT", SensitivityClass.SUPPLIER_PRICING, m.group(0), m.span()))
    for m in _PRICING_MARGIN_RE.finditer(text):
        hits.append(("PRICING_MARGIN_CONTEXT", SensitivityClass.SUPPLIER_PRICING, m.group(0), m.span()))
    if policy.block_all_currency_amounts:
        for m in _CURRENCY_AMOUNT_RE.finditer(text):
            hits.append(("PRICING_CURRENCY_AMOUNT", SensitivityClass.SUPPLIER_PRICING, m.group(0), m.span()))


def _collect_pii_matches(
    text: str,
    hits: list[tuple[str, SensitivityClass, str, tuple[int, int]]],
) -> None:
    seen_spans: set[tuple[int, int]] = set()
    for m in _RUT_LABELED_RE.finditer(text):
        span = m.span(1)
        seen_spans.add(span)
        hits.append(("PII_CL_RUT_LABELED", SensitivityClass.PII, m.group(1), span))
    for m in _RUT_UNLABELED_RE.finditer(text):
        span = m.span(1)
        if span not in seen_spans and is_valid_cl_rut(m.group(1)):
            hits.append(("PII_CL_RUT_MOD11", SensitivityClass.PII, m.group(1), span))
    for m in _EMAIL_RE.finditer(text):
        hits.append(("PII_EMAIL", SensitivityClass.PII, m.group(0), m.span()))
    for m in _PHONE_CL_RE.finditer(text):
        hits.append(("PII_PHONE", SensitivityClass.PII, m.group(0), m.span()))
    for m in _PHONE_LABELED_RE.finditer(text):
        hits.append(("PII_PHONE", SensitivityClass.PII, m.group(0), m.span()))


def _apply_redactions(text: str, replacements: Sequence[tuple[tuple[int, int], str]]) -> str:
    if not replacements:
        return text
    ordered = sorted(replacements, key=lambda item: (item[0][0], -(item[0][1] - item[0][0])))
    out: list[str] = []
    cursor = 0
    for (start, end), token in ordered:
        if start < cursor:
            continue
        out.append(text[cursor:start])
        out.append(token)
        cursor = end
    out.append(text[cursor:])
    return "".join(out)


def _decode_base64_utf8(token: str) -> str | None:
    if len(token) < 16 or len(token) % 4 != 0:
        return None
    try:
        raw = base64.b64decode(token, validate=True)
        decoded = raw.decode("utf-8")
    except Exception:
        return None
    if len(decoded.strip()) < 4:
        return None
    if not all(ch.isprintable() or ch in "\t\r\n" for ch in decoded):
        return None
    return decoded


def _is_document_block(node: Mapping[str, Any]) -> bool:
    src = node.get("source")
    return node.get("type") == "document" and isinstance(src, Mapping) and src.get("type") == "base64"


@dataclass
class _ScanContext:
    policy: EgressPolicy
    schema_paths: frozenset[str]
    findings: list[EgressFinding]
    pass2: bool = False


def _in_schema(path: str, schema_paths: frozenset[str]) -> bool:
    for root in schema_paths:
        pref = f"$.{root}"
        if path == pref or path.startswith(pref + ".") or path.startswith(pref + "["):
            return True
    return False


def _scan_base64_layers(
    text: str,
    *,
    path: str,
    depth: int,
    schema_only: bool,
    ctx: _ScanContext,
) -> None:
    for idx, m in enumerate(_BASE64_TOKEN_RE.finditer(text)):
        decoded = _decode_base64_utf8(m.group(1))
        if decoded is None:
            continue
        if depth >= ctx.policy.max_decode_depth:
            if decoded.lstrip().startswith(("{", "[")) or _BASE64_TOKEN_RE.search(decoded):
                ctx.findings.append(
                    _make_finding(
                        rule_id="MAX_DECODE_DEPTH_EXCEEDED",
                        cls=SensitivityClass.UNVERIFIED_ATTACHMENT,
                        policy=ctx.policy,
                        path=f"{path}#b64[{idx}]",
                        raw_value=m.group(1),
                        depth=depth,
                        force_block=True,
                    )
                )
            continue
        before = len(ctx.findings)
        _scan_node(decoded, path=f"{path}#b64[{idx}]", depth=depth + 1, schema_only=schema_only, ctx=ctx)
        # Fail-closed on violations buried in Base64 layers: upgrade REDACT -> BLOCK.
        for pos in range(before, len(ctx.findings)):
            f = ctx.findings[pos]
            if f.action != EgressAction.BLOCK:
                ctx.findings[pos] = EgressFinding(
                    rule_id=f.rule_id,
                    sensitivity_class=f.sensitivity_class,
                    action=EgressAction.BLOCK,
                    field_path=f.field_path,
                    value_sha256=f.value_sha256,
                    encoding_depth=f.encoding_depth,
                )


def _scan_nested_json_string(
    text: str,
    *,
    path: str,
    depth: int,
    schema_only: bool,
    ctx: _ScanContext,
) -> tuple[bool, Any]:
    stripped = text.strip()
    if not (stripped.startswith("{") or stripped.startswith("[")):
        return False, text
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return False, text
    if not isinstance(parsed, (dict, list)):
        return False, text
    if depth >= ctx.policy.max_decode_depth:
        ctx.findings.append(
            _make_finding(
                rule_id="MAX_DECODE_DEPTH_EXCEEDED",
                cls=SensitivityClass.UNVERIFIED_ATTACHMENT,
                policy=ctx.policy,
                path=f"{path}#json",
                raw_value=stripped,
                depth=depth,
                force_block=True,
            )
        )
        return True, None
    before = len(ctx.findings)
    sanitized = _scan_node(parsed, path=f"{path}#json", depth=depth + 1, schema_only=schema_only, ctx=ctx)
    if len(ctx.findings) == before:
        return True, text
    return True, json.dumps(sanitized, ensure_ascii=False)


def _scan_string(
    text: str,
    *,
    path: str,
    depth: int,
    schema_only: bool,
    ctx: _ScanContext,
) -> str:
    scan_text = _REDACT_INLINE_RE.sub(" ", text) if ctx.pass2 else text
    matches = _collect_text_matches(scan_text, policy=ctx.policy, schema_only=schema_only)
    replacements: list[tuple[tuple[int, int], str]] = []
    for rule_id, cls, raw_val, span in matches:
        finding = _make_finding(
            rule_id=rule_id,
            cls=cls,
            policy=ctx.policy,
            path=path,
            raw_value=raw_val,
            depth=depth,
            force_block=ctx.pass2,
        )
        ctx.findings.append(finding)
        if finding.action == EgressAction.REDACT and finding.redacted_token is not None:
            replacements.append((span, finding.redacted_token))

    cur_text = text if ctx.pass2 else _apply_redactions(text, replacements)
    if not ctx.pass2:
        is_json, json_sanitized = _scan_nested_json_string(
            cur_text, path=path, depth=depth, schema_only=schema_only, ctx=ctx
        )
        if is_json and json_sanitized is not None:
            cur_text = json_sanitized
        _scan_base64_layers(scan_text, path=path, depth=depth, schema_only=schema_only, ctx=ctx)
    return cur_text


def _inspect_binary_attachment(
    raw_bytes: bytes,
    *,
    declared_sha256: str | None,
    path: str,
    depth: int,
    ctx: _ScanContext,
) -> None:
    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    mismatch = declared_sha256 is not None and declared_sha256.strip().lower() != actual_sha
    unverified = not ctx.policy.allow_unverified_attachments and actual_sha not in ctx.policy.verified_attachment_sha256s
    if mismatch or unverified:
        ctx.findings.append(
            _make_finding(
                rule_id="UNVERIFIED_ATTACHMENT_BYTES",
                cls=SensitivityClass.UNVERIFIED_ATTACHMENT,
                policy=ctx.policy,
                path=path,
                raw_value=actual_sha,
                depth=depth,
                force_block=True,
            )
        )
    decoded_text = raw_bytes.decode("utf-8", errors="ignore")
    if decoded_text.strip():
        _scan_string(decoded_text, path=f"{path}:text", depth=depth + 1, schema_only=False, ctx=ctx)


def _scan_document_block(
    node: Mapping[str, Any],
    *,
    path: str,
    depth: int,
    ctx: _ScanContext,
) -> dict[str, Any]:
    src = node.get("source")
    data = src.get("data") if isinstance(src, Mapping) else None
    if not isinstance(data, str) or not data.strip():
        ctx.findings.append(
            _make_finding(
                rule_id="UNVERIFIED_ATTACHMENT_MALFORMED",
                cls=SensitivityClass.UNVERIFIED_ATTACHMENT,
                policy=ctx.policy,
                path=f"{path}.source.data",
                raw_value="missing-base64",
                depth=depth,
                force_block=True,
            )
        )
        return dict(node)
    try:
        raw_bytes = base64.b64decode(data, validate=True)
    except Exception:
        ctx.findings.append(
            _make_finding(
                rule_id="UNVERIFIED_ATTACHMENT_MALFORMED",
                cls=SensitivityClass.UNVERIFIED_ATTACHMENT,
                policy=ctx.policy,
                path=f"{path}.source.data",
                raw_value=data,
                depth=depth,
                force_block=True,
            )
        )
        return dict(node)
    _inspect_binary_attachment(raw_bytes, declared_sha256=None, path=f"{path}.source", depth=depth, ctx=ctx)
    return {k: (dict(v) if isinstance(v, Mapping) else v) for k, v in node.items()}


def _classify_key_rule(
    key_norm: str,
    val: Any,
    *,
    schema_only: bool,
    policy: EgressPolicy,
) -> tuple[str, SensitivityClass] | None:
    if key_norm in _CREDENTIAL_KEYS and val is not None and not _is_redaction_marker(val) and str(val).strip():
        return "CRED_KEY", SensitivityClass.CREDENTIALS
    if key_norm in _VAULT_KEYS and val is not None and not _is_redaction_marker(val):
        return "VAULT_KEY", SensitivityClass.PRIVATE_VAULT
    if schema_only:
        return None
    if key_norm in _PRICING_KEYS and key_norm not in policy.allowed_numeric_keys and _scalar_has_numeric(val):
        return "PRICING_KEY", SensitivityClass.SUPPLIER_PRICING
    if key_norm in _PII_KEYS and val is not None and not _is_redaction_marker(val) and str(val).strip():
        return "PII_KEY", SensitivityClass.PII
    return None


def _scan_mapping(
    node: Mapping[str, Any],
    *,
    path: str,
    depth: int,
    schema_only: bool,
    ctx: _ScanContext,
) -> dict[str, Any]:
    if not schema_only and _is_document_block(node):
        return _scan_document_block(node, path=path, depth=depth, ctx=ctx)
    sanitized: dict[str, Any] = {}
    for raw_key, val in node.items():
        key_str = str(raw_key)
        child_path = f"{path}.{key_str}"
        child_schema = schema_only or _in_schema(child_path, ctx.schema_paths)
        hit = _classify_key_rule(key_str.strip().lower(), val, schema_only=child_schema, policy=ctx.policy)
        if hit is not None:
            rule_id, cls = hit
            finding = _make_finding(
                rule_id=rule_id,
                cls=cls,
                policy=ctx.policy,
                path=child_path,
                raw_value=repr(val),
                depth=depth,
                force_block=ctx.pass2,
            )
            ctx.findings.append(finding)
            if (
                finding.action == EgressAction.REDACT
                and finding.redacted_token is not None
                and not isinstance(val, (Mapping, list, tuple))
            ):
                sanitized[raw_key] = finding.redacted_token
                continue
        sanitized[raw_key] = _scan_node(val, path=child_path, depth=depth, schema_only=child_schema, ctx=ctx)
    return sanitized


def _scan_tainted_value(
    node: TaintedValue[Any],
    *,
    path: str,
    depth: int,
    schema_only: bool,
    ctx: _ScanContext,
) -> Any:
    if node.provenance.level == TaintLevel.EXTERNAL_HOSTILE and ctx.policy.block_on_tainted_hostile:
        ctx.findings.append(
            _make_finding(
                rule_id="TAINT_EXTERNAL_HOSTILE",
                cls=SensitivityClass.UNVERIFIED_ATTACHMENT,
                policy=ctx.policy,
                path=path,
                raw_value=node.provenance.source,
                depth=depth,
                force_block=True,
            )
        )
        return None
    return _scan_node(node.value, path=f"{path}.value", depth=depth, schema_only=schema_only, ctx=ctx)


def _scan_scalar_number(
    val: int | float,
    *,
    path: str,
    depth: int,
    ctx: _ScanContext,
) -> int | float:
    rendered = str(val)
    for marker in ctx.policy.forbidden_markers:
        if len(marker) >= 4 and marker == rendered:
            ctx.findings.append(
                _make_finding(
                    rule_id="VAULT_NUMERIC_MARKER",
                    cls=SensitivityClass.PRIVATE_VAULT,
                    policy=ctx.policy,
                    path=path,
                    raw_value=rendered,
                    depth=depth,
                    force_block=True,
                )
            )
    return val


def _scan_node(
    node: Any,
    *,
    path: str,
    depth: int,
    schema_only: bool,
    ctx: _ScanContext,
) -> Any:
    if node is None or isinstance(node, bool):
        return node
    if isinstance(node, TaintedValue):
        return _scan_tainted_value(node, path=path, depth=depth, schema_only=schema_only, ctx=ctx)
    if _is_vault_object(node):
        ctx.findings.append(
            _make_finding(
                rule_id="VAULT_OBJECT_EXPOSED",
                cls=SensitivityClass.PRIVATE_VAULT,
                policy=ctx.policy,
                path=path,
                raw_value=type(node).__name__,
                depth=depth,
                force_block=True,
            )
        )
        return None
    if isinstance(node, bytes):
        _inspect_binary_attachment(node, declared_sha256=None, path=path, depth=depth, ctx=ctx)
        return node
    if isinstance(node, str):
        return _scan_string(node, path=path, depth=depth, schema_only=schema_only, ctx=ctx)
    if isinstance(node, (int, float)):
        return _scan_scalar_number(node, path=path, depth=depth, ctx=ctx)
    if isinstance(node, Mapping):
        return _scan_mapping(node, path=path, depth=depth, schema_only=schema_only, ctx=ctx)
    if isinstance(node, list):
        return [_scan_node(item, path=f"{path}[{i}]", depth=depth, schema_only=schema_only, ctx=ctx) for i, item in enumerate(node)]
    if isinstance(node, tuple):
        return [_scan_node(item, path=f"{path}[{i}]", depth=depth, schema_only=schema_only, ctx=ctx) for i, item in enumerate(node)]
    return node


def _aggregate_action(findings: Sequence[EgressFinding]) -> EgressAction:
    best = EgressAction.ALLOW
    for f in findings:
        if _ACTION_RANK[f.action] > _ACTION_RANK[best]:
            best = f.action
    return best


def evaluate_egress(
    payload: Any,
    *,
    policy: EgressPolicy = STRICT_DEFAULT_POLICY,
    provider_target: str = "external-llm",
    pdf_bytes: bytes | None = None,
    attachment_sha256: str | None = None,
    schema_paths: frozenset[str] = frozenset({"tools"}),
) -> EgressVerdict:
    """Deterministically inspect, optionally redact, or block an outbound payload."""
    target_clean = str(provider_target or "").strip() or "external-llm"
    input_hash = _hash_payload({"payload": payload, "pdf_sha256": hashlib.sha256(pdf_bytes).hexdigest() if pdf_bytes is not None else None})

    findings: list[EgressFinding] = []
    ctx = _ScanContext(policy=policy, schema_paths=schema_paths, findings=findings, pass2=False)
    if pdf_bytes is not None:
        _inspect_binary_attachment(pdf_bytes, declared_sha256=attachment_sha256, path="$.pdf_bytes", depth=0, ctx=ctx)
    sanitized = _scan_node(payload, path="$", depth=0, schema_only=False, ctx=ctx)

    action = _aggregate_action(findings)
    if action == EgressAction.REDACT:
        pass2_findings: list[EgressFinding] = []
        ctx2 = _ScanContext(policy=policy, schema_paths=schema_paths, findings=pass2_findings, pass2=True)
        _scan_node(sanitized, path="$", depth=0, schema_only=False, ctx=ctx2)
        if pass2_findings:
            findings.append(
                _make_finding(
                    rule_id="REDACT_RESIDUAL_DETECTED",
                    cls=pass2_findings[0].sensitivity_class,
                    policy=policy,
                    path=pass2_findings[0].field_path,
                    raw_value=pass2_findings[0].value_sha256,
                    depth=0,
                    force_block=True,
                )
            )
            action = EgressAction.BLOCK

    blocked_classes = tuple(dict.fromkeys(f.sensitivity_class for f in findings if f.action == EgressAction.BLOCK))
    redacted_classes = tuple(dict.fromkeys(f.sensitivity_class for f in findings if f.action == EgressAction.REDACT))
    reason_codes = tuple(dict.fromkeys(f.rule_id for f in findings))
    final_payload = None if action == EgressAction.BLOCK else sanitized
    out_hash = None if action == EgressAction.BLOCK else _hash_payload(final_payload)

    return EgressVerdict(
        action=action,
        policy_id=policy.policy_id,
        provider_target=target_clean,
        findings=tuple(findings),
        sanitized_payload=final_payload,
        input_sha256=input_hash,
        output_sha256=out_hash,
        blocked_classes=blocked_classes,
        redacted_classes=redacted_classes,
        reason_codes=reason_codes,
    )


_EVENT_ACTION_SLUG: dict[EgressAction, str] = {
    EgressAction.ALLOW: "allowed",
    EgressAction.REDACT: "redacted",
    EgressAction.BLOCK: "blocked",
}


def build_egress_audit_events(
    verdicts: Sequence[EgressVerdict],
    *,
    producer: str = "narvi-core",
    stream: str = "llm-egress",
    occurred_at: str | None = None,
    recorded_at: str | None = None,
) -> list[dict[str, Any]]:
    """Build and seal float-free ``event-envelope/1`` audit records with zero raw secrets."""
    prod_slug = _slug(producer, "narvi-core")
    stream_slug = _slug(stream, "llm-egress")
    ts = occurred_at or a_utc(datetime.now(timezone.utc))
    rec_ts = recorded_at or ts

    raw_events: list[dict[str, Any]] = []
    for idx, verdict in enumerate(verdicts, start=1):
        action_slug = _EVENT_ACTION_SLUG[verdict.action]
        kind = "record" if verdict.action == EgressAction.ALLOW else "alert"
        raw_events.append(
            {
                "producer": prod_slug,
                "stream": stream_slug,
                "event_id": (
                    f"egress:{_slug(verdict.policy_id, 'pol')}:{action_slug}:{idx}:{verdict.input_sha256[:12]}"
                )[:128],
                "event_type": f"governance.llm_egress.{action_slug}",
                "kind": kind,
                "actor": {"type": "system", "role": "llm-egress-gate", "seal": None},
                "objects": [
                    {"type": "llm_target", "id": verdict.provider_target},
                    {"type": "egress_policy", "id": verdict.policy_id},
                ],
                "summary": (
                    f"LLM egress {verdict.action.value} ({verdict.policy_id}) -> "
                    f"{verdict.provider_target}: {len(verdict.findings)} hallazgo(s)"
                )[:280],
                "occurred_at": ts,
                "recorded_at": rec_ts,
                "signature_ref": None,
                "payload": {
                    "policy_id": verdict.policy_id,
                    "provider_target": verdict.provider_target,
                    "action": verdict.action.value,
                    "input_sha256": verdict.input_sha256,
                    "output_sha256": verdict.output_sha256,
                    "finding_count": len(verdict.findings),
                    "blocked_classes": [c.value for c in verdict.blocked_classes],
                    "redacted_classes": [c.value for c in verdict.redacted_classes],
                    "reason_codes": list(verdict.reason_codes),
                    "findings": [
                        {
                            "rule_id": f.rule_id,
                            "sensitivity_class": f.sensitivity_class.value,
                            "action": f.action.value,
                            "field_path": f.field_path,
                            "value_sha256": f.value_sha256,
                            "encoding_depth": f.encoding_depth,
                        }
                        for f in verdict.findings
                    ],
                },
            }
        )
    return sellar_flujo(raw_events)


__all__ = [
    "DELIVERABLE_EGRESS_POLICY",
    "DOCUMENT_EXTRACTION_POLICY",
    "EgressAction",
    "EgressBlockedError",
    "EgressFinding",
    "EgressPolicy",
    "EgressVerdict",
    "NO_MONEY_TEXT_POLICY",
    "PII_REDACT_POLICY",
    "STRICT_DEFAULT_POLICY",
    "SensitivityClass",
    "build_egress_audit_events",
    "evaluate_egress",
    "is_valid_cl_rut",
    "policy_with_verified_attachments",
]
