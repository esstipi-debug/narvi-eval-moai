"""Quarantined Level-0 PDF & Email Extractor (CFO Veto 3 + grieta 1 defense).

Implements offline Level-0 extraction for supplier PO follow-up emails and
shipping/freight PDFs on top of ``nosilo_core.quarantine`` and ``nosilo_core.taint``:

1. **CFO Veto 3 (deterministic-first):** Runs deterministic parsers first on
   structured key-value emails, XML/DTE fragments, and labeled PDF tables. When
   required fields resolve deterministically, ``QuarantinedExtractor`` (Q-LLM) is
   NEVER invoked.
2. **IFC Taint Guarantee:** Every extracted field remains a ``TaintedValue``
   (``UNTRUSTED_AI`` or ``EXTERNAL_HOSTILE``) and raises ``TaintViolationError``
   if passed unpromoted into any privileged commit context.
3. **Hostile-PDF Defense (``grieta 1``):** Even a schema-valid extraction is
   rejected fail-closed if prompt injection or forbidden control keys appear, if
   ``po_number`` binds to the wrong supplier, if billed freight exceeds contracted
   tariff tolerance, or if billed quantity exceeds physical blind-count receipt.
"""

from __future__ import annotations

import hashlib
import re
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from nosilo_core.quarantine import PrivilegedPlanContext, QuarantineBoundary, QuarantinedExtractor
from nosilo_core.sobre import a_utc, sellar_flujo
from nosilo_core.taint import TaintedValue

VALID_DOC_KINDS = frozenset({"po_followup_email", "shipping_freight_pdf"})

PO_FOLLOWUP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "po_number": {"type": "string"},
        "supplier_id": {"type": "string"},
        "sku": {"type": "string"},
        "revised_eta": {"type": "string"},
        "confirmed_qty": {"type": "integer"},
    },
}

FREIGHT_PDF_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "po_number": {"type": "string"},
        "supplier_id": {"type": "string"},
        "sku": {"type": "string"},
        "route_id": {"type": "string"},
        "freight_minor": {"type": "integer"},
        "billed_qty": {"type": "integer"},
    },
}

_REQUIRED_BY_KIND: dict[str, tuple[str, ...]] = {
    "po_followup_email": ("po_number", "supplier_id", "sku", "revised_eta"),
    "shipping_freight_pdf": ("po_number", "supplier_id", "route_id", "freight_minor"),
}

_KV_LINE_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9_\- ]{1,32})\s*:\s*(.+?)\s*$")
_XML_TAG_RE = re.compile(r"<([A-Za-z][A-Za-z0-9_\-]{1,32})>([^<]+)</\1>")
_PDF_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.DOTALL)
_PDF_PAREN_TEXT_RE = re.compile(rb"\(([^()]{1,200})\)")

_FIELD_ALIASES: dict[str, str] = {
    "po_number": "po_number",
    "po": "po_number",
    "oc": "po_number",
    "purchase_order": "po_number",
    "supplier_id": "supplier_id",
    "supplier": "supplier_id",
    "vendor_id": "supplier_id",
    "sku": "sku",
    "item": "sku",
    "revised_eta": "revised_eta",
    "eta": "revised_eta",
    "new_eta": "revised_eta",
    "confirmed_qty": "confirmed_qty",
    "qty": "confirmed_qty",
    "route_id": "route_id",
    "route": "route_id",
    "freight_minor": "freight_minor",
    "freight": "freight_minor",
    "billed_qty": "billed_qty",
}

_INT_FIELDS = frozenset({"confirmed_qty", "freight_minor", "billed_qty"})


def extract_text_from_pdf_bytes(pdf_bytes: bytes) -> str:
    """Offline stdlib text extraction from uncompressed or FlateDecode PDF byte streams."""
    chunks: list[str] = []
    for match in _PDF_STREAM_RE.finditer(pdf_bytes):
        raw_stream = match.group(1)
        try:
            decoded_stream = zlib.decompress(raw_stream)
        except zlib.error:
            decoded_stream = raw_stream
        for text_m in _PDF_PAREN_TEXT_RE.finditer(decoded_stream):
            piece = text_m.group(1).decode("latin-1", errors="ignore").strip()
            if piece:
                chunks.append(piece)
    if not chunks:
        for text_m in _PDF_PAREN_TEXT_RE.finditer(pdf_bytes):
            piece = text_m.group(1).decode("latin-1", errors="ignore").strip()
            if piece:
                chunks.append(piece)
    return "\n".join(chunks)


def _parse_deterministic_fields(raw_text: str, allowed_keys: frozenset[str]) -> dict[str, Any]:
    """Apply <= 5 deterministic rules (KV headers + XML/DTE tags) per CFO Veto 3."""
    found: dict[str, Any] = {}
    for line in raw_text.splitlines():
        m = _KV_LINE_RE.match(line)
        if not m:
            continue
        raw_key = m.group(1).strip().lower().replace(" ", "_").replace("-", "_")
        target = _FIELD_ALIASES.get(raw_key)
        if target and target in allowed_keys:
            val_str = m.group(2).strip()
            if target in _INT_FIELDS:
                digits = val_str.replace(",", "").replace("_", "")
                if digits.isdigit():
                    found[target] = int(digits)
            else:
                found[target] = val_str

    for tag, inner in _XML_TAG_RE.findall(raw_text):
        raw_key = tag.strip().lower().replace("-", "_")
        target = _FIELD_ALIASES.get(raw_key)
        if target and target in allowed_keys and target not in found:
            val_str = inner.strip()
            if target in _INT_FIELDS:
                digits = val_str.replace(",", "").replace("_", "")
                if digits.isdigit():
                    found[target] = int(digits)
            else:
                found[target] = val_str
    return found


@dataclass(frozen=True)
class KnownPOAnchor:
    po_number: str
    supplier_id: str
    sku: str
    ordered_qty: int
    unit_price_minor: int
    promised_eta: str


@dataclass(frozen=True)
class KnownTariffAnchor:
    route_id: str
    contracted_freight_minor: int
    max_variance_bps: int = 500


@dataclass(frozen=True)
class KnownReceiptAnchor:
    po_number: str
    sku: str
    blind_counted_qty: int


@dataclass(frozen=True)
class QuarantinedDocumentExtraction:
    doc_id: str
    doc_kind: str
    origin_sha256: str
    used_q_llm: bool
    injection_detected: bool
    quarantined_fragments: tuple[str, ...]
    dropped_forbidden_keys: tuple[str, ...]
    tainted_fields: Mapping[str, TaintedValue[Any]]


@dataclass(frozen=True)
class DocumentProposalVerdict:
    doc_id: str
    doc_kind: str
    status: str  # "promoted" | "rejected"
    po_number: str
    supplier_id: str
    eta_delay_days: int
    freight_variance_bps: int
    used_q_llm: bool
    injection_detected: bool
    rejection_reasons: tuple[str, ...]
    promoted_context: PrivilegedPlanContext | None


def extract_level0_document(
    *,
    doc_id: str,
    doc_kind: str,
    raw_text: str = "",
    pdf_bytes: bytes | None = None,
    extractor: QuarantinedExtractor | None = None,
) -> QuarantinedDocumentExtraction:
    """Extract Level-0 supplier email or freight PDF under CFO Veto 3 + QuarantineBoundary."""
    if doc_kind not in VALID_DOC_KINDS:
        raise ValueError(f"Unsupported doc_kind {doc_kind!r}; expected one of {sorted(VALID_DOC_KINDS)}")
    if not doc_id.strip():
        raise ValueError("doc_id must be non-empty")

    effective_text = raw_text
    if not effective_text and pdf_bytes is not None:
        effective_text = extract_text_from_pdf_bytes(pdf_bytes)

    origin_bytes = pdf_bytes if pdf_bytes is not None else effective_text.encode("utf-8")
    origin_sha = hashlib.sha256(origin_bytes).hexdigest()
    schema = PO_FOLLOWUP_SCHEMA if doc_kind == "po_followup_email" else FREIGHT_PDF_SCHEMA
    allowed_keys = frozenset(schema["properties"].keys())
    required_keys = _REQUIRED_BY_KIND[doc_kind]

    # Step 1 (CFO Veto 3): deterministic parsing first — zero LLM if >= required resolved.
    det_fields = _parse_deterministic_fields(effective_text, allowed_keys)
    det_resolved = all(k in det_fields for k in required_keys)

    boundary = QuarantineBoundary(extractor=extractor, source_prefix=f"doc_intake:{doc_kind}")
    if det_resolved:
        used_q_llm = False
        qres = boundary.quarantine_raw(
            effective_text,
            det_fields,
            schema,
            source=f"deterministic:{doc_id}",
            origin_sha256=origin_sha,
        )
    else:
        used_q_llm = extractor is not None and extractor.available()
        qres = boundary.run_extraction(
            effective_text,
            schema,
            extractor=extractor,
            source=f"q_llm:{doc_id}",
            origin_sha256=origin_sha,
            pdf_bytes=pdf_bytes,
        )

    return QuarantinedDocumentExtraction(
        doc_id=doc_id.strip(),
        doc_kind=doc_kind,
        origin_sha256=origin_sha,
        used_q_llm=used_q_llm,
        injection_detected=qres.injection_detected,
        quarantined_fragments=qres.quarantined_fragments,
        dropped_forbidden_keys=qres.dropped_forbidden_keys,
        tainted_fields=dict(qres.tainted_fields),
    )


def _parse_iso_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def validate_and_promote_proposal(
    extraction: QuarantinedDocumentExtraction,
    *,
    known_pos: Mapping[str, KnownPOAnchor],
    known_tariffs: Mapping[str, KnownTariffAnchor] = (),  # type: ignore[assignment]
    known_receipts: Mapping[str, KnownReceiptAnchor] = (),  # type: ignore[assignment]
) -> DocumentProposalVerdict:
    """Deterministically gate tainted fields against PO, tariff, and blind-count invariants."""
    tariffs = dict(known_tariffs) if isinstance(known_tariffs, Mapping) else {}
    receipts = dict(known_receipts) if isinstance(known_receipts, Mapping) else {}

    reasons: list[str] = []
    if extraction.injection_detected or extraction.dropped_forbidden_keys:
        reasons.append("hostile_prompt_injection")

    raw_vals: dict[str, Any] = {
        k: tv.value for k, tv in extraction.tainted_fields.items()
    }
    po_number = str(raw_vals.get("po_number") or "").strip()
    supplier_id = str(raw_vals.get("supplier_id") or "").strip()
    sku = str(raw_vals.get("sku") or "").strip()

    po_anchor = known_pos.get(po_number)
    if not po_number or po_anchor is None:
        reasons.append("unknown_po_number")
    else:
        if supplier_id != po_anchor.supplier_id:
            reasons.append("supplier_po_mismatch")
        if sku and sku != po_anchor.sku:
            reasons.append("sku_po_mismatch")

    eta_delay_days = 0
    if po_anchor is not None and "revised_eta" in raw_vals:
        promised = _parse_iso_date(po_anchor.promised_eta)
        revised = _parse_iso_date(str(raw_vals["revised_eta"]))
        if promised is None or revised is None:
            reasons.append("invalid_eta_format")
        else:
            eta_delay_days = (revised - promised).days

    freight_variance_bps = 0
    if extraction.doc_kind == "shipping_freight_pdf":
        route_id = str(raw_vals.get("route_id") or "").strip()
        freight_minor = raw_vals.get("freight_minor")
        tariff = tariffs.get(route_id)
        if not route_id or tariff is None:
            reasons.append("unknown_freight_tariff")
        elif isinstance(freight_minor, int) and not isinstance(freight_minor, bool) and tariff.contracted_freight_minor > 0:
            diff = freight_minor - tariff.contracted_freight_minor
            freight_variance_bps = (diff * 10_000) // tariff.contracted_freight_minor
            if freight_variance_bps > tariff.max_variance_bps:
                reasons.append("freight_overcharge")
        else:
            reasons.append("invalid_freight_amount")

        billed_qty = raw_vals.get("billed_qty")
        receipt = receipts.get(po_number)
        if isinstance(billed_qty, int) and not isinstance(billed_qty, bool) and receipt is not None:
            if billed_qty > receipt.blind_counted_qty:
                reasons.append("qty_exceeds_physical_receipt")

    if reasons:
        return DocumentProposalVerdict(
            doc_id=extraction.doc_id,
            doc_kind=extraction.doc_kind,
            status="rejected",
            po_number=po_number,
            supplier_id=supplier_id,
            eta_delay_days=eta_delay_days,
            freight_variance_bps=freight_variance_bps,
            used_q_llm=extraction.used_q_llm,
            injection_detected=extraction.injection_detected,
            rejection_reasons=tuple(reasons),
            promoted_context=None,
        )

    # All deterministic invariants passed: explicitly promote every field into VERIFIED_SYS.
    ctx = PrivilegedPlanContext(require_verified=True)
    for key, tv in extraction.tainted_fields.items():
        ctx.promote_and_set(
            key,
            tv,
            actor="doc_quarantine_gate",
            reason=f"Verified against PO {po_number} and deterministic Level-0 invariants",
        )

    return DocumentProposalVerdict(
        doc_id=extraction.doc_id,
        doc_kind=extraction.doc_kind,
        status="promoted",
        po_number=po_number,
        supplier_id=supplier_id,
        eta_delay_days=eta_delay_days,
        freight_variance_bps=freight_variance_bps,
        used_q_llm=extraction.used_q_llm,
        injection_detected=False,
        rejection_reasons=(),
        promoted_context=ctx,
    )


def _slug(value: str, fallback: str = "doc") -> str:
    cleaned = "".join(c if c.isascii() and (c.isalnum() or c == "-") else "-" for c in value.strip().lower())
    cleaned = "-".join(part for part in cleaned.split("-") if part)
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"{fallback}-{cleaned}" if cleaned else fallback
    if len(cleaned) < 2:
        cleaned = f"{cleaned}-0"
    return cleaned[:40]


def proposal_to_event_envelopes(
    verdicts: Sequence[DocumentProposalVerdict],
    *,
    producer: str = "kern",
    stream: str = "doc-intake",
    occurred_at: str | None = None,
) -> list[dict[str, Any]]:
    """Emit sealed float-free ``event-envelope/1`` proposals or hostile-doc alerts."""
    ts = occurred_at or a_utc(datetime.now(timezone.utc))
    prod_slug = _slug(producer, "kern")
    stream_slug = _slug(stream, "doc-intake")
    events: list[dict[str, Any]] = []

    for v in verdicts:
        is_rejected = v.status != "promoted"
        kind = "alert" if is_rejected else "proposal"
        event_type = f"doc.{v.doc_kind}.rejected" if is_rejected else f"doc.{v.doc_kind}.proposal"
        summary = (
            f"Rejected document {v.doc_id} ({v.doc_kind}) for {v.po_number or 'unknown-po'}: "
            f"{', '.join(v.rejection_reasons)}."
            if is_rejected
            else f"Verified proposal from {v.doc_id} ({v.doc_kind}) for {v.po_number}: "
            f"eta_delay={v.eta_delay_days}d, freight_var={v.freight_variance_bps}bps."
        )
        objects = [{"type": "document", "id": v.doc_id}]
        if v.po_number:
            objects.append({"type": "po", "id": v.po_number})
        events.append(
            {
                "producer": prod_slug,
                "stream": stream_slug,
                "event_id": f"doc:{v.doc_id}",
                "event_type": event_type[:64],
                "kind": kind,
                "actor": {"type": "system", "role": "doc-quarantine-gate", "seal": None},
                "objects": objects,
                "summary": summary[:280],
                "occurred_at": ts,
                "recorded_at": ts,
                "signature_ref": None,
                "payload": {
                    "doc_id": v.doc_id,
                    "doc_kind": v.doc_kind,
                    "status": v.status,
                    "po_number": v.po_number,
                    "supplier_id": v.supplier_id,
                    "eta_delay_days": v.eta_delay_days,
                    "freight_variance_bps": v.freight_variance_bps,
                    "used_q_llm": v.used_q_llm,
                    "injection_detected": v.injection_detected,
                    "rejection_reasons": list(v.rejection_reasons),
                },
            }
        )
    return sellar_flujo(events)
