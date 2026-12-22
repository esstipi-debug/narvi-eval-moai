"""Value types shared by the rigid core: catalog, purchase-order lines, staged proposals and its error.

They live apart from `subledger` so the modules that build on the subledger (site receiving,
reconciliation) can name them without importing the subledger itself.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from .crypto import canonical_hash
from .wire import (
    CommandLine,
    LedgerOperation,
    RiskTier,
    Taint,
    derive_risk_tier,
    ledger_content_body,
    parse_decimal,
)


PO_DRAFT, PO_OPEN, PO_CANCELLING, PO_CANCELLED, PO_CLOSED = "DRAFT", "OPEN", "CANCELLING", "CANCELLED", "CLOSED"
BILL_PENDING_POST, BILL_POSTED, BILL_ABORTED = "PENDING_POST", "POSTED", "ABORTED"


class SubledgerInvariantError(Exception):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class SkuMaster:
    sku: str
    uom_code: str
    standard_cost_minor: int
    unit_weight_grams: int
    currency: str = "USD"


@dataclass(frozen=True)
class PoLineRecord:
    po_number: str
    supplier_tax_id: str
    sku: str
    uom_code: str
    ordered_qty: Decimal
    unit_price_minor: int
    currency: str


@dataclass(frozen=True)
class StagedOperationProposal:
    """Output of the deterministic core before governance/policy evaluation."""

    idempotency_key: str
    erp_external_ref: str
    operation: LedgerOperation
    po_number: str
    supplier_tax_id: str
    doc_number: str
    currency: str
    lines: tuple[CommandLine, ...]
    risk_tier: RiskTier
    source_taint: Taint
    computed_exposure_minor: int
    content_hash_sha256: str
    source_document_sha256: str | None = None
    match_notes: tuple[str, ...] = ()
    initiator_id: str | None = None


class BillDocument(Protocol):
    """What the subledger needs to know about a bill: a staged proposal or a cleared command."""

    idempotency_key: str
    erp_external_ref: str
    po_number: str
    supplier_tax_id: str
    doc_number: str
    currency: str
    lines: tuple[CommandLine, ...]
    source_document_sha256: str | None


def build_staged(
    *,
    key_prefix: str,
    identity: dict,
    operation: LedgerOperation,
    po_number: str,
    supplier_tax_id: str,
    doc_number: str,
    currency: str,
    lines: tuple[CommandLine, ...],
    source_taint: Taint,
    computed_exposure_minor: int,
    source_document_sha256: str | None = None,
    match_notes: tuple[str, ...] = (),
    initiator_id: str | None = None,
) -> StagedOperationProposal:
    """Derive the idempotency key, the ERP reference, the risk tier and the content hash in one place."""
    idempotency_key = key_prefix + canonical_hash(identity)[:16]
    erp_external_ref = f"NARVI:{idempotency_key}"
    risk_tier = derive_risk_tier(operation)
    body = ledger_content_body(
        operation=operation,
        po_number=po_number,
        supplier_tax_id=supplier_tax_id,
        doc_number=doc_number,
        currency=currency,
        risk_tier=risk_tier,
        computed_exposure_minor=computed_exposure_minor,
        erp_external_ref=erp_external_ref,
        source_taint=source_taint,
        source_document_sha256=source_document_sha256,
        lines=lines,
        initiator_id=initiator_id,
    )
    return StagedOperationProposal(
        idempotency_key=idempotency_key,
        erp_external_ref=erp_external_ref,
        operation=operation,
        po_number=po_number,
        supplier_tax_id=supplier_tax_id,
        doc_number=doc_number,
        currency=currency,
        lines=lines,
        risk_tier=risk_tier,
        source_taint=source_taint,
        computed_exposure_minor=computed_exposure_minor,
        content_hash_sha256=canonical_hash(body),
        source_document_sha256=source_document_sha256,
        match_notes=match_notes,
        initiator_id=initiator_id,
    )


def qty_by_sku(lines: tuple[CommandLine, ...]) -> dict[str, Decimal]:
    """Total quantity per SKU over every line of a document."""
    totals: dict[str, Decimal] = {}
    for line in lines:
        totals[line.sku] = totals.get(line.sku, Decimal("0")) + parse_decimal(line.qty_decimal)
    return totals


class MasterCatalog:
    def __init__(self) -> None:
        self._skus: dict[str, SkuMaster] = {}
        self._suppliers: dict[str, str] = {}  # tax_id -> display_name

    def add_sku(self, sku: SkuMaster) -> None:
        self._skus[sku.sku] = sku

    def add_supplier(self, tax_id: str, name: str) -> None:
        self._suppliers[tax_id.strip()] = name.strip()

    def get_sku(self, sku: str) -> SkuMaster | None:
        return self._skus.get(sku)

    def has_supplier(self, tax_id: str) -> bool:
        return tax_id.strip() in self._suppliers
