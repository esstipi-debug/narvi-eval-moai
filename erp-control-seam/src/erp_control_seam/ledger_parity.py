"""Document-by-document comparison of the subledger's bills with the external ledger.

Totals per purchase order are not enough: a bill voided and re-entered for the same amount to
another payee nets to zero, and so do two bills of the same amount swapped between two purchase
orders. So every difference is found on a document. All of them are read from ONE listing of the
ledger's live bills (`posted_bill_documents`), so every comparison sees the same moment:

  1. Every bill the subledger holds as POSTED must be in that listing under its `origin_ref`, with
     the same net amount, currency and supplier                   -> EXTERNAL_VOID_OR_EDIT
     A net within the ledger's `parity_policy` tolerance is allowed and still reported
                                                                   -> ROUNDING_TOLERATED (does not lock)
  2. Where the ledger computes tax, its gross must be net + tax, and its tax must still be what it
     was the first time the bill was read as posted               -> LEDGER_TOTALS_INCONSISTENT,
                                                                      EXTERNAL_TAX_EDIT
  3. Every bill in the listing must trace back to a subledger bill, posted or being posted right
     now (its own in-flight writes are not orphans)                -> ORPHAN_GL_ENTRY
  4. Every matched document must be filed under the same purchase order in both books. One that
     was moved is reported on the purchase order it left and on the one it landed on, document
     by document, so two moves cannot cancel each other           -> LEDGER_DRIFT
  5. One origin, one document: a second document listed for an origin that already has one is
     reported on its own, so a write that landed twice cannot hide behind the first
                                                                   -> DUPLICATE_ORIGIN

Only posted bills are compared: a draft purchase order edited directly in the ledger is not seen.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .adapters.port import EXACT_PARITY, LIVE_BILL_STATUSES, LedgerDocument, LedgerReader, ParityPolicy
from .ledger_types import BILL_PENDING_POST, BILL_POSTED


class BillBook(Protocol):
    """What the comparison needs from the subledger: its bills in a given status, one row per bill."""

    def bill_documents(self, status: str) -> list[dict]: ...


@dataclass(frozen=True)
class ReconciliationFinding:
    po_number: str
    kind: str  # see the module docstring
    reference: str
    subledger_minor: int
    external_gl_minor: int
    delta_minor: int
    blocking: bool = True  # False only for a difference the ledger's parity policy allows


def _policy_of(erp: LedgerReader) -> ParityPolicy:
    policy = getattr(erp, "parity_policy", None)
    return policy if isinstance(policy, ParityPolicy) else EXACT_PARITY


def _voided_or_edited(
    ledger: LedgerDocument | None, bill: dict, policy: ParityPolicy
) -> ReconciliationFinding | None:
    """`ledger` is the live document listed for the bill's origin, or None when none is listed."""
    amount, reference = bill["amount_minor"], bill["erp_external_ref"]
    if ledger is None:
        return ReconciliationFinding(bill["po_number"], "EXTERNAL_VOID_OR_EDIT", reference, amount, 0, amount)
    delta = amount - ledger["amount_minor"]
    same_party = (ledger["currency"], ledger["supplier_tax_id"]) == (bill["currency"], bill["supplier_tax_id"])
    if same_party and delta == 0:
        return None
    tolerated = same_party and abs(delta) <= policy.net_tolerance_minor
    return ReconciliationFinding(
        po_number=bill["po_number"],
        kind="ROUNDING_TOLERATED" if tolerated else "EXTERNAL_VOID_OR_EDIT",
        reference=reference,
        subledger_minor=amount,
        external_gl_minor=ledger["amount_minor"],
        delta_minor=delta,
        blocking=not tolerated,
    )


def _tax_findings(ledger: LedgerDocument, bill: dict) -> list[ReconciliationFinding]:
    """Where the ledger reports tax: its gross must add up, and its tax must not move after it was first read."""
    tax, gross = ledger.get("tax_amount_minor"), ledger.get("gross_amount_minor")
    baseline = ledger.get("tax_baseline_minor")
    po, reference, found = bill["po_number"], bill["erp_external_ref"], []
    if tax is not None and gross is not None and gross != ledger["amount_minor"] + tax:
        expected = ledger["amount_minor"] + tax
        found.append(
            ReconciliationFinding(po, "LEDGER_TOTALS_INCONSISTENT", reference, expected, gross, expected - gross)
        )
    if tax is not None and baseline is not None and tax != baseline:
        found.append(ReconciliationFinding(po, "EXTERNAL_TAX_EDIT", reference, baseline, tax, baseline - tax))
    return found


def _misfiled(bill: dict, ledger_po: str) -> list[ReconciliationFinding]:
    """A matched document filed under another purchase order: what its own PO lost and what the other gained."""
    amount, reference = bill["amount_minor"], bill["erp_external_ref"]
    return [
        ReconciliationFinding(bill["po_number"], "LEDGER_DRIFT", reference, amount, 0, amount),
        ReconciliationFinding(ledger_po, "LEDGER_DRIFT", reference, 0, amount, -amount),
    ]


def _unmatched(kind: str, document: LedgerDocument) -> ReconciliationFinding:
    """A ledger document no subledger bill accounts for: everything it carries is a difference."""
    amount = document["amount_minor"]
    return ReconciliationFinding(document["po_number"], kind, document["external_id"], 0, amount, -amount)


def _once_each(listing: list[LedgerDocument]) -> list[LedgerDocument]:
    """The listing with each document once: a page that repeats a row is not a second document."""
    seen: set[str] = set()
    unique = []
    for document in listing:
        if document["external_id"] not in seen:
            seen.add(document["external_id"])
            unique.append(document)
    return unique


def _first_per_origin(listing: list[LedgerDocument]) -> tuple[dict[str, LedgerDocument], set[int]]:
    """The first listed document of each origin, and the positions of every later one for the same origin."""
    first: dict[str, LedgerDocument] = {}
    repeated: set[int] = set()
    for position, document in enumerate(listing):
        origin = document["origin_ref"]
        if origin is None:
            continue
        if origin in first:
            repeated.add(position)
        else:
            first[origin] = document
    return first, repeated


def _bill_findings(bill: dict, ledger: LedgerDocument | None, policy: ParityPolicy) -> list[ReconciliationFinding]:
    """What differs on one subledger bill: its document missing, voided or edited, and its tax."""
    finding = _voided_or_edited(ledger, bill, policy)
    found = [] if finding is None else [finding]
    if ledger is not None:
        found.extend(_tax_findings(ledger, bill))
    return found


def ledger_findings(subledger: BillBook, erp: LedgerReader) -> list[ReconciliationFinding]:
    """Every difference between the two books right now. Read-only: it locks and degrades nothing."""
    policy = _policy_of(erp)
    posted = subledger.bill_documents(BILL_POSTED)
    live = [document for document in erp.posted_bill_documents() if document["status"] in LIVE_BILL_STATUSES]
    listing = _once_each(live)
    by_origin, repeated = _first_per_origin(listing)

    findings = [
        finding
        for bill in posted
        for finding in _bill_findings(bill, by_origin.get(bill["erp_external_ref"]), policy)
    ]
    broken_refs = {finding.reference for finding in findings if finding.kind == "EXTERNAL_VOID_OR_EDIT"}
    accounted = {bill["erp_external_ref"] for bill in posted}
    accounted |= {bill["erp_external_ref"] for bill in subledger.bill_documents(BILL_PENDING_POST)}
    for position, document in enumerate(listing):
        if position in repeated:
            findings.append(_unmatched("DUPLICATE_ORIGIN", document))
        elif document["origin_ref"] not in accounted:
            findings.append(_unmatched("ORPHAN_GL_ENTRY", document))

    for bill in posted:
        reference = bill["erp_external_ref"]
        if reference not in broken_refs and by_origin[reference]["po_number"] != bill["po_number"]:
            findings.extend(_misfiled(bill, by_origin[reference]["po_number"]))
    return findings
