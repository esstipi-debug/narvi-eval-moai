"""Logistics document reader (capability M16).

Extracts the high-value fields defined in ``doc_schemas`` from a logistics document
using a pluggable, LLMProvider-shaped model: Claude (PDF + citations) when an
``ANTHROPIC_API_KEY`` and the SDK are present, an inert fallback otherwise. The model
is injected, so the whole reader is exercised credential-free with a stub.

Architecture note: this is engine-layer code, so it must not statically depend on the
agent layer. The default model is fetched via a *lazy* import of ``nosilo_core.llm`` and
any object with ``available()``/``extract()`` (the ``DocModel`` shape) can be injected.
When no model is available - or required fields are missing - ``extraction_outcome``
maps the result to a never-unprotected manual-entry handoff (Guided Execution Layer).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field, replace
from typing import Protocol, runtime_checkable

from nosilo_core.egress_gate import (
    DOCUMENT_EXTRACTION_POLICY,
    EgressBlockedError,
    EgressPolicy,
    policy_with_verified_attachments,
)
from nosilo_core.guided import GuidedOutcome, HandoffPacket, as_executed, as_handoff
from nosilo_core.quarantine import QuarantineBoundary
from nosilo_core.taint import TaintedValue, TaintLevel
from src.doc_identifiers import is_placeholder_garbage

from .doc_schemas import DocField, DocSchema, get_doc_schema, required_fields

# Sidecar key a model may use to return per-field provenance alongside the values.
_CITATIONS_KEY = "_citations"


@runtime_checkable
class DocModel(Protocol):
    """The slice of LLMProvider the reader needs (nosilo_core.llm.LLMProvider fits)."""

    def available(self) -> bool: ...
    def extract(self, prompt: str, schema: dict) -> dict: ...


@dataclass(frozen=True)
class DocExtraction:
    """The structured result of reading one document against its schema."""

    doc_type: str
    fields: dict
    missing_required: tuple[str, ...]
    citations: dict = field(default_factory=dict)
    from_model: bool = True  # False when no model was available (pure manual entry needed)
    taint: str = "UNTRUSTED_AI"
    source_sha256: str = ""
    extraction_mode: str = "text"
    tainted_fields: dict = field(default_factory=dict)
    injection_detected: bool = False
    quarantined_fragments: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.missing_required


def build_extraction_prompt(schema: DocSchema, document_text: str) -> str:
    """Compose the extraction instruction for one document type."""
    lines = [
        f"You are reading a {schema.title}. Extract the following fields from the document "
        "verbatim; leave a field out if it is not present or illegible (do not guess or emit 'N/A' or '???').",
        "Fields:",
    ]
    for f in schema.fields:
        tag = " (required)" if f.required else ""
        desc = f" - {f.description}" if f.description else ""
        lines.append(f"- {f.name}{tag}{desc}")
    if schema.notes:
        lines.append(f"Notes: {schema.notes}")
    lines += ["", "Document:", document_text]
    return "\n".join(lines)


def _field_schema(f: DocField) -> dict:
    """Map ``DocField.field_type`` to typed JSON Schema instead of collapsing all fields to string."""
    if f.field_type == "lines":
        return {
            "type": "array",
            "description": f.description,
            "items": {
                "type": "object",
                "properties": {
                    "sku": {"type": "string"},
                    "description": {"type": "string"},
                    "qty": {"type": "number"},
                    "unit_price": {"type": "number"},
                    "line_total": {"type": "number"},
                    "cartons": {"type": "number"},
                    "gross_weight": {"type": "number"},
                    "net_weight": {"type": "number"},
                    "cbm": {"type": "number"},
                    "hs_code": {"type": "string"},
                },
            },
        }
    if f.field_type == "string_list":
        return {
            "type": "array",
            "description": f.description,
            "items": {"type": "string"},
        }
    if f.field_type == "number":
        return {"type": "number", "description": f.description}
    return {"type": "string", "description": f.description}


def _schema_dict(schema: DocSchema) -> dict:
    """A typed JSON-schema view of the doc fields for the model's extract() call."""
    return {
        "type": "object",
        "properties": {f.name: _field_schema(f) for f in schema.fields},
        "required": list(required_fields(schema)),
    }


def _clean_line_dict(item: dict) -> dict:
    cleaned: dict = {}
    for lk, lv in item.items():
        if lv is None:
            continue
        if isinstance(lv, str) and is_placeholder_garbage(lv):
            continue
        cleaned[lk] = lv
    return cleaned


def _clean(raw: dict, schema: DocSchema) -> tuple[dict, dict]:
    """Keep only known, non-empty, non-placeholder field values; split out citations."""
    field_map = {f.name: f for f in schema.fields}
    citations = {k: c for k, c in dict(raw.get(_CITATIONS_KEY) or {}).items() if k in field_map}
    fields: dict = {}
    for k, v in raw.items():
        if k == _CITATIONS_KEY or k not in field_map:
            continue
        if v is None or is_placeholder_garbage(v):
            continue
        fspec = field_map[k]
        if fspec.field_type == "string_list" and isinstance(v, (list, tuple)):
            items = [str(el).strip() for el in v if el is not None and not is_placeholder_garbage(el)]
            if not items:
                continue
            fields[k] = items
            continue
        if fspec.field_type == "lines" and isinstance(v, (list, tuple)):
            rows = [_clean_line_dict(row) for row in v if isinstance(row, dict)]
            rows = [r for r in rows if r]
            if not rows:
                continue
            fields[k] = rows
            continue
        fields[k] = v
    return fields, citations


def _sanitize_citations(
    raw_citations: object,
    field_map: dict[str, DocField],
    boundary: QuarantineBoundary,
) -> tuple[dict, bool, tuple[str, ...]]:
    if not isinstance(raw_citations, dict):
        return {}, False, ()
    citations: dict = {}
    inj_any = False
    frags: list[str] = []
    for key, val in raw_citations.items():
        if key not in field_map:
            continue
        if isinstance(val, str):
            clean_val, inj, val_frags = boundary.sanitize_text(val)
            inj_any = inj_any or inj
            frags.extend(val_frags)
            citations[key] = clean_val
        else:
            citations[key] = val
    return citations, inj_any, tuple(dict.fromkeys(frags))


def _sync_tainted_fields(
    fields: dict,
    q_tainted: dict[str, TaintedValue],
    injection_detected: bool,
) -> dict[str, TaintedValue]:
    synced: dict[str, TaintedValue] = {}
    for key, val in fields.items():
        tv = q_tainted[key]
        prov = tv.provenance
        if injection_detected and prov.level != TaintLevel.EXTERNAL_HOSTILE:
            prov = replace(prov, level=TaintLevel.EXTERNAL_HOSTILE)
        synced[key] = TaintedValue(val, prov) if tv.value != val or tv.provenance != prov else tv
    return synced


def _doc_egress_policy(*, pdf_bytes: bytes | None = None, source_sha256: str = "") -> EgressPolicy:
    digest = source_sha256.strip().lower()
    if pdf_bytes is not None and digest:
        actual = hashlib.sha256(pdf_bytes).hexdigest()
        if digest == actual:
            return policy_with_verified_attachments(DOCUMENT_EXTRACTION_POLICY, (actual,))
    elif pdf_bytes is None and digest:
        try:
            return policy_with_verified_attachments(DOCUMENT_EXTRACTION_POLICY, (digest,))
        except ValueError:
            return DOCUMENT_EXTRACTION_POLICY
    return DOCUMENT_EXTRACTION_POLICY


def _call_doc_model(
    model: DocModel,
    prompt: str,
    schema_dict: dict,
    *,
    pdf_bytes: bytes | None,
) -> tuple[dict | None, bool]:
    try:
        if pdf_bytes is not None and hasattr(model, "extract_document"):
            return dict(model.extract_document(prompt, schema_dict, pdf_bytes=pdf_bytes) or {}), False
        return dict(model.extract(prompt, schema_dict) or {}), False
    except EgressBlockedError:
        return None, True


def read_document(
    doc_type: str,
    document_text: str,
    *,
    provider: DocModel | None = None,
    pdf_bytes: bytes | None = None,
    source_sha256: str = "",
    extraction_mode: str = "text",
) -> DocExtraction:
    """Extract ``doc_type``'s schema fields from ``document_text`` (or ``pdf_bytes``) using ``provider``.

    With no provider injected, lazily resolves the default (nosilo_core.llm.get_provider).
    An unavailable model yields an empty extraction with every required field flagged.
    """
    schema = get_doc_schema(doc_type)  # validates the type up front
    model = (
        provider
        if provider is not None
        else _default_model(pdf_bytes=pdf_bytes, source_sha256=source_sha256)
    )
    required = tuple(required_fields(schema))
    boundary = QuarantineBoundary(source_prefix=f"doc_reader:{doc_type}")
    clean_text, text_inj, text_frags = boundary.sanitize_text(document_text)

    if not model.available():
        return DocExtraction(
            doc_type,
            {},
            required,
            {},
            from_model=False,
            taint="MANUAL_REQUIRED",
            source_sha256=source_sha256,
            extraction_mode=extraction_mode,
            tainted_fields={},
            injection_detected=text_inj,
            quarantined_fragments=text_frags,
        )

    prompt = build_extraction_prompt(schema, clean_text)
    schema_dict = _schema_dict(schema)
    raw_payload, egress_blocked = _call_doc_model(model, prompt, schema_dict, pdf_bytes=pdf_bytes)
    if egress_blocked or raw_payload is None:
        return DocExtraction(
            doc_type,
            {},
            required,
            {},
            from_model=False,
            taint="EGRESS_BLOCKED",
            source_sha256=source_sha256,
            extraction_mode=extraction_mode,
            tainted_fields={},
            injection_detected=text_inj,
            quarantined_fragments=text_frags,
        )
    raw_citations = raw_payload.pop(_CITATIONS_KEY, None)
    field_map = {f.name: f for f in schema.fields}
    citations, cit_inj, cit_frags = _sanitize_citations(raw_citations, field_map, boundary)

    q_result = boundary.quarantine_raw(
        document_text,
        raw_payload,
        schema_dict,
        source=f"doc_reader:{doc_type}:{extraction_mode}",
        origin_sha256=source_sha256,
    )
    fields, _ = _clean(q_result.fields, schema)
    injection_detected = text_inj or cit_inj or q_result.injection_detected
    merged_frags = tuple(
        dict.fromkeys((*text_frags, *q_result.quarantined_fragments, *cit_frags))
    )
    tainted_fields = _sync_tainted_fields(fields, q_result.tainted_fields, injection_detected)
    missing = tuple(f for f in required if f not in fields)

    return DocExtraction(
        doc_type,
        fields,
        missing,
        citations,
        from_model=True,
        taint="UNTRUSTED_AI",
        source_sha256=source_sha256,
        extraction_mode=extraction_mode,
        tainted_fields=tainted_fields,
        injection_detected=injection_detected,
        quarantined_fragments=merged_frags,
    )


def extraction_outcome(extraction: DocExtraction, *, doc_ref: str = "") -> GuidedOutcome:
    """Map an extraction to a protected outcome: executed if complete, else a handoff."""
    ref = doc_ref or extraction.doc_type
    if extraction.complete:
        return as_executed(
            f"Read {ref}: extracted {len(extraction.fields)} field(s); all required present"
        )

    reason = "no document model available" if not extraction.from_model else "required fields missing"
    packet = HandoffPacket(
        title=f"Confirm/enter missing fields for {ref}",
        steps=[
            f"Automated extraction incomplete ({reason}).",
            "Open the source document and provide: " + ", ".join(extraction.missing_required) + ".",
        ],
        data={"extracted": dict(extraction.fields), "missing": list(extraction.missing_required)},
        risk_if_skipped="downstream steps (customs, demurrage, ETA) would run on incomplete document data",
    )
    return as_handoff(
        f"Read {ref}: {len(extraction.missing_required)} required field(s) need manual entry",
        [packet],
    )


def _default_model(*, pdf_bytes: bytes | None = None, source_sha256: str = "") -> DocModel:
    """Resolve the default model lazily, keeping the engine free of a static agent import."""
    try:
        from nosilo_core.llm import get_provider

        policy = _doc_egress_policy(pdf_bytes=pdf_bytes, source_sha256=source_sha256)
        return get_provider(egress_policy=policy)
    except Exception:
        return _UnavailableModel()


class _UnavailableModel:
    def available(self) -> bool:
        return False

    def extract(self, prompt: str, schema: dict) -> dict:
        return {}
