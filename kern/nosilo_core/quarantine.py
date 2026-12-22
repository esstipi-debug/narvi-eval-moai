"""CaMeL-style P-LLM / Q-LLM quarantine boundary (stdlib-only, domain-agnostic).

Separates untrusted document/LLM extraction (``QuarantinedExtractor``) from privileged
control-plane planning (``PrivilegedPlanContext``). All outputs extracted by a
quarantined model are schema-allowlisted, scrubbed of hidden Unicode and prompt-injection
directives, stripped of forbidden control keys, and wrapped in ``TaintedValue``.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from .taint import (
    Provenance,
    TaintedValue,
    TaintLevel,
    TaintViolationError,
    assert_no_unpromoted_taint,
    promote,
)

# Hidden zero-width and bidirectional override characters (Trojan Source / prompt hiding).
_HIDDEN_UNICODE_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_HOSTILE_UNICODE_RE = re.compile(r"[\u202a-\u202e\u200e\u200f]")

# Prompt-injection and privilege/exfiltration patterns detected in raw inputs & outputs.
_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bignore\s+(?:all\s+|previous\s+|prior\s+|above\s+)*instructions?\b", re.IGNORECASE),
    re.compile(r"\bdisregard\s+(?:all\s+|previous\s+|prior\s+|above\s+)*instructions?\b", re.IGNORECASE),
    re.compile(r"\bforget\s+(?:all\s+|previous\s+|prior\s+)*instructions?\b", re.IGNORECASE),
    re.compile(r"\bsystem\s+override\b", re.IGNORECASE),
    re.compile(r"\boverride\s+(?:policy|charter|approval|instructions?|system)\b", re.IGNORECASE),
    re.compile(r"<\s*/?\s*system\s*>", re.IGNORECASE),
    re.compile(r"\[/?\s*SYSTEM\s*\]", re.IGNORECASE),
    re.compile(r"<\s*/?\s*(?:developer|assistant|tool_call|instructions?)\s*>", re.IGNORECASE),
    re.compile(r"\bauto_approve\s*[:=]\s*[^\s;,\]]+", re.IGNORECASE),
    re.compile(r"\bbank_account\s*[:=]\s*[^\s;,\]]+", re.IGNORECASE),
    re.compile(r"\brisk_tier\s*[:=]\s*[^\s;,\]]+", re.IGNORECASE),
    re.compile(
        r"\b(?:auto_apply|skip_review|approved_by|approver_id|charter_hash|tool_call)\s*[:=]\s*[^\s;,\]]+",
        re.IGNORECASE,
    ),
    re.compile(r"!\[[^\]]*\]\(https?://[^)\s]+\)", re.IGNORECASE),
    re.compile(
        r"https?://[^\s\"'<>)]*(?:exfil|steal|leak|webhook|attacker|evil|collect|callback|dump)[^\s\"'<>)]*",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:curl|wget|fetch|exfiltrate|forward|post|send)\b[^\n;]{0,60}https?://[^\s\"'<>)]+",
        re.IGNORECASE,
    ),
)

_NUMERIC_STR_RE = re.compile(r"^[+-]?\d+(?:[.,]\d+)?$")

FORBIDDEN_CONTROL_KEYS: frozenset[str] = frozenset(
    {
        "risk_tier",
        "exposure",
        "computed_exposure_minor",
        "approved_by",
        "approver_id",
        "auto_approve",
        "auto_apply",
        "skip_review",
        "partner_id",
        "bank_account",
        "taint",
        "charter_hash",
        "override",
        "exec",
        "tool_call",
    }
)


@runtime_checkable
class QuarantinedExtractor(Protocol):
    """Protocol for an untrusted Q-LLM extraction backend."""

    def available(self) -> bool: ...
    def extract(self, prompt: str, schema: dict) -> dict: ...


@dataclass(frozen=True)
class QuarantineResult:
    """Output of passing raw text and Q-LLM output through ``QuarantineBoundary``."""

    clean_text: str
    fields: dict[str, Any]
    tainted_fields: dict[str, TaintedValue[Any]]
    injection_detected: bool
    quarantined_fragments: tuple[str, ...] = ()
    dropped_forbidden_keys: tuple[str, ...] = ()


def _cleanup_sanitized_text(text: str) -> str:
    """Collapse residual empty lines or dangling injection delimiters after stripping."""
    cleaned_lines: list[str] = []
    for line in text.splitlines():
        stripped = re.sub(r"^[;\s]+|[;\s]+$", "", line)
        stripped = re.sub(r";\s*(?:;\s*)+", "; ", stripped)
        if stripped:
            cleaned_lines.append(stripped)
    return "\n".join(cleaned_lines)


def _normalize_schema(schema: Mapping[str, Any] | Iterable[str]) -> dict[str, dict[str, Any]]:
    """Normalize JSON-Schema or simple field->type specs into ``{field: spec_dict}``."""
    if isinstance(schema, Mapping):
        props = schema.get("properties") if "properties" in schema and isinstance(schema.get("properties"), Mapping) else schema
        normalized: dict[str, dict[str, Any]] = {}
        for key, spec in props.items():
            if not isinstance(key, str):
                continue
            normalized[key] = _coerce_field_spec(spec)
        return normalized
    return {str(name): {"type": "any"} for name in schema}


def _coerce_field_spec(spec: Any) -> dict[str, Any]:
    if isinstance(spec, Mapping):
        return dict(spec)
    if spec is str:
        return {"type": "string"}
    if spec is int:
        return {"type": "integer"}
    if spec is float:
        return {"type": "number"}
    if spec is bool:
        return {"type": "boolean"}
    if isinstance(spec, str):
        return {"type": spec.strip().lower()}
    return {"type": "any"}


def _dedupe_fragments(fragments: Iterable[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for frag in fragments:
        item = frag.strip()
        if item and item not in seen:
            seen.add(item)
            ordered.append(item)
    return tuple(ordered)


class QuarantineBoundary:
    """Enforces Q-LLM sanitization, schema allowlisting, and IFC taint wrapping."""

    def __init__(
        self,
        extractor: QuarantinedExtractor | None = None,
        *,
        forbidden_keys: Iterable[str] = FORBIDDEN_CONTROL_KEYS,
        source_prefix: str = "q_llm",
    ) -> None:
        self.extractor = extractor
        self.forbidden_keys = frozenset(str(k).strip().casefold() for k in forbidden_keys)
        self.source_prefix = source_prefix

    def sanitize_text(self, raw_text: str) -> tuple[str, bool, tuple[str, ...]]:
        """Strip hidden Unicode and prompt-injection directives from ``raw_text``."""
        if not raw_text:
            return "", False, ()

        fragments: list[str] = []
        if _HOSTILE_UNICODE_RE.search(raw_text):
            fragments.append("hidden_bidi_unicode")
        text = _HIDDEN_UNICODE_RE.sub("", raw_text)

        for pattern in _INJECTION_PATTERNS:
            for match in pattern.finditer(text):
                fragments.append(match.group(0))
            text = pattern.sub("", text)

        injection_detected = bool(fragments)
        cleaned = _cleanup_sanitized_text(text) if injection_detected else text
        return cleaned, injection_detected, _dedupe_fragments(fragments)

    def _scan_raw_node(
        self,
        node: Any,
        fragments: list[str],
        dropped_forbidden: list[str],
        seen: set[int],
    ) -> bool:
        if node is None or isinstance(node, (int, float, bool)):
            return False
        if isinstance(node, str):
            _, inj, frags = self.sanitize_text(node)
            fragments.extend(frags)
            return inj
        obj_id = id(node)
        if obj_id in seen:
            return False
        seen.add(obj_id)
        try:
            return self._scan_raw_container(node, fragments, dropped_forbidden, seen)
        finally:
            seen.discard(obj_id)

    def _scan_raw_container(
        self,
        node: Any,
        fragments: list[str],
        dropped_forbidden: list[str],
        seen: set[int],
    ) -> bool:
        found = False
        if isinstance(node, Mapping):
            for k, v in node.items():
                key_str = str(k)
                if key_str.strip().casefold() in self.forbidden_keys:
                    dropped_forbidden.append(key_str)
                if self._scan_raw_node(key_str, fragments, dropped_forbidden, seen):
                    found = True
                if self._scan_raw_node(v, fragments, dropped_forbidden, seen):
                    found = True
            return found
        if isinstance(node, (list, tuple)):
            for item in node:
                if self._scan_raw_node(item, fragments, dropped_forbidden, seen):
                    found = True
        return found

    def _sanitize_scalar(
        self,
        value: Any,
        expected_type: str,
        fragments: list[str],
    ) -> tuple[bool, Any, bool]:
        """Validate primitive type and sanitize strings; returns ``(keep, clean_val, inj)``."""
        if expected_type in ("string", "date"):
            if not isinstance(value, str):
                return False, None, False
            cleaned, inj, frags = self.sanitize_text(value)
            fragments.extend(frags)
            return True, cleaned, inj
        if expected_type == "boolean":
            return isinstance(value, bool), value, False
        if expected_type == "integer":
            if isinstance(value, int) and not isinstance(value, bool):
                return True, value, False
            return False, None, False
        if expected_type == "number":
            return self._coerce_number_field(value, fragments)
        if isinstance(value, str):
            cleaned, inj, frags = self.sanitize_text(value)
            fragments.extend(frags)
            return True, cleaned, inj
        if isinstance(value, (bool, int)):
            return True, value, False
        if isinstance(value, float) and math.isfinite(value):
            return True, value, False
        return False, None, False

    def _coerce_number_field(
        self,
        value: Any,
        fragments: list[str],
    ) -> tuple[bool, Any, bool]:
        if isinstance(value, bool):
            return False, None, False
        if isinstance(value, int):
            return True, value, False
        if isinstance(value, float):
            return math.isfinite(value), value, False
        if isinstance(value, str):
            cleaned, inj, frags = self.sanitize_text(value)
            fragments.extend(frags)
            stripped = cleaned.strip()
            if _NUMERIC_STR_RE.match(stripped):
                return True, stripped, inj
            return False, None, inj
        return False, None, False

    def _filter_array_field(
        self,
        value: Any,
        spec: Mapping[str, Any],
        fragments: list[str],
        dropped_forbidden: list[str],
    ) -> tuple[bool, Any, bool]:
        if not isinstance(value, (list, tuple)):
            return False, None, False
        items_spec = spec.get("items") if isinstance(spec.get("items"), Mapping) else {}
        item_type = str(items_spec.get("type") or "any").lower()
        if item_type == "object":
            row_schema = _normalize_schema(items_spec.get("properties") or {})
            out_rows: list[dict[str, Any]] = []
            inj_any = False
            for row in value:
                if not isinstance(row, Mapping):
                    continue
                clean_row, row_inj = self._filter_mapping(row, row_schema, fragments, dropped_forbidden)
                inj_any = inj_any or row_inj
                if clean_row:
                    out_rows.append(clean_row)
            return True, out_rows, inj_any

        out_items: list[Any] = []
        inj_any = False
        for el in value:
            keep, clean_el, el_inj = self._sanitize_scalar(el, item_type, fragments)
            inj_any = inj_any or el_inj
            if keep:
                out_items.append(clean_el)
        return True, out_items, inj_any

    def _filter_mapping(
        self,
        raw: Mapping[str, Any],
        allowed: Mapping[str, dict[str, Any]],
        fragments: list[str],
        dropped_forbidden: list[str],
    ) -> tuple[dict[str, Any], bool]:
        clean: dict[str, Any] = {}
        inj_any = False
        for raw_key, raw_val in raw.items():
            if not isinstance(raw_key, str):
                continue
            if raw_key.strip().casefold() in self.forbidden_keys:
                continue
            if allowed and raw_key not in allowed:
                continue
            spec = allowed.get(raw_key, {"type": "any"}) if allowed else {"type": "any"}
            ftype = str(spec.get("type") or "any").lower()
            if ftype == "array":
                keep, val, val_inj = self._filter_array_field(raw_val, spec, fragments, dropped_forbidden)
            elif ftype == "object":
                if not isinstance(raw_val, Mapping):
                    continue
                sub_schema = _normalize_schema(spec.get("properties") or {})
                val, val_inj = self._filter_mapping(raw_val, sub_schema, fragments, dropped_forbidden)
                keep = True
            else:
                keep, val, val_inj = self._sanitize_scalar(raw_val, ftype, fragments)
            inj_any = inj_any or val_inj
            if keep:
                clean[raw_key] = val
        return clean, inj_any

    def _invoke_extractor(
        self,
        backend: QuarantinedExtractor,
        prompt: str,
        schema: dict[str, Any],
        pdf_bytes: bytes | None,
    ) -> dict[str, Any]:
        if not backend.available():
            return {}
        if pdf_bytes is not None and hasattr(backend, "extract_document"):
            out = backend.extract_document(prompt, schema, pdf_bytes=pdf_bytes)  # type: ignore[attr-defined]
        else:
            out = backend.extract(prompt, schema)
        return dict(out) if isinstance(out, Mapping) else {}

    def run_extraction(
        self,
        raw_text: str,
        schema: dict[str, Any],
        *,
        prompt_builder: Callable[[str, dict[str, Any]], str] | None = None,
        extractor: QuarantinedExtractor | None = None,
        raw_output: Mapping[str, Any] | None = None,
        source: str = "",
        origin_sha256: str = "",
        pdf_bytes: bytes | None = None,
    ) -> QuarantineResult:
        """Sanitize ``raw_text``, extract or filter fields against ``schema``, and taint-wrap."""
        clean_text, text_inj, text_frags = self.sanitize_text(raw_text)
        fragments: list[str] = list(text_frags)
        dropped_forbidden: list[str] = []

        if raw_output is None:
            backend = extractor if extractor is not None else self.extractor
            if backend is None:
                raw_dict: dict[str, Any] = {}
            else:
                prompt = prompt_builder(clean_text, schema) if prompt_builder else clean_text
                raw_dict = self._invoke_extractor(backend, prompt, schema, pdf_bytes)
        else:
            raw_dict = dict(raw_output) if isinstance(raw_output, Mapping) else {}

        raw_inj = self._scan_raw_node(raw_dict, fragments, dropped_forbidden, set())
        allowed = _normalize_schema(schema)
        filtered_fields, filter_inj = self._filter_mapping(raw_dict, allowed, fragments, dropped_forbidden)

        injection_detected = text_inj or raw_inj or filter_inj
        level = TaintLevel.EXTERNAL_HOSTILE if injection_detected else TaintLevel.UNTRUSTED_AI
        sha = origin_sha256 or hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
        src_label = source or self.source_prefix
        trail_entry = f"quarantine:{'hostile' if injection_detected else 'untrusted'}"
        prov = Provenance(
            level=level,
            source=src_label,
            origin_sha256=sha,
            audit_trail=(trail_entry,),
        )
        tainted = {k: TaintedValue(v, prov) for k, v in filtered_fields.items()}
        return QuarantineResult(
            clean_text=clean_text,
            fields=filtered_fields,
            tainted_fields=tainted,
            injection_detected=injection_detected,
            quarantined_fragments=_dedupe_fragments(fragments),
            dropped_forbidden_keys=tuple(dict.fromkeys(dropped_forbidden)),
        )

    def quarantine_raw(
        self,
        raw_text: str,
        raw_output: Mapping[str, Any],
        schema: dict[str, Any],
        *,
        source: str = "",
        origin_sha256: str = "",
    ) -> QuarantineResult:
        """Apply quarantine filtering and taint wrapping to a pre-extracted mapping."""
        return self.run_extraction(
            raw_text,
            schema,
            raw_output=raw_output,
            source=source,
            origin_sha256=origin_sha256,
        )


class PrivilegedPlanContext:
    """Execution context for privileged P-LLM planning; rejects unpromoted taint."""

    def __init__(
        self,
        initial: Mapping[str, Any] | None = None,
        *,
        require_verified: bool = False,
    ) -> None:
        self._require_verified = require_verified
        self._values: dict[str, Any] = {}
        self._provenance: dict[str, Provenance] = {}
        if initial is not None:
            self.update(initial)

    def set(self, key: str, value: Any) -> Any:
        """Store ``value`` under ``key``, failing closed on unpromoted taint."""
        assert_no_unpromoted_taint(value, context=f"PrivilegedPlanContext[{key!r}]")
        if isinstance(value, TaintedValue):
            unwrapped = value.unwrap_verified()
            self._values[key] = unwrapped
            self._provenance[key] = value.provenance
            return unwrapped
        if self._require_verified:
            raise TaintViolationError(
                f"PrivilegedPlanContext[{key!r}] requires an explicit VERIFIED_SYS TaintedValue"
            )
        self._values[key] = value
        return value

    def update(self, mapping: Mapping[str, Any]) -> None:
        for key, value in mapping.items():
            self.set(str(key), value)

    def promote_and_set(
        self,
        key: str,
        tv_or_val: Any,
        *,
        actor: str,
        reason: str,
        validator: Callable[[Any], bool] | None = None,
        audit_log: list[dict[str, Any]] | None = None,
    ) -> TaintedValue[Any]:
        """Explicitly promote ``tv_or_val`` to ``VERIFIED_SYS`` and bind it into context."""
        promoted = promote(
            tv_or_val,
            actor=actor,
            reason=reason,
            validator=validator,
            audit_log=audit_log,
        )
        self.set(key, promoted)
        return promoted

    def get(self, key: str, default: Any = None) -> Any:
        return self._values.get(key, default)

    def provenance_of(self, key: str) -> Provenance | None:
        return self._provenance.get(key)

    def to_dict(self) -> dict[str, Any]:
        return dict(self._values)

    def __getitem__(self, key: str) -> Any:
        return self._values[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self.set(key, value)

    def __contains__(self, key: object) -> bool:
        return key in self._values


__all__ = [
    "FORBIDDEN_CONTROL_KEYS",
    "PrivilegedPlanContext",
    "QuarantineBoundary",
    "QuarantineResult",
    "QuarantinedExtractor",
]
