"""QuickBooks Online over the Accounting API v3: one company (realm) per connector.

What the connector relies on, and where it was read (2026-11-19; links in docs/connectors/SOURCES.md):

  - Paths: create `POST /v3/company/<realmId>/<entity>`, read `GET .../<entity>/<id>`, query
    `GET .../query?query=<select>`, delete `POST .../<entity>?operation=delete` with `{"Id",
    "SyncToken"}`, answered `{"<Entity>": {..., "status": "Deleted"}}` (developer.intuit.com "REST
    API features" and the Bill page). The official .NET and Java SDKs build the same URLs with the
    entity lower-cased and `minorversion` on every call; the error detail carries `intuit_tid`.
  - `requestid` on writes: "If our service receives another request with the same request ID ... it
    can recognize and send the same response for the original request"; up to 50 characters, unique
    per company ("Basic field definitions"). It may also come back as error 600 (Duplicate Request
    ID); that is never taken as a refusal. Here it is derived from the operation and the origin, so
    a resend after a lost answer carries the same one.
  - A Bill has no draft or pending state the API can set (Bill page; in the SDK schema the only
    approval field, TxnApprovalInfo, is read-only), so bills land posted: `landing="direct"` only.
  - DocNumber: at most 21 characters (Finance.xsd, Transaction.DocNumber), unique per company and
    transaction type, refused when repeated (6140), and "not a system-level idempotency key". The
    seam's origin has no field QuickBooks keeps unique, so a document is found by vendor plus
    DocNumber and tied to its origin only through an intent this connector recorded
    (`_origin_by_natural_key`); one that no intent of this origin explains is refused before
    anything is sent (DOC_NUMBER_TAKEN_IN_LEDGER), never adopted.
  - SyncToken: "another application's request to modify the entity with the same SyncToken will
    fail" (IntuitBaseTypes.xsd, IntuitEntity.SyncToken); 5010 is a stale object. A draft PO is read
    fresh and deleted with that SyncToken: an edit that lands in between is a definite refusal.
  - LinkedTxn with TxnType PurchaseOrder links a bill to its PO (Bill page): the PO number is read
    back from it, at the bill or at the line level.
  - Tax: GlobalTaxCalculation is TaxExcluded, TaxInclusive or NotApplicable (Finance.xsd), "not
    applicable to US companies; required for non-US companies": the caller says which company it is
    (`global_tax_calculation`). The seam signs net amounts, so only TaxExcluded is ever sent. TotalAmt
    "includes all charges, allowances, taxes" (Finance.xsd, PurchaseByVendor.TotalAmt) and
    TxnTaxDetail.TotalTax is the tax: the net is the sum of the expense lines, or TotalAmt minus
    TotalTax on a tax-inclusive bill.
  - A 200 "may contain a Fault element that identifies the error"; Fault holds `type` and
    `Error[{code, Message, Detail}]` (IntuitRestServiceDef.xsd). 610 is an object that is not there.
  - Throttling answers 429, "wait 60 seconds before retrying"; a request may run up to 120 seconds,
    so `min_recovery_age_seconds` must be above that; a query returns at most 1000 entities, paged
    with startPosition and maxResults ("Limits and throttles"; .NET SDK DataService.FindAll).

Not found in what was read, and kept out of the connector's way: how a quote is escaped in the query
language (a DocNumber that would need it is refused before anything is sent) and the order of query
pages (a page that repeats a bill is refused). Assumed, and played the same way by
tests/fakes/quickbooks.py: the line shape of a PurchaseOrder (taken to be the Bill's) and the rest of
`known_gaps`; to be checked against a sandbox company.
"""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from urllib.parse import quote

from ...wire import SignedLedgerCommand, line_amount_minor, parse_decimal
from ..money import from_minor, to_minor
from ..port import (
    DOC_DRAFT,
    ConnectorCapabilities,
    LedgerDocument,
    LedgerOutcomeUnknown,
    LedgerReadError,
    WritebackExecutionError,
)
from .base import (
    BILL,
    DRAFT_PO,
    MAX_LISTED_DOCUMENTS,
    UNLINKED_PO,
    ErpReadError,
    LiveLedgerConnector,
    RetryPolicy,
    nothing_sent_code,
    require_safe_id,
)
from .jsonwire import JsonWireError, dumps_exact, loads_exact
from .state import clip
from .transport import HttpRequest, HttpResponse

API = "/v3/company"
MINOR_VERSION = "75"  # the latest minor version the official Java SDK pins (intuit-default-config.xml)
ENTITY_OF_KIND = {BILL: "Bill", DRAFT_PO: "PurchaseOrder"}
ITEM_LINE, ACCOUNT_LINE = "ItemBasedExpenseLineDetail", "AccountBasedExpenseLineDetail"
TAX_EXCLUDED, TAX_INCLUSIVE = "TaxExcluded", "TaxInclusive"
DOC_NUMBER_MAX = 21
PAGE_SIZE = 1000  # the most one query returns
MAX_PAGES = 10_000
PROCESSING_CEILING_SECONDS = 120.0  # "Any requests that take longer than 120 seconds to execute will time out"
THROTTLE_WAIT_SECONDS = 60.0  # "wait 60 seconds before retrying the request"
DUPLICATE_REQUEST_ID, OBJECT_NOT_FOUND = "600", "610"
APPROVAL_PENDING = frozenset({"PENDING_APPROVAL", "REQUIRES_APPROVAL", "IN_PROGRESS"})
APPROVAL_REJECTED = "REJECTED"
GONE_STATUSES = frozenset({"Voided", "Deleted"})  # IntuitEntity.status (EntityStatusEnum)

QUICKBOOKS_CAPABILITIES = ConnectorCapabilities(
    connector="quickbooks",
    verification="contract-mock",
    supports_native_fencing=False,
    supports_unique_origin_key=False,
    supports_retry_idempotency_key=True,
    supports_optimistic_etag=True,
    supports_draft_delete=True,
    supports_bill_staging=False,
    supports_native_po_link=True,
    tax_and_rounding_model=(
        "ERP_COMPUTES_ON_NET_LINES: lines go out net, Amount = qty x unit price rounded half-up per line (the "
        "seam's rule), TaxExcluded for a non-US company and no tax model for a US one; QuickBooks computes "
        "TxnTaxDetail.TotalTax and TotalAmt (gross). The net read back is the sum of the expense lines, or TotalAmt "
        "minus TotalTax on a tax-inclusive bill; the tax is frozen the first time the bill is read as posted"
    ),
    min_recovery_age_seconds=PROCESSING_CEILING_SECONDS + 1,  # each instance sets its own, above 120 s
    processing_ceiling_seconds=PROCESSING_CEILING_SECONDS,
    known_gaps=(
        "NO_NATIVE_FENCING: QuickBooks takes no fencing token; a create that already left can land after recovery "
        "gave it up (a request may run 120 s). BidirectionalReconciler lists it as ORPHAN_GL_ENTRY and locks the PO",
        "NO_UNIQUE_ORIGIN_KEY: no QuickBooks field keeps the seam's origin unique; a document is tied to it through "
        "the notebook or, after a lost answer, by vendor plus DocNumber under an intent of this connector; one no "
        "single intent explains is listed as an orphan",
        "NO_BILL_STAGING: a Bill has no draft or pending state the API can set (TxnApprovalInfo is read-only); "
        "every bill posts as it is written, so the connector is built with landing='direct'",
        "NOT_RUN_AGAINST_A_LIVE_LEDGER: built from the official SDK schemas and developer.intuit.com, tested "
        "against tests/fakes/quickbooks.py",
        "DOC_NUMBER_UNIQUE_PER_COMPANY: QuickBooks can refuse a DocNumber already used by that transaction type in "
        "the company, whatever the vendor (6140; whether that depends on a company preference was not found); "
        "the connector refuses such a document before it is sent (DOC_NUMBER_TAKEN_IN_LEDGER), voided or not, and "
        "it needs a person",
        "REQUEST_ID_REPLAYS_REFUSALS: the request id comes from the origin, so the same origin sent again after a "
        "refusal may get the first refusal back while QuickBooks remembers the id; a retry then needs a revision",
        "QUERY_LITERALS_RESTRICTED: the query language's escaping rules were not found; a DocNumber with a quote, a "
        "backslash or a non-printing character is refused before anything is sent (DOC_NUMBER_NOT_QUERYABLE)",
        "LISTING_PAGED_BY_POSITION: bills are listed 1000 at a time by position; a page that repeats a bill is "
        "refused, but a bill deleted during the listing can push another out of it until the next reconciliation",
        "LINE_AMOUNT_ROUNDING_ASSUMED: if QuickBooks compares Amount with qty x unit price exactly, a line with a "
        "fraction of a cent is refused (6070): a definite refusal, nothing written",
        "APPROVAL_WORKFLOW_READ_AS_NAMED: TxnApprovalInfo of a company approval workflow is read as its names say "
        "(pending is staged, rejected is not live); its accounting effect was not found in the sources read",
        "FIELD_NAMES_PARTLY_ASSUMED: the PurchaseOrder line shape, CurrencyRef on every transaction and the status "
        "Voided on a voided bill are assumptions; a voided bill without it still reads with amounts that differ",
        "TAX_BASELINE_AT_FIRST_POSTED_READ: a tax edit made in QuickBooks before the first read of the posted bill "
        "is not seen",
    ),
)


def throttle_retry(sleep: Callable[[float], None] = time.sleep) -> RetryPolicy:
    """One documented wait of 60 s after a 429, then the write is refused as ERP_RATE_LIMITED."""
    return RetryPolicy(max_attempts=2, base_delay_seconds=THROTTLE_WAIT_SECONDS,
                       max_delay_seconds=THROTTLE_WAIT_SECONDS, sleep=sleep)  # fmt: skip


def natural_key_of(vendor_id: str, doc_number: str) -> str:
    """The key a document is found by: its vendor's QuickBooks id and its DocNumber."""
    return f"{vendor_id}|{doc_number}"


def natural_key_parts(key: str) -> tuple[str, str]:
    vendor_id, _, doc_number = key.partition("|")  # a vendor id is a safe id: it holds no "|"
    return vendor_id, doc_number


def queryable(doc_number: str) -> bool:
    """A DocNumber that can sit between single quotes with nothing to escape: printable, no quote, no backslash."""
    return 0 < len(doc_number) <= DOC_NUMBER_MAX and doc_number.isprintable() and not {"'", "\\"} & set(doc_number)


@dataclass(frozen=True)
class _Fault:
    kind: str
    codes: frozenset[str]


class QuickBooksConnector(LiveLedgerConnector):
    """See the module docstring. `transport` must already carry the company's OAuth 2.0 token."""

    TEMPLATE = QUICKBOOKS_CAPABILITIES

    def __init__(
        self,
        *,
        realm_id: str,
        global_tax_calculation: str | None,
        min_recovery_age_seconds: float,
        retry: RetryPolicy | None = None,
        **options: Any,
    ) -> None:
        if not isinstance(realm_id, str) or not _SAFE.fullmatch(realm_id):
            raise ValueError(f"realm_id must be the company's id (letters, digits, _ or -), got {realm_id!r}.")
        if global_tax_calculation not in (None, TAX_EXCLUDED):
            raise ValueError("global_tax_calculation is None for a US company and 'TaxExcluded' otherwise: the seam "
                             f"signs amounts net of tax; got {global_tax_calculation!r}.")  # fmt: skip
        self.realm_id = realm_id
        self.global_tax_calculation = global_tax_calculation
        self._last_fault: _Fault | None = None
        # The template's processing ceiling makes the port refuse an age of 120 s or less.
        super().__init__(min_recovery_age_seconds=min_recovery_age_seconds, retry=retry or throttle_retry(), **options)

    # -- requests ----------------------------------------------------------------------------------

    def _resource(self, entity: str) -> str:
        return f"{API}/{_path(self.realm_id)}/{entity.lower()}"

    @staticmethod
    def _params(**extra: str) -> dict[str, str]:
        return {"minorversion": MINOR_VERSION, **extra}

    def _error_code(self, response: HttpResponse) -> str:
        """QuickBooks' fault type and codes, and its intuit_tid, as plain tokens.

        The base calls this on every refused answer; the fault is also remembered, so `_written` and
        `_read_body` can tell 600 and 610 apart from other refusals. One thread uses a connector at a
        time, as its notebook's SQLite connection requires.
        """
        try:
            body = loads_exact(response.body)
        except JsonWireError:
            body = None
        self._last_fault = _fault_of(body)
        tid = response.header("intuit_tid") or ""
        parts = (_fault_text(self._last_fault), f"intuit_tid={tid}" if _TOKEN.fullmatch(tid) else "")
        return " ".join(part for part in parts if part)

    def _last_codes(self) -> frozenset[str]:
        return self._last_fault.codes if self._last_fault is not None else frozenset()

    def _written(self, request: HttpRequest, entity: str, *, gone_is_done: bool = False) -> dict | None:
        """Send a write and return the entity QuickBooks answered; None only when `gone_is_done` and it is gone."""
        what = f"{request.method} {request.path}"
        self._last_fault = None
        try:
            response = self._write(request, gone_is_done=gone_is_done)
        except WritebackExecutionError as refusal:
            codes = self._last_codes() if refusal.code == "ERP_REJECTED" else frozenset()
            if gone_is_done and OBJECT_NOT_FOUND in codes:
                return None
            if DUPLICATE_REQUEST_ID in codes:
                raise LedgerOutcomeUnknown(f"{what}: QuickBooks saw this request id before (600); the first "
                                           "request may have written") from refusal  # fmt: skip
            raise
        if response.status == 404:  # only with gone_is_done: already deleted
            return None
        return self._answered(response, entity, what, gone_is_done=gone_is_done)

    @staticmethod
    def _answered(response: HttpResponse, entity: str, what: str, *, gone_is_done: bool) -> dict | None:
        """A 2xx: the write may have happened, so anything but the entity or a Fault is an unknown outcome."""
        try:
            body = loads_exact(response.body)
        except JsonWireError as broken:
            raise LedgerOutcomeUnknown(f"{what} answered {response.status} unreadably ({broken.code})") from broken
        fault = _fault_of(body)
        if fault is not None:
            if gone_is_done and OBJECT_NOT_FOUND in fault.codes:
                return None
            raise _refusal_in_answer(fault, what)
        record = body.get(entity) if isinstance(body, dict) else None
        if not isinstance(record, dict):
            raise LedgerOutcomeUnknown(f"{what} answered {response.status} without the {entity}; it may have written")
        return record

    def _read_body(self, request: HttpRequest) -> dict | None:
        """A read's JSON object; None when QuickBooks says the object is not there (404 or 610)."""
        self._last_fault = None
        try:
            response = self._read(request)
        except ErpReadError:
            if OBJECT_NOT_FOUND in self._last_codes():
                return None
            raise
        if response is None:
            return None
        what = f"{request.method} {request.path}"
        try:
            body = loads_exact(response.body)
        except JsonWireError as broken:
            raise ErpReadError(f"{what}: unreadable answer ({broken.code})", status=response.status) from broken
        fault = _fault_of(body)
        if fault is not None and OBJECT_NOT_FOUND in fault.codes:
            return None
        if fault is not None or not isinstance(body, dict):
            code = "ERP_AUTH_REJECTED" if fault is not None and _is_auth(fault) else "ERP_UNREADABLE"
            raise ErpReadError(f"{what} answered {response.status} {_fault_text(fault)}".strip(),
                               status=response.status, code=code)  # fmt: skip
        return body

    # -- writes ------------------------------------------------------------------------------------

    def _missing_links(self, cmd: SignedLedgerCommand) -> list[str]:
        if cmd.operation.value == BILL and self._po_id(cmd.po_number) is None:
            return [f"purchase order {cmd.po_number} (not created through this connector)"]
        return []

    def _po_id(self, po_number: str) -> str | None:
        return self.state.erp_po_id_of(po_number) or self.master.purchase_orders.get(po_number)

    def _natural_key(self, cmd: SignedLedgerCommand) -> str:
        """Vendor plus DocNumber; a number QuickBooks would cut or that cannot be queried safely is refused here."""
        number = cmd.doc_number if cmd.operation.value == BILL else cmd.po_number
        if len(number) > DOC_NUMBER_MAX:
            raise WritebackExecutionError("DOC_NUMBER_TOO_LONG", f"Nothing sent: {number!r} is over "
                                          f"{DOC_NUMBER_MAX} characters, and it is never cut.")  # fmt: skip
        if not queryable(number):
            raise WritebackExecutionError("DOC_NUMBER_NOT_QUERYABLE", f"Nothing sent: {number!r} holds a "
                                          "character a query could not carry safely.")  # fmt: skip
        return natural_key_of(self.master.vendors[cmd.supplier_tax_id], number)

    def _header(self, cmd: SignedLedgerCommand, number: str) -> dict:
        body: dict = {
            "DocNumber": number,
            "VendorRef": {"value": self.master.vendors[cmd.supplier_tax_id]},
            "CurrencyRef": {"value": self.master.currency(cmd.currency)},
            "PrivateNote": cmd.erp_external_ref,  # for the people reading the ledger; never read back as a key
            "Line": [_line(line.qty_decimal, line.unit_price_minor, self.master.items[line.sku], cmd.currency)
                     for line in cmd.lines],  # fmt: skip
        }
        if self.global_tax_calculation is not None:
            body["GlobalTaxCalculation"] = self.global_tax_calculation
        return body

    def _send_create(self, cmd: SignedLedgerCommand) -> str:
        kind = cmd.operation.value
        entity = ENTITY_OF_KIND[kind]
        body = self._header(cmd, cmd.po_number if kind == DRAFT_PO else cmd.doc_number)
        if kind == BILL:
            body["LinkedTxn"] = [{"TxnId": self._po_id(cmd.po_number), "TxnType": "PurchaseOrder"}]
        request_id = _request_id("create", self.realm_id, cmd.erp_external_ref)
        request = HttpRequest("POST", self._resource(entity), params=self._params(requestid=request_id),
                              headers=_JSON_HEADERS, body=dumps_exact(body))  # fmt: skip
        record = self._written(request, entity) or {}
        try:
            return self._raw_id(record)
        except ErpReadError as unsafe:
            raise LedgerOutcomeUnknown(f"the {entity} was written but its id cannot be used ({unsafe})") from unsafe

    def _delete_draft(self, external_id: str) -> None:
        """Delete with the SyncToken of a fresh read; a draft already gone is done. A read that fails sends nothing."""
        try:
            current = self._get(DRAFT_PO, external_id)
        except LedgerReadError as unread:
            code = nothing_sent_code(unread) if isinstance(unread, ErpReadError) else "ERP_UNREADABLE"
            raise WritebackExecutionError(code, f"Nothing deleted: {external_id} could not be read first.") from unread
        if current is None:
            return
        token = current.get("SyncToken")
        if not isinstance(token, str) or not _SAFE.fullmatch(token):
            raise WritebackExecutionError(
                "ERP_UNREADABLE", f"Nothing deleted: PurchaseOrder {external_id} came without a SyncToken to send back."
            )
        params = self._params(operation="delete", requestid=_request_id("delete", self.realm_id, external_id, token))
        request = HttpRequest("POST", self._resource("PurchaseOrder"), params=params, headers=_JSON_HEADERS,
                              body=dumps_exact({"Id": external_id, "SyncToken": token}))  # fmt: skip
        deleted = self._written(request, "PurchaseOrder", gone_is_done=True)
        if deleted is not None and deleted.get("status") != "Deleted":
            raise LedgerOutcomeUnknown(f"the delete of PurchaseOrder {external_id} answered without status Deleted")

    # -- reads -------------------------------------------------------------------------------------

    def _get(self, kind: str, external_id: str) -> dict | None:
        entity = ENTITY_OF_KIND[kind]
        request = HttpRequest("GET", f"{self._resource(entity)}/{_path(external_id)}", params=self._params(),
                              headers=_ACCEPT_JSON)  # fmt: skip
        body = self._read_body(request)
        if body is None:
            return None
        record = body.get(entity)
        if not isinstance(record, dict):
            raise ErpReadError(f"{entity} {external_id}: the answer holds no {entity}", status=None,
                               code="ERP_UNREADABLE")  # fmt: skip
        return record

    def _query_page(self, select: str, entity: str, start: int) -> list[dict]:
        text = f"{select} startPosition {start} maxResults {PAGE_SIZE}"
        request = HttpRequest("GET", f"{API}/{_path(self.realm_id)}/query", params=self._params(query=text),
                              headers=_ACCEPT_JSON)  # fmt: skip
        body = self._read_body(request)
        page = body.get("QueryResponse") if body is not None else None
        rows = page.get(entity, []) if isinstance(page, dict) else None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ErpReadError(f"the {entity} query answered a page that cannot be read", status=None,
                               code="ERP_UNREADABLE")  # fmt: skip
        if rows and (_count(page, "maxResults"), _count(page, "startPosition")) != (len(rows), start):
            raise ErpReadError(f"the {entity} query answered a page whose count or position does not match its "
                               "rows", status=None, code="ERP_UNREADABLE")  # fmt: skip
        return rows

    def _query_all(self, select: str, entity: str) -> list[dict]:
        """Every row, page by page; a row listed twice, or more than a listing may hold, stops the read at once."""
        rows: list[dict] = []
        seen: set[str] = set()
        for page in range(MAX_PAGES):
            batch = self._query_page(select, entity, page * PAGE_SIZE + 1)
            for row in batch:
                external_id = self._raw_id(row)
                if external_id in seen:
                    raise ErpReadError(f"the {entity} query listed one document twice while paging; the listing is "
                                       "not a snapshot", status=None, code="ERP_UNREADABLE")  # fmt: skip
                seen.add(external_id)
            rows += batch
            if len(rows) > MAX_LISTED_DOCUMENTS:
                raise ErpReadError(f"the {entity} query listed more than {MAX_LISTED_DOCUMENTS}; scope the listing",
                                   status=None, code="ERP_UNREADABLE")  # fmt: skip
            if len(batch) < PAGE_SIZE:
                return rows
        raise ErpReadError(f"the {entity} query kept paging past {MAX_PAGES} pages", status=None,
                           code="ERP_UNREADABLE")  # fmt: skip

    def _lookup_unbound(self, origin: str, kind: str, natural_key: str | None) -> tuple[str, dict] | None:
        """The document this origin's own write left under vendor plus DocNumber, if one did.

        Taken only once `_adoptable` says a create of this origin went out; documents bound to another
        origin are never this one's. Before the first send, a document holding the number is refused by
        the base (`_live_document_under_key`), never adopted.
        """
        if natural_key is None:
            return None
        vendor, number = natural_key_parts(natural_key)
        mine = [raw for raw in self._numbered(kind, number)
                if _ref(raw, "VendorRef") == vendor and self.state.binding_of(self._raw_id(raw)) is None]  # fmt: skip
        if not mine or not self._adoptable(origin, kind, natural_key):
            return None
        first = min(mine, key=lambda raw: _id_order(self._raw_id(raw)))
        return self._raw_id(first), first

    def _live_documents_under_key(self, origin: str, kind: str, natural_key: str) -> list[tuple[str, bool]]:
        """Any document of that type numbered so, whatever its vendor and status: QuickBooks keeps a DocNumber per
        company and transaction type (6140), and whether a voided one still holds it was not found. Only one of
        the same vendor may be this connector's write."""
        del origin
        vendor, number = natural_key_parts(natural_key)
        held = sorted(self._numbered(kind, number), key=lambda raw: _id_order(self._raw_id(raw)))
        return [(self._raw_id(raw), _ref(raw, "VendorRef") == vendor) for raw in held]

    def _numbered(self, kind: str, number: str) -> list[dict]:
        entity = ENTITY_OF_KIND[kind]
        select = f"select * from {entity} where DocNumber = {_literal(number)}"  # noqa: S608  (checked literal)
        return [raw for raw in self._query_all(select, entity) if raw.get("DocNumber") == number]

    def _list_bills(self) -> list[dict]:
        return self._query_all("select * from Bill", "Bill")

    def _raw_id(self, raw: dict) -> str:
        return require_safe_id(raw.get("Id"))

    def _origin_marked_on(self, raw: dict) -> str | None:
        vendor, number = _ref(raw, "VendorRef"), raw.get("DocNumber")
        if vendor is None or not isinstance(number, str):
            return None
        return self._origin_by_natural_key(BILL, natural_key_of(vendor, number))

    def _document(self, raw: dict, kind: str, origin: str | None) -> LedgerDocument:
        code = _ref(raw, "CurrencyRef")
        currency = self.master.reverse(self.master.currencies, code) or str(code)
        net, tax, gross = _amounts(raw, currency)
        vendor = _ref(raw, "VendorRef")
        common = {
            "external_id": self._raw_id(raw),
            "origin": origin,
            "kind": kind,
            "supplier_tax_id": self.master.reverse(self.master.vendors, vendor)
            or f"quickbooks:vendor:{clip(vendor, 64)}",
            "currency": currency,
            "net_minor": net,
        }
        if kind == DRAFT_PO:
            return self._assemble(**common, po_number=str(raw.get("DocNumber", "")), status=DOC_DRAFT)
        return self._assemble(
            **common, po_number=self._po_number(raw), status=_bill_status(raw), tax_minor=tax, gross_minor=gross
        )

    def _po_number(self, raw: dict) -> str:
        ids = _linked_po_ids(raw)
        if not ids:
            return UNLINKED_PO
        if len(ids) > 1:
            return f"quickbooks:po:{'+'.join(ids)}"  # matches no purchase order of the seam: reported as drift
        known = self.state.po_number_of(ids[0]) or self.master.reverse(self.master.purchase_orders, ids[0])
        return known or f"quickbooks:po:{ids[0]}"


_JSON_HEADERS = {"Content-Type": "application/json", "Accept": "application/json"}
_ACCEPT_JSON = {"Accept": "application/json"}
_SAFE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_TOKEN = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_AUTH_FAULTS = frozenset({"authenticationfault", "authorizationfault", "authorizatonfault", "authentication",
                          "authorization", "applicationauthenticationfailed"})  # fmt: skip
_VALIDATION_FAULTS = frozenset({"validationfault", "validation"})


def _path(segment: str) -> str:
    """One URL path segment: every reserved character escaped, `/` included."""
    return quote(segment, safe="")


def _request_id(*parts: str) -> str:
    """32 hex characters, the shape the official SDKs send, the same for the same operation on the same thing."""
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:32]


def _literal(doc_number: str) -> str:
    """A DocNumber as a query literal; one that would need escaping never reaches a query."""
    if not queryable(doc_number):
        raise ErpReadError(f"{doc_number!r} cannot be queried safely", status=None, code="DOC_NUMBER_NOT_QUERYABLE")
    return f"'{doc_number}'"


def _line(qty_text: str, unit_price_minor: int, item_id: str, currency: str) -> dict:
    qty = parse_decimal(qty_text)
    detail = {"ItemRef": {"value": item_id}, "Qty": qty, "UnitPrice": from_minor(unit_price_minor, currency)}
    amount = from_minor(line_amount_minor(qty, unit_price_minor), currency)
    return {"DetailType": ITEM_LINE, "Amount": amount, ITEM_LINE: detail}


def _fault_of(body: object) -> _Fault | None:
    fault = body.get("Fault") if isinstance(body, dict) else None
    if fault is None:
        return None
    errors = fault.get("Error") if isinstance(fault, dict) else None
    codes = frozenset(
        error["code"] for error in (errors if isinstance(errors, list) else [])
        if isinstance(error, dict) and isinstance(error.get("code"), str) and _TOKEN.fullmatch(error["code"])
    )  # fmt: skip
    kind = fault.get("type") if isinstance(fault, dict) else None
    return _Fault(kind if isinstance(kind, str) and _TOKEN.fullmatch(kind) else "Fault", codes)


def _fault_text(fault: _Fault | None) -> str:
    return "" if fault is None else " ".join((fault.kind, *sorted(fault.codes)))


def _is_auth(fault: _Fault) -> bool:
    return fault.kind.casefold() in _AUTH_FAULTS


def _refusal_in_answer(fault: _Fault, what: str) -> Exception:
    """A Fault inside a 2xx: a refusal when it says so for certain; anything else leaves the outcome unknown."""
    detail = f"{what} answered a fault: {_fault_text(fault)}"
    if DUPLICATE_REQUEST_ID in fault.codes:
        return LedgerOutcomeUnknown(f"{detail}; the first request with this id may have written")
    if _is_auth(fault):
        return WritebackExecutionError("ERP_AUTH_REJECTED", detail)
    if fault.kind.casefold() in _VALIDATION_FAULTS:
        return WritebackExecutionError("ERP_REJECTED", detail)
    return LedgerOutcomeUnknown(f"{detail}; nobody can say whether it wrote")


def _ref(raw: dict, name: str) -> str | None:
    value = raw.get(name)
    ref = value.get("value") if isinstance(value, dict) else None
    return ref if isinstance(ref, str) else None


def _count(page: dict, name: str) -> int | None:
    value = page.get(name)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _id_order(external_id: str) -> tuple[int, str]:
    return len(external_id), external_id


def _amount(value: object) -> Decimal | int | str:
    if isinstance(value, (Decimal, int, str)) and not isinstance(value, bool):
        return value
    raise TypeError(f"{value!r} is not an amount")


def _amounts(raw: dict, currency: str) -> tuple[int, int, int]:
    """Net, tax and gross in minor units; any of them unreadable stops the read."""
    try:
        lines = [line for line in raw.get("Line", []) if line.get("DetailType") in (ITEM_LINE, ACCOUNT_LINE)]
        line_net = sum(to_minor(_amount(line["Amount"]), currency) for line in lines)
        tax = to_minor(_amount((raw.get("TxnTaxDetail") or {}).get("TotalTax", 0)), currency)
        gross = to_minor(_amount(raw["TotalAmt"]), currency)
    except (AttributeError, KeyError, TypeError, ValueError) as unreadable:
        raise ErpReadError(f"{str(raw.get('Id'))[:64]}: amounts unreadable ({unreadable})", status=None,
                           code="ERP_UNREADABLE") from unreadable  # fmt: skip
    return (gross - tax if raw.get("GlobalTaxCalculation") == TAX_INCLUSIVE else line_net), tax, gross


def _bill_status(raw: dict) -> str:
    info = raw.get("TxnApprovalInfo")
    approval = _text(info.get("ApprovalStatus")) if isinstance(info, dict) else None
    return LiveLedgerConnector.bill_status(
        posted=approval not in APPROVAL_PENDING,
        voided=_text(raw.get("status")) in GONE_STATUSES,
        rejected=approval == APPROVAL_REJECTED,
    )


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _links(value: object) -> list[dict]:
    return [link for link in value if isinstance(link, dict)] if isinstance(value, list) else []


def _linked_po_ids(raw: dict) -> list[str]:
    """Every purchase order the bill links, at its own level or on its lines."""
    links = _links(raw.get("LinkedTxn"))
    for line in raw.get("Line", []):  # every line is an object by now: _amounts read them first
        links += _links(line.get("LinkedTxn"))
    return sorted({require_safe_id(link.get("TxnId")) for link in links if link.get("TxnType") == "PurchaseOrder"})
