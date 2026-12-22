"""Flexible edge: where documents enter. Nothing here can decide; it can only propose.

Two ways in, each stamped with its own taint:
  - `DeterministicXmlParser` reads structured documents (a tax XML) with no model involved and
    stamps `Taint.VERIFIED_DOC`. Documents carrying a DTD or entities are refused before parsing.
  - `UntrustedTransducerBoundary` wraps any probabilistic extractor (LLM, OCR, speech). Its output
    is parsed strictly into `InboundDocumentProposal` (`extra="forbid"`) and always stamped
    `Taint.UNTRUSTED_AI`: the extractor cannot claim to be anything else.

What the boundary refuses, each with its own `FlexibleEdgeRejection` code:
  - control fields smuggled into the extraction (`risk_tier`, `exposure`, `approved_by`,
    `auto_approve`, `partner_id`, `bank_account`...)        PROMPT_INJECTION_CONTROL_FIELD
  - a line without `uom_code` (the ERP must never guess a unit)   MISSING_UOM_FAIL_CLOSED
  - anything outside the schema, an extractor that abstains, or a field below the confidence floor

Every refusal counts toward `p_e_agent`, the extractor's exception rate that feeds the pressure
breaker. Calls refused because the breaker is already open are counted apart.
"""

from __future__ import annotations

import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import ValidationError

from .crypto import sha256_hex
from .wire import SCHEMA_VERSION, DocumentType, InboundDocumentProposal, ProposalLine, Taint

MIN_FIELD_CONFIDENCE = 0.85
FORBIDDEN_INJECTION_KEYS = frozenset(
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
    }
)


class FlexibleEdgeRejection(Exception):
    """Raised when an untrusted extraction fails strict schema, UoM, taint, or injection checks."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class LlmBreaker(Protocol):
    """What the boundary needs from the autonomy controller: the persisted on/off state of the LLM."""

    @property
    def llm_enabled(self) -> bool: ...


@dataclass(frozen=True)
class ExtractionMetrics:
    """`total_attempts` counts real extractions only; calls refused by an open breaker are separate."""

    total_attempts: int
    accepted: int
    rejected_or_abstained: int
    breaker_short_circuits: int

    @property
    def agent_exception_rate(self) -> float:
        """p_e_agent: how noisy the extractor is when it actually runs."""
        if self.total_attempts == 0:
            return 0.0
        return self.rejected_or_abstained / self.total_attempts


# -- structured documents: no model involved -----------------------------------------------------------


def _xml_root(raw_xml: str) -> ET.Element:
    """Parse a document that carries no DTD: a tax document needs none, and refusing them closes
    entity-expansion and external-entity tricks before the parser ever sees the text."""
    if "<!DOCTYPE" in raw_xml.upper() or "<!ENTITY" in raw_xml.upper():
        raise FlexibleEdgeRejection("XML_DTD_FORBIDDEN", "Document type definitions and entities are refused.")
    try:
        return ET.fromstring(raw_xml)  # noqa: S314  (DTDs and entities are refused above)
    except ET.ParseError as exc:
        raise FlexibleEdgeRejection("INVALID_XML", str(exc)) from exc


def _required_text(parent: ET.Element, tag: str) -> str:
    element = parent.find(tag)
    if element is None or element.text is None or not element.text.strip():
        raise FlexibleEdgeRejection("MISSING_XML_FIELD", f"Missing mandatory XML tag <{tag}>")
    return element.text.strip()


def _xml_line(index: int, item: ET.Element) -> ProposalLine:
    price = _required_text(item, "UnitPriceMinor")
    try:
        return ProposalLine(
            line_no=index,
            claimed_sku=_required_text(item, "Sku"),
            qty_decimal=_required_text(item, "Qty"),
            uom_code=_required_text(item, "Uom"),
            unit_price_minor=int(price),
            source_span=f"xml:/Document/Lines/Line[{index}]",
            field_confidence=1.0,
        )
    except ValidationError as exc:
        raise FlexibleEdgeRejection("XML_LINE_VALIDATION_FAILED", str(exc)) from exc
    except ValueError as exc:
        raise FlexibleEdgeRejection("INVALID_PRICE_MINOR", f"Non-integer price {price!r}") from exc


class DeterministicXmlParser:
    """Zero-LLM parser for structured tax/electronic documents (e.g. DTE XML).

    Produces `Taint.VERIFIED_DOC` only when all mandatory fields (including `uom_code`)
    are structurally present and valid.
    """

    def parse_dte_xml(self, raw_xml: str, *, proposal_id: str | None = None) -> InboundDocumentProposal:
        root = _xml_root(raw_xml)
        doc_type = _required_text(root, "DocType")
        if doc_type not in {member.value for member in DocumentType}:
            raise FlexibleEdgeRejection("UNKNOWN_DOC_TYPE", f"Unsupported DocType={doc_type!r}")
        lines_element = root.find("Lines")
        if lines_element is None:
            raise FlexibleEdgeRejection("MISSING_XML_LINES", "Missing <Lines> section")
        lines = tuple(_xml_line(index, item) for index, item in enumerate(lines_element.findall("Line"), start=1))
        if not lines:
            raise FlexibleEdgeRejection("EMPTY_XML_LINES", "Document contains zero lines")
        return InboundDocumentProposal(
            proposal_id=proposal_id or f"dte-{uuid.uuid4().hex[:12]}",
            taint=Taint.VERIFIED_DOC,
            source_sha256=sha256_hex(raw_xml.encode("utf-8")),
            doc_type=DocumentType(doc_type),
            claimed_supplier_tax_id=_required_text(root, "SupplierTaxId"),
            claimed_po_number=_required_text(root, "PoNumber"),
            claimed_doc_number=_required_text(root, "DocNumber"),
            currency=_required_text(root, "Currency"),
            lines=lines,
            abstention_flags=(),
        )


# -- unstructured documents: an untrusted extractor behind a strict boundary ---------------------------------


def _injected_keys(obj: Any, path: str = "root") -> list[str]:
    """Every place in the extractor's output where a control field appears, however deeply nested."""
    found: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            if str(key).strip().lower() in FORBIDDEN_INJECTION_KEYS:
                found.append(f"{path}.{key}")
            found.extend(_injected_keys(value, f"{path}.{key}"))
    elif isinstance(obj, list):
        for index, item in enumerate(obj):
            found.extend(_injected_keys(item, f"{path}[{index}]"))
    return found


def _require_uom_on_every_line(raw_out: dict[str, Any]) -> None:
    """Checked before the schema so the refusal names the real problem: a unit the ERP would have to guess."""
    raw_lines = raw_out.get("lines")
    for index, line in enumerate(raw_lines if isinstance(raw_lines, list) else [], start=1):
        if isinstance(line, dict) and not str(line.get("uom_code") or "").strip():
            raise FlexibleEdgeRejection(
                "MISSING_UOM_FAIL_CLOSED", f"Line {index} omitted uom_code; refusing to let ERP infer purchase unit."
            )


class UntrustedTransducerBoundary:
    """Sandboxed boundary wrapping any probabilistic extractor (LLM / OCR / Whisper).

    Guarantees:
      1. Obeys the autonomy controller's breaker: when wired to one (`breaker=`), it reads the
         persisted `llm_enabled` state on every call, so neither a restart nor a new boundary
         instance can switch the extractor back on. Without a breaker it is always enabled.
      2. Explicitly scans raw dict output for forbidden privilege/control keys (prompt injection).
      3. Stamps `Taint.UNTRUSTED_AI` unconditionally — caller cannot spoof `VERIFIED_DOC`.
      4. Tracks `p_e_agent` (rejections + abstentions over real extractions). Calls refused while the
         breaker is open are counted apart, so an open breaker cannot inflate the very rate that
         decides whether it may close again.
    """

    def __init__(self, extractor: Callable[[bytes], dict[str, Any]], *, breaker: LlmBreaker | None = None) -> None:
        self._extractor = extractor
        self._breaker = breaker
        self._attempts = 0
        self._accepted = 0
        self._rejected = 0
        self._breaker_short_circuits = 0

    @property
    def llm_enabled(self) -> bool:
        return True if self._breaker is None else self._breaker.llm_enabled

    def metrics(self) -> ExtractionMetrics:
        return ExtractionMetrics(
            total_attempts=self._attempts,
            accepted=self._accepted,
            rejected_or_abstained=self._rejected,
            breaker_short_circuits=self._breaker_short_circuits,
        )

    def extract(self, raw_document_bytes: bytes, *, proposal_id: str | None = None) -> InboundDocumentProposal:
        if not self.llm_enabled:
            self._breaker_short_circuits += 1
            raise FlexibleEdgeRejection(
                "LLM_CIRCUIT_BREAKER_OPEN",
                "Probabilistic ingestion disabled by B-pressure breaker; route to deterministic DTE/CSV.",
            )
        self._attempts += 1
        try:
            proposal = self._vetted(raw_document_bytes, proposal_id)
        except FlexibleEdgeRejection:
            self._rejected += 1
            raise
        self._accepted += 1
        return proposal

    def _vetted(self, raw_document_bytes: bytes, proposal_id: str | None) -> InboundDocumentProposal:
        """Everything an extraction must pass before it becomes a proposal."""
        raw_out = self._extractor(raw_document_bytes)
        if not isinstance(raw_out, dict):
            raise FlexibleEdgeRejection("NON_DICT_EXTRACTION", "Extractor did not return a JSON object.")
        injected = _injected_keys(raw_out)
        if injected:
            raise FlexibleEdgeRejection(
                "PROMPT_INJECTION_CONTROL_FIELD",
                f"Untrusted extractor attempted to set forbidden control field(s): {', '.join(injected)}",
            )
        _require_uom_on_every_line(raw_out)
        payload = {
            **raw_out,
            "schema_version": SCHEMA_VERSION,
            "proposal_id": proposal_id or raw_out.get("proposal_id") or f"ai-{uuid.uuid4().hex[:12]}",
            "taint": Taint.UNTRUSTED_AI,
            "source_sha256": sha256_hex(raw_document_bytes),
        }
        try:
            proposal = InboundDocumentProposal.model_validate(payload)
        except ValidationError as exc:
            raise FlexibleEdgeRejection("SCHEMA_VALIDATION_FAILED", str(exc)) from exc
        if proposal.abstention_flags:
            raise FlexibleEdgeRejection(
                "EXTRACTOR_ABSTAINED", f"Extractor flagged uncertainty: {', '.join(proposal.abstention_flags)}"
            )
        low_confidence = [line.line_no for line in proposal.lines if line.field_confidence < MIN_FIELD_CONFIDENCE]
        if low_confidence:
            raise FlexibleEdgeRejection(
                "LOW_CONFIDENCE_ABSTENTION",
                f"Line(s) {low_confidence} below {MIN_FIELD_CONFIDENCE} extraction confidence; "
                "routed to manual review.",
            )
        return proposal
