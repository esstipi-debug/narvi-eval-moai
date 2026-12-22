"""Quarantined PDF ingestion boundary with zero-float exact conservation (|Δ| == 0).

Reads PDF text layers deterministically with `pypdf`, wraps any optional external
extractor (LLM/OCR) behind `Taint.UNTRUSTED_AI` and control-field rejection, enforces
exact integer conservation across line amounts and document totals, and routes every
failure or scanned-only file to `ReviewQueueItem` instead of guessing or dropping rows.
"""

from __future__ import annotations

import csv
import io
import re
import unicodedata
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from pypdf import PdfReader
from pypdf.errors import PdfReadError as PyPdfReadError

from ..adapters.money import MoneyError, from_minor, to_minor
from ..crypto import sha256_hex
from ..flexible_edge import FORBIDDEN_INJECTION_KEYS, MIN_FIELD_CONFIDENCE
from ..wire import (
    SCHEMA_VERSION,
    DocumentType,
    InboundDocumentProposal,
    Taint,
    line_amount_minor,
    normalize_decimal_str,
)

MAX_PDF_BYTES = 25 * 1024 * 1024
MIN_PAGE_TEXT_CHARS = 12
_CONSERVATION_EXTRA_ROOT_KEYS = frozenset({"bill_date", "tax_minor", "shipping_minor", "declared_total_minor"})
_ISO_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_ISO_DATE_RE = re.compile(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})$")
_SLASH_DATE_RE = re.compile(r"^([0-9]{1,2})/([0-9]{1,2})/([0-9]{4})$")
_CANONICAL_CSV_HEADERS = (
    "Create Date",
    "Date",
    "Num",
    "Vendor",
    "PO",
    "Product/Service",
    "Qty",
    "Rate",
    "Amount",
    "Currency",
    "Source Span",
    "Source SHA256",
)


class PdfQuarantineError(Exception):
    """Fail-closed quarantine error carrying a stable refusal code."""

    def __init__(self, code: str, detail: str, *, page_refs: tuple[int, ...] = ()) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.page_refs = page_refs


@dataclass(frozen=True)
class PdfPageLine:
    page_no: int
    line_no: int
    text: str


@dataclass(frozen=True)
class ExtractedPdfText:
    source_name: str
    source_sha256: str
    page_count: int
    lines: tuple[PdfPageLine, ...]
    is_scanned_no_text: bool


@dataclass(frozen=True)
class ReviewQueueItem:
    item_id: str
    source_name: str
    source_sha256: str
    reason_code: str
    detail: str
    page_refs: tuple[int, ...]
    currency: str | None = None
    declared_total_minor: int | None = None
    computed_total_minor: int | None = None
    delta_minor: int | None = None


@dataclass(frozen=True)
class QuarantinedPdfBatch:
    accepted_proposals: tuple[InboundDocumentProposal, ...]
    canonical_bill_rows: tuple[dict[str, str], ...]
    review_queue: tuple[ReviewQueueItem, ...]
    input_hashes: dict[str, str]
    conservation_verified_count: int


def read_pdf_text_layers(pdf_bytes: bytes, *, source_name: str) -> ExtractedPdfText:
    """Extract page/line text deterministically without evaluating embedded JS or streams."""
    if not isinstance(pdf_bytes, (bytes, bytearray)) or len(pdf_bytes) == 0:
        raise PdfQuarantineError("PDF_CORRUPT_REFUSED", f"{source_name}: empty PDF payload.")
    raw = bytes(pdf_bytes)
    if len(raw) > MAX_PDF_BYTES:
        raise PdfQuarantineError("PDF_TOO_LARGE", f"{source_name}: exceeds {MAX_PDF_BYTES} bytes.")
    if not raw.startswith(b"%PDF-"):
        raise PdfQuarantineError("PDF_INVALID_HEADER", f"{source_name}: missing %PDF- magic header.")
    try:
        reader = PdfReader(io.BytesIO(raw), strict=False)
    except (PyPdfReadError, Exception) as exc:
        raise PdfQuarantineError("PDF_CORRUPT_REFUSED", f"{source_name}: unreadable PDF ({exc}).") from exc
    if reader.is_encrypted:
        raise PdfQuarantineError("PDF_ENCRYPTED_REFUSED", f"{source_name}: encrypted PDFs are refused.")
    return _collect_pages(reader, source_name=source_name, source_sha256=sha256_hex(raw))


def _collect_pages(reader: PdfReader, *, source_name: str, source_sha256: str) -> ExtractedPdfText:
    collected: list[PdfPageLine] = []
    non_ws_chars = 0
    try:
        pages = list(reader.pages)
    except (PyPdfReadError, Exception) as exc:
        raise PdfQuarantineError("PDF_CORRUPT_REFUSED", f"{source_name}: cannot iterate pages ({exc}).") from exc
    for page_no, page in enumerate(pages, start=1):
        try:
            text = page.extract_text() or ""
        except (PyPdfReadError, Exception) as exc:
            raise PdfQuarantineError(
                "PDF_CORRUPT_REFUSED", f"{source_name}: page {page_no} extraction failed ({exc}).", page_refs=(page_no,)
            ) from exc
        non_ws_chars += sum(1 for ch in text if not ch.isspace())
        for line_no, raw_line in enumerate(text.splitlines(), start=1):
            stripped = raw_line.strip()
            if stripped:
                collected.append(PdfPageLine(page_no=page_no, line_no=line_no, text=stripped))
    return ExtractedPdfText(
        source_name=source_name,
        source_sha256=source_sha256,
        page_count=len(pages),
        lines=tuple(collected),
        is_scanned_no_text=non_ws_chars < MIN_PAGE_TEXT_CHARS,
    )


def _require_int(value: object, label: str) -> int:
    if isinstance(value, (bool, float)):
        raise PdfQuarantineError("FLOAT_FORBIDDEN_FAIL_CLOSED", f"{label}: float/bool forbidden ({value!r}).")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]+", value.strip()):
        return int(value.strip())
    raise PdfQuarantineError("INVALID_INTEGER_AMOUNT", f"{label}: expected integer minor units, got {value!r}.")


def _parse_kv_header(lines: tuple[PdfPageLine, ...]) -> tuple[dict[str, str], list[PdfPageLine]]:
    headers: dict[str, str] = {}
    line_items: list[PdfPageLine] = []
    for line in lines:
        if line.text.startswith("LINE|"):
            line_items.append(line)
            continue
        if ":" in line.text:
            key, val = line.text.split(":", 1)
            norm_key = key.strip().lower().replace(" ", "")
            headers[norm_key] = val.strip()
    return headers, line_items


def _parse_structured_line(entry: PdfPageLine, index: int, source_name: str) -> dict[str, Any]:
    parts = [part.strip() for part in entry.text.split("|")]
    if len(parts) != 6 or parts[0] != "LINE":
        raise PdfQuarantineError(
            "PDF_LINE_PARSE_ERROR",
            f"Malformed structured LINE row at p{entry.page_no}:l{entry.line_no}.",
            page_refs=(entry.page_no,),
        )
    _, sku, qty, uom, unit_price_raw, amount_raw = parts
    return {
        "line_no": index,
        "claimed_sku": sku,
        "qty_decimal": qty,
        "uom_code": uom,
        "unit_price_minor": _require_int(unit_price_raw, f"line {index} unit_price_minor"),
        "amount_minor": _require_int(amount_raw, f"line {index} amount_minor"),
        "source_span": f"pdf:{source_name}:p{entry.page_no}:l{entry.line_no}",
        "field_confidence": 1.0,
    }


def _resolve_declared_total(headers: Mapping[str, str], currency: str) -> int:
    if "declaredtotalminor" in headers:
        return _require_int(headers["declaredtotalminor"], "DeclaredTotalMinor")
    if "total" in headers:
        try:
            return to_minor(headers["total"], currency)
        except MoneyError as exc:
            raise PdfQuarantineError("INVALID_INTEGER_AMOUNT", f"Total: {exc.detail}") from exc
    raise PdfQuarantineError("MISSING_DECLARED_TOTAL", "Structured PDF missing DeclaredTotalMinor or Total.")


def deterministic_text_invoice_extractor(_pdf_bytes: bytes, extracted: ExtractedPdfText) -> dict[str, Any]:
    """Zero-LLM extractor for machine-generated tagged invoice PDFs."""
    headers, item_lines = _parse_kv_header(extracted.lines)
    required = ("docnumber", "suppliertaxid", "ponumber", "currency", "billdate")
    missing = [field for field in required if not headers.get(field)]
    if missing or not item_lines:
        raise PdfQuarantineError(
            "UNSTRUCTURED_TEXT_NEEDS_EXTRACTOR",
            f"{extracted.source_name}: missing structured fields ({missing}) or LINE| rows.",
        )
    currency = headers["currency"].strip().upper()
    lines = [_parse_structured_line(entry, idx, extracted.source_name) for idx, entry in enumerate(item_lines, start=1)]
    return {
        "doc_type": DocumentType.VENDOR_INVOICE.value,
        "claimed_supplier_tax_id": headers["suppliertaxid"],
        "claimed_po_number": headers["ponumber"],
        "claimed_doc_number": headers["docnumber"],
        "currency": currency,
        "bill_date": headers["billdate"],
        "tax_minor": _require_int(headers.get("taxminor", "0"), "TaxMinor"),
        "shipping_minor": _require_int(headers.get("shippingminor", "0"), "ShippingMinor"),
        "declared_total_minor": _resolve_declared_total(headers, currency),
        "lines": lines,
        "abstention_flags": (),
    }


def _scan_forbidden_keys(obj: Any, path: str = "root") -> list[str]:
    found: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            if str(key).strip().lower() in FORBIDDEN_INJECTION_KEYS:
                found.append(f"{path}.{key}")
            found.extend(_scan_forbidden_keys(value, f"{path}.{key}"))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            found.extend(_scan_forbidden_keys(item, f"{path}[{idx}]"))
    return found


def _normalize_bill_date(raw_date: object, output_format: str) -> str:
    if not isinstance(raw_date, str) or not raw_date.strip():
        raise PdfQuarantineError("INVALID_BILL_DATE", "bill_date is missing or blank.")
    text = raw_date.strip()
    iso_match = _ISO_DATE_RE.fullmatch(text)
    if iso_match:
        parsed = date(int(iso_match[1]), int(iso_match[2]), int(iso_match[3]))
    else:
        slash_match = _SLASH_DATE_RE.fullmatch(text)
        if not slash_match:
            raise PdfQuarantineError("INVALID_BILL_DATE", f"Unrecognized bill_date format: {raw_date!r}.")
        p1, p2, yr = int(slash_match[1]), int(slash_match[2]), int(slash_match[3])
        month, day = (p2, p1) if output_format == "DMY" else (p1, p2)
        try:
            parsed = date(yr, month, day)
        except ValueError as exc:
            raise PdfQuarantineError("INVALID_BILL_DATE", f"Impossible bill_date {raw_date!r}.") from exc
    if output_format == "MDY":
        return parsed.strftime("%m/%d/%Y")
    if output_format == "DMY":
        return parsed.strftime("%d/%m/%Y")
    return parsed.isoformat()


def _check_line_preconditions(raw_line: object, index: int, min_confidence: float) -> tuple[str, int, int, str]:
    if not isinstance(raw_line, dict):
        raise PdfQuarantineError("SCHEMA_VALIDATION_FAILED", f"Line {index} must be an object.")
    if not str(raw_line.get("uom_code") or "").strip():
        raise PdfQuarantineError("MISSING_UOM_FAIL_CLOSED", f"Line {index} omitted uom_code.")
    span = str(raw_line.get("source_span") or "").strip()
    if not span:
        raise PdfQuarantineError("MISSING_SOURCE_SPAN", f"Line {index} omitted source_span.")
    conf = raw_line.get("field_confidence")
    if isinstance(conf, bool) or not isinstance(conf, (int, float)) or float(conf) < min_confidence:
        raise PdfQuarantineError("LOW_CONFIDENCE_ABSTENTION", f"Line {index} below confidence {min_confidence}.")
    qty_raw = raw_line.get("qty_decimal")
    if isinstance(qty_raw, (bool, float)):
        raise PdfQuarantineError("FLOAT_FORBIDDEN_FAIL_CLOSED", f"Line {index} qty_decimal cannot be float/bool.")
    try:
        qty_norm = normalize_decimal_str(qty_raw, allow_zero=False)
    except ValueError as exc:
        raise PdfQuarantineError("SCHEMA_VALIDATION_FAILED", f"Line {index} qty_decimal invalid: {exc}") from exc
    unit_price = _require_int(raw_line.get("unit_price_minor"), f"line {index} unit_price_minor")
    line_amt = _require_int(raw_line.get("amount_minor"), f"line {index} amount_minor")
    return qty_norm, unit_price, line_amt, span


class _ConservationMismatch(PdfQuarantineError):
    def __init__(
        self,
        code: str,
        detail: str,
        *,
        currency: str,
        declared_total_minor: int,
        computed_total_minor: int,
        delta_minor: int,
    ) -> None:
        super().__init__(code, detail)
        self.currency = currency
        self.declared_total_minor = declared_total_minor
        self.computed_total_minor = computed_total_minor
        self.delta_minor = delta_minor


def _norm_vendor(raw: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", raw).split()).casefold()


def _normalized_doc_num(raw: str) -> str:
    return re.sub(r"[^0-9A-Z]", "", raw.upper()).lstrip("0") or "0"


def _check_line_currency(line: Mapping[str, Any], index: int, header_currency: str) -> None:
    raw_curr = line.get("currency")
    if raw_curr is None:
        return
    line_curr = str(raw_curr).strip().upper()
    if line_curr and line_curr != header_currency:
        raise PdfQuarantineError(
            "PDF_MIXED_CURRENCY_REFUSED",
            f"Line {index} currency {line_curr!r} conflicts with header currency {header_currency!r}.",
        )


def _verify_exact_conservation(raw_out: dict[str, Any]) -> tuple[list[dict[str, Any]], list[int], str]:
    currency_raw = raw_out.get("currency")
    if not isinstance(currency_raw, str):
        raise PdfQuarantineError("SCHEMA_VALIDATION_FAILED", "currency must be a non-empty 3-letter ISO-4217 code.")
    currency = currency_raw.strip().upper()
    if not _ISO_CURRENCY_RE.fullmatch(currency):
        raise PdfQuarantineError("SCHEMA_VALIDATION_FAILED", f"Invalid document currency {currency_raw!r}.")
    raw_lines = raw_out.get("lines")
    if not isinstance(raw_lines, list) or not raw_lines:
        raise PdfQuarantineError("SCHEMA_VALIDATION_FAILED", "lines must be a non-empty list.")
    tax_minor = _require_int(raw_out.get("tax_minor", 0), "tax_minor")
    shipping_minor = _require_int(raw_out.get("shipping_minor", 0), "shipping_minor")
    if "declared_total_minor" not in raw_out:
        raise PdfQuarantineError("MISSING_DECLARED_TOTAL", "declared_total_minor is required for conservation.")
    declared_total = _require_int(raw_out["declared_total_minor"], "declared_total_minor")
    return _check_lines_and_sum(raw_lines, currency, tax_minor, shipping_minor, declared_total)


def _check_lines_and_sum(
    raw_lines: list[Any],
    currency: str,
    tax_minor: int,
    shipping_minor: int,
    declared_total: int,
) -> tuple[list[dict[str, Any]], list[int], str]:
    cleaned_lines: list[dict[str, Any]] = []
    line_amounts: list[int] = []
    for idx, line in enumerate(raw_lines, start=1):
        qty_norm, unit_price, line_amt, _ = _check_line_preconditions(line, idx, 0.0)
        _check_line_currency(line, idx, currency)
        expected_line = line_amount_minor(Decimal(qty_norm), unit_price)
        if line_amt != expected_line:
            delta = line_amt - expected_line
            raise _ConservationMismatch(
                "LINE_ARITHMETIC_MISMATCH",
                f"Line {idx} amount {line_amt} != qty*price {expected_line} (delta={delta}).",
                currency=currency,
                declared_total_minor=expected_line,
                computed_total_minor=line_amt,
                delta_minor=delta,
            )
        line_amounts.append(line_amt)
        cleaned_lines.append({k: v for k, v in line.items() if k not in ("amount_minor", "currency")})
    computed_total = sum(line_amounts) + tax_minor + shipping_minor
    if computed_total != declared_total:
        delta = computed_total - declared_total
        raise _ConservationMismatch(
            "CONSERVATION_DELTA_NONZERO",
            f"Computed total {computed_total} != declared {declared_total} (delta={delta}).",
            currency=currency,
            declared_total_minor=declared_total,
            computed_total_minor=computed_total,
            delta_minor=delta,
        )
    return cleaned_lines, line_amounts, currency


def _record_duplicate_source_name(
    source_name: str,
    idx: int,
    file_hash: str,
    hashes: dict[str, str],
    queue: list[ReviewQueueItem],
) -> None:
    dup_key = f"{source_name}#dup-{idx}"
    hashes[dup_key] = file_hash
    queue.append(
        ReviewQueueItem(
            item_id=f"pdfq-{uuid.uuid4().hex[:10]}",
            source_name=source_name,
            source_sha256=file_hash,
            reason_code="PDF_DUPLICATE_SOURCE_NAME",
            detail=f"Duplicate source_name {source_name!r} in batch; recorded under {dup_key!r}.",
            page_refs=(1,),
        )
    )


def _check_and_mark_duplicate_doc(
    proposal: InboundDocumentProposal,
    source_name: str,
    file_hash: str,
    seen_docs: dict[tuple[str, str], str],
    queue: list[ReviewQueueItem],
) -> bool:
    doc_key = (
        _norm_vendor(proposal.claimed_supplier_tax_id),
        _normalized_doc_num(proposal.claimed_doc_number),
    )
    if doc_key in seen_docs:
        first_source = seen_docs[doc_key]
        queue.append(
            ReviewQueueItem(
                item_id=f"pdfq-{uuid.uuid4().hex[:10]}",
                source_name=source_name,
                source_sha256=file_hash,
                reason_code="PDF_DUPLICATE_DOC_IN_BATCH",
                detail=(
                    f"Duplicate invoice ({proposal.claimed_supplier_tax_id}, "
                    f"{proposal.claimed_doc_number}) already accepted from {first_source!r}."
                ),
                page_refs=(1,),
            )
        )
        return True
    seen_docs[doc_key] = source_name
    return False


class PdfQuarantineBoundary:
    """Quarantines raw PDF extraction and enforces |Δ| == 0 before Level-0 CSV emission."""

    def __init__(
        self,
        *,
        extractor: Callable[[bytes, ExtractedPdfText], dict[str, Any]] | None = None,
        min_confidence: float = MIN_FIELD_CONFIDENCE,
        output_date_format: str = "ISO",
    ) -> None:
        if output_date_format not in ("ISO", "MDY", "DMY"):
            raise ValueError(f"Unsupported output_date_format={output_date_format!r}")
        self._custom_extractor = extractor
        self._min_confidence = min_confidence
        self._output_date_format = output_date_format

    def ingest_batch(self, documents: Sequence[tuple[str, bytes]]) -> QuarantinedPdfBatch:
        proposals: list[InboundDocumentProposal] = []
        csv_rows: list[dict[str, str]] = []
        queue: list[ReviewQueueItem] = []
        hashes: dict[str, str] = {}
        seen_docs: dict[tuple[str, str], str] = {}
        for idx, (source_name, pdf_bytes) in enumerate(documents, start=1):
            file_hash = sha256_hex(bytes(pdf_bytes)) if isinstance(pdf_bytes, (bytes, bytearray)) else sha256_hex(b"")
            if source_name in hashes:
                _record_duplicate_source_name(source_name, idx, file_hash, hashes, queue)
                continue
            hashes[source_name] = file_hash
            self._process_one(
                source_name,
                pdf_bytes,
                file_hash,
                proposals,
                csv_rows,
                queue,
                seen_docs=seen_docs,
            )
        return QuarantinedPdfBatch(
            accepted_proposals=tuple(proposals),
            canonical_bill_rows=tuple(csv_rows),
            review_queue=tuple(queue),
            input_hashes=hashes,
            conservation_verified_count=len(proposals),
        )

    def _process_one(
        self,
        source_name: str,
        pdf_bytes: bytes,
        file_hash: str,
        proposals: list[InboundDocumentProposal],
        csv_rows: list[dict[str, str]],
        queue: list[ReviewQueueItem],
        *,
        seen_docs: dict[tuple[str, str], str] | None = None,
    ) -> None:
        try:
            proposal, bill_date, line_amounts = self._ingest_single(source_name, pdf_bytes)
        except _ConservationMismatch as mismatch:
            queue.append(
                ReviewQueueItem(
                    item_id=f"pdfq-{uuid.uuid4().hex[:10]}",
                    source_name=source_name,
                    source_sha256=file_hash,
                    reason_code=mismatch.code,
                    detail=mismatch.detail,
                    page_refs=(1,),
                    currency=mismatch.currency or None,
                    declared_total_minor=mismatch.declared_total_minor,
                    computed_total_minor=mismatch.computed_total_minor,
                    delta_minor=mismatch.delta_minor,
                )
            )
            return
        except PdfQuarantineError as exc:
            queue.append(
                ReviewQueueItem(
                    item_id=f"pdfq-{uuid.uuid4().hex[:10]}",
                    source_name=source_name,
                    source_sha256=file_hash,
                    reason_code=exc.code,
                    detail=exc.detail,
                    page_refs=exc.page_refs or (1,),
                )
            )
            return
        if seen_docs is not None and _check_and_mark_duplicate_doc(
            proposal, source_name, file_hash, seen_docs, queue
        ):
            return
        proposals.append(proposal)
        csv_rows.extend(_proposal_to_csv_rows(proposal, bill_date=bill_date, line_amounts=line_amounts))

    def _ingest_single(
        self, source_name: str, pdf_bytes: bytes
    ) -> tuple[InboundDocumentProposal, str, list[int]]:
        extracted = read_pdf_text_layers(pdf_bytes, source_name=source_name)
        if extracted.is_scanned_no_text and self._custom_extractor is None:
            raise PdfQuarantineError(
                "PDF_SCANNED_NEEDS_OCR",
                f"{source_name}: fewer than {MIN_PAGE_TEXT_CHARS} text chars; scanned PDF routed to manual/OCR review.",
                page_refs=tuple(range(1, max(1, extracted.page_count) + 1)),
            )
        taint = Taint.UNTRUSTED_AI if self._custom_extractor is not None else Taint.VERIFIED_DOC
        extractor = self._custom_extractor or deterministic_text_invoice_extractor
        raw_out = extractor(pdf_bytes, extracted)
        if not isinstance(raw_out, dict):
            raise PdfQuarantineError("NON_DICT_EXTRACTION", f"{source_name}: extractor returned non-dict.")
        injected = _scan_forbidden_keys(raw_out)
        if injected:
            raise PdfQuarantineError(
                "PROMPT_INJECTION_CONTROL_FIELD",
                f"{source_name}: forbidden control key(s): {', '.join(injected)}.",
            )
        bill_date = _normalize_bill_date(raw_out.get("bill_date"), self._output_date_format)
        raw_lines = raw_out.get("lines")
        if isinstance(raw_lines, list):
            for idx, raw_line in enumerate(raw_lines, start=1):
                _check_line_preconditions(raw_line, idx, self._min_confidence)
        cleaned_lines, line_amounts, _ = _verify_exact_conservation(raw_out)
        proposal_payload = {
            **{k: v for k, v in raw_out.items() if k not in _CONSERVATION_EXTRA_ROOT_KEYS},
            "lines": cleaned_lines,
            "schema_version": SCHEMA_VERSION,
            "proposal_id": raw_out.get("proposal_id") or f"pdf-{extracted.source_sha256[:12]}",
            "taint": taint,
            "source_sha256": extracted.source_sha256,
        }
        try:
            proposal = InboundDocumentProposal.model_validate(proposal_payload)
        except ValidationError as exc:
            raise PdfQuarantineError("SCHEMA_VALIDATION_FAILED", f"{source_name}: {exc}") from exc
        if proposal.abstention_flags:
            raise PdfQuarantineError(
                "EXTRACTOR_ABSTAINED",
                f"{source_name}: extractor abstained ({', '.join(proposal.abstention_flags)}).",
            )
        return proposal, bill_date, line_amounts


def _proposal_to_csv_rows(
    proposal: InboundDocumentProposal, *, bill_date: str, line_amounts: Sequence[int]
) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for line, line_amt in zip(proposal.lines, line_amounts, strict=True):
        rows.append(
            {
                "Create Date": proposal.proposal_id,
                "Date": bill_date,
                "Num": proposal.claimed_doc_number,
                "Vendor": proposal.claimed_supplier_tax_id,
                "PO": proposal.claimed_po_number,
                "Product/Service": line.claimed_sku,
                "Qty": line.qty_decimal,
                "Rate": format(from_minor(line.unit_price_minor, proposal.currency), "f"),
                "Amount": format(from_minor(line_amt, proposal.currency), "f"),
                "Currency": proposal.currency,
                "Source Span": line.source_span,
                "Source SHA256": proposal.source_sha256,
            }
        )
    return rows


def write_canonical_bills_csv(rows: Sequence[Mapping[str, str]], dest: Path) -> Path:
    """Write quarantined, conserved bill rows to a Level-0 CSV with deterministic headers."""
    out_path = Path(dest)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(_CANONICAL_CSV_HEADERS))
        writer.writeheader()
        for row in rows:
            writer.writerow({col: row.get(col, "") for col in _CANONICAL_CSV_HEADERS})
    return out_path
