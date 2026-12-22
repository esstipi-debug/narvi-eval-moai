"""Xero over its Accounting API (api.xro 2.0): bills are Invoices of Type ACCPAY, drafts are PurchaseOrders.

Sources (2026-11-19; "spec" is XeroAPI/Xero-OpenAPI xero_accounting.yaml at cad3832, line numbers in it):

  - Every path takes the `xero-tenant-id` header, required (spec 19812-19820): it names the organisation,
    is not a secret, and comes in as `tenant_id`. The transport carries the host and the OAuth2 token.
  - Create: `PUT /Invoices` and `PUT /PurchaseOrders` answer 200 with the documents. `summarizeErrors=true`
    is sent: with false a refusal is a 200 whose document carries ValidationErrors (spec 19821-19830); with
    true it is a 400 `Error` body (spec 20243-20248, 25509-25567). The spec's own example (13316, 13386-13390)
    shows a 200 whose PO has both an id and ValidationErrors, so any 2xx without one clean id is an unknown
    outcome, never a refusal.
  - `Idempotency-Key` header, "safely retry requests without the risk of duplicate processing. 128 character
    max." (spec 19847-19854), on both creates (7819, 13302) and on updatePurchaseOrder (13835). It is
    `origin.encode_origin(origin)`, at most 62 characters. How long a key is kept and what a reused key with
    another body answers are not said: the connector never relies on the key, it looks the document up.
  - No origin key: InvoiceNumber is unique only for ACCREC, Reference is ACCREC only (22420-22426), Url is free
    text (22431). So the natural key is `<ContactID>|<number>`: the bill's InvoiceNumber (`cmd.doc_number`), or
    the draft's PurchaseOrderNumber, which is writable and unique (24214-24216; "Order number must be unique",
    13390). A bill is looked up with `GET /Invoices?where=Type=="ACCPAY"` (the `where` form of 7363 and 31),
    `ContactIDs` and `InvoiceNumbers` (comma-separated lists, 7391-7419; a number holding a comma or a quote is
    refused before anything is sent) and `createdByMyApp=true` (7447-7454): only this app's own writes are taken
    for an answer that was lost. A draft is looked up with `GET /PurchaseOrders/{PurchaseOrderNumber}`
    (13934-13961) and taken only if its Reference (free text, 24217-24219) still holds the origin the connector
    wrote there: a PO typed in Xero under the seam's number is refused by Xero's uniqueness, never adopted. That
    path is also `/PurchaseOrders/{PurchaseOrderID}` (13674), so a PO number shaped like a GUID is refused. In
    the listing a bill is tied to the one intent under its key (`_origin_by_natural_key`).
  - Status (22442-22451; PO 24227-24235): staged = DRAFT, direct = AUTHORISED. SUBMITTED ("awaiting approval")
    is never sent, so a bill does not land in an approver's queue unasked; it reads back as staged. AUTHORISED
    and PAID read as posted; VOIDED and DELETED are not live. A bill can be written unapproved and approved
    later (SentToContact "only on invoices that have been approved", 22452-22454); what a draft does to the
    books is assumed (DRAFT_IMPACT_ASSUMED).
  - Amounts: net = SubTotal ("excluding taxes"), tax = TotalTax, gross = Total = SubTotal + TotalTax +
    RoundingAmount (22475-22508). Lines go `LineAmountTypes: Exclusive` (the default, 20727-20733, sent anyway)
    with `unitdp=4` (19831-19837), so UnitAmount is the seam's net price to the minor unit; Quantity goes with its
    four decimals, the precision the spec's answers show (Quantity: 2.0000, 7915). Under Inclusive the lines carry
    the tax but SubTotal still excludes it: the mapping holds, and a bill switched to Inclusive in Xero changes
    its net, which reconciliation reports. LineAmount = Quantity x UnitAmount, no discounts on ACCPAY
    (20777-20796); TaxAmount comes from the tax rate and can be overridden (20770-20774). /PurchaseOrders takes
    no unitdp (13300-13302): a draft whose unit price needs more than 2 decimals is refused, not rounded.
  - Listing: `GET /Invoices` with `Statuses=DRAFT,SUBMITTED,AUTHORISED,PAID` (7420-7432), up to 100 per page
    (7433-7438); a page of fewer than 100 is the last, the rule the spec states for /PurchaseOrders (13033-13038).
  - Delete: no DELETE on /Invoices or /PurchaseOrders, no ETag or If-Match anywhere in the spec. A draft is
    deleted with `POST /PurchaseOrders/{id}` and Status DELETED (13798-13836), the way the spec deletes a bank
    transfer (deleteBankTransfer, 2973-3031); that the update deletes a PO is read from that pattern, not
    stated for POs. It is sent only to a PO that reads DRAFT or SUBMITTED right before; gone or DELETED is done.
  - 429: `Retry-After` in seconds and `X-Rate-Limit-Problem`, as the official SDKs read them (Xero-NetStandard
    Client/Configuration.cs, Xero-Java XeroApiExceptionHandler.java); the spec has neither. A daily limit's long
    Retry-After is cut at the retry policy's ceiling and ends as ERP_RATE_LIMITED.
  - Dates come as `/Date(...)/` strings (e.g. 7503): the connector reads no date and sends none.

Assumed, and played the same way by tests/fakes/xero.py: 404 for an unknown id or PO number; Xero fills a
line's AccountCode and TaxType from its item; how LineAmount is rounded; a unit amount without unitdp kept to
two decimals; that a PO approved or billed in Xero must not be deleted by the seam.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any
from urllib.parse import quote

from ...wire import SignedLedgerCommand, parse_decimal
from ..money import from_minor, to_minor
from ..port import (
    DOC_CANCELLED,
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
    LANDING_DIRECT,
    MAX_LISTED_DOCUMENTS,
    UNLINKED_PO,
    ErpReadError,
    LiveLedgerConnector,
    MasterData,
    nothing_sent_code,
    require_safe_id,
)
from .jsonwire import dumps_exact
from .origin import encode_origin
from .state import clip
from .transport import HttpRequest, HttpResponse

API = "/api.xro/2.0"
PATH = {BILL: f"{API}/Invoices", DRAFT_PO: f"{API}/PurchaseOrders"}
COLLECTION = {BILL: "Invoices", DRAFT_PO: "PurchaseOrders"}
ID_FIELD = {BILL: "InvoiceID", DRAFT_PO: "PurchaseOrderID"}
NUMBER_FIELD = {BILL: "InvoiceNumber", DRAFT_PO: "PurchaseOrderNumber"}
TENANT_HEADER = "xero-tenant-id"
BILLS_ONLY = 'Type=="ACCPAY"'
LIVE_STATUSES = "DRAFT,SUBMITTED,AUTHORISED,PAID"
WRITE_PARAMS = {BILL: {"summarizeErrors": "true", "unitdp": "4"}, DRAFT_PO: {"summarizeErrors": "true"}}
READ_PARAMS: dict[str, dict[str, str]] = {BILL: {"unitdp": "4"}, DRAFT_PO: {}}
UNIT_DECIMALS = {BILL: 4, DRAFT_PO: 2}
PAGE_SIZE = 100
MAX_PAGES = 10_000
ZERO_GUID = "00000000-0000-0000-0000-000000000000"
BILL_STATUS_OF = {
    "DRAFT": LiveLedgerConnector.bill_status(posted=False),
    "SUBMITTED": LiveLedgerConnector.bill_status(posted=False),
    "AUTHORISED": LiveLedgerConnector.bill_status(posted=True),
    "PAID": LiveLedgerConnector.bill_status(posted=True),
    "VOIDED": LiveLedgerConnector.bill_status(posted=False, voided=True),
    "DELETED": DOC_CANCELLED,
}
DELETABLE_PO = ("DRAFT", "SUBMITTED")  # tuples: a status Xero answers is compared, never hashed
NOT_LIVE = ("VOIDED", "DELETED")

XERO_CAPABILITIES = ConnectorCapabilities(
    connector="xero",
    verification="contract-mock",
    supports_native_fencing=False,
    supports_unique_origin_key=False,
    supports_retry_idempotency_key=True,
    supports_optimistic_etag=False,
    supports_draft_delete=True,
    supports_bill_staging=True,
    supports_native_po_link=False,
    tax_and_rounding_model=(
        "ERP_COMPUTES: Xero prices each line (Quantity x UnitAmount, sent Exclusive with unitdp=4) and computes its "
        "tax from the line's tax rate; net = SubTotal, tax = TotalTax, gross = Total, compared under the parity "
        "policy, and the tax is frozen the first time the bill is read as posted"
    ),
    min_recovery_age_seconds=1.0,
    known_gaps=(
        "NO_NATIVE_FENCING: Xero takes no fencing token; a request that already left can land after recovery gave "
        "it up. BidirectionalReconciler lists it as ORPHAN_GL_ENTRY and locks the PO",
        "NO_UNIQUE_ORIGIN_KEY: no bill field is kept unique for an origin (InvoiceNumber is unique only for ACCREC); "
        "a live bill of the contact under the invoice number that this app did not create refuses every create "
        "(DOC_NUMBER_TAKEN_IN_LEDGER); after a lost answer only a bill this app created is taken for the write; a "
        "second bill under one key is reported as DUPLICATE_ORIGIN",
        "NO_NATIVE_PO_LINK: a Xero bill has no purchase-order field; a bill this connector wrote reports the PO of "
        "its intent and any other bill reports UNLINKED, so a bill moved between POs in Xero is not seen",
        "NO_VERSION_CHECK_ON_DELETE: the spec has no ETag or If-Match; a draft PO that reads DRAFT or SUBMITTED is "
        "deleted even if someone edits it between that read and the delete",
        "NOT_RUN_AGAINST_A_LIVE_LEDGER: built from the OpenAPI spec and the official SDKs, tested against "
        "tests/fakes/xero.py",
        "IDEMPOTENCY_KEY_RETENTION_UNKNOWN: the spec promises that a retry with the same Idempotency-Key is not "
        "processed twice, not how long a key is kept nor what a reused key with another body answers; a late write "
        "whose key expired lands twice, and reconciliation reports DUPLICATE_ORIGIN",
        "DRAFT_IMPACT_ASSUMED: the spec shows a bill written unapproved and approved later, not what a DRAFT does "
        "to the books; a staged bill is taken to be off the ledger until someone approves it in Xero",
        "ITEM_DEFAULTS_ASSUMED: lines carry ItemCode, Description, Quantity and UnitAmount only; AccountCode and "
        "TaxType must come from the item in Xero, or Xero refuses the bill and nothing is written",
        "ROUNDING_RULE_UNDOCUMENTED: LineAmount = Quantity x UnitAmount, but its rounding to the currency is not "
        "documented; a cent apart from the seam's half-up rule is reported under the parity policy",
        "LISTED_TOTALS_WITHOUT_ROUNDING_AMOUNT: the listing does not return the opt-in RoundingAmount; the "
        "connector never sends one, but a bill another integration wrote with it can list a gross that does not "
        "add up (LEDGER_TOTALS_INCONSISTENT)",
        "PO_UNIT_PRICE_TWO_DECIMALS: /PurchaseOrders takes no unitdp, so a draft whose unit price needs more than "
        "two decimals is refused (UNIT_PRICE_TOO_PRECISE) instead of rounded",
        "TAX_BASELINE_AT_FIRST_POSTED_READ: a tax edit made between approval in Xero and the first read is not seen",
        "PO_DELETE_BY_STATUS_INFERRED: that updating a PO to Status DELETED deletes it is read from the way the spec "
        "deletes a bank transfer, not stated for POs; the connector reads the PO back and wants DELETED before it "
        "says the draft is gone",
    ),
)

_GUID = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")
_TENANT = re.compile(r"[A-Za-z0-9-]{1,64}")
_ERROR_TYPE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_LIST_SEPARATORS = (",", '"')


class XeroConnector(LiveLedgerConnector):
    """See the module docstring. `transport` must already carry Xero's OAuth2 token; `tenant_id` names the org."""

    TEMPLATE = XERO_CAPABILITIES

    def __init__(self, *, tenant_id: str, master: MasterData, **options: Any) -> None:
        if not isinstance(tenant_id, str) or not _TENANT.fullmatch(tenant_id):
            raise ValueError("tenant_id must be the Xero tenant id: letters, digits and '-', at most 64.")
        vendor_of = {contact.lower(): key for key, contact in master.vendors.items()}
        if len(vendor_of) != len(master.vendors):
            raise ValueError("vendors maps two keys to one ContactID once letter case is set aside.")
        super().__init__(master=master, **options)
        self.tenant_id = tenant_id
        self._vendor_of = vendor_of
        self._listed_mine: set[str] = set()  # ids of the bills this app created, as of the last listing

    def _request(
        self, method: str, path: str, *, params: dict | None = None, body: dict | None = None, key: str | None = None
    ) -> HttpRequest:
        """Every request names the tenant; a write carries JSON and, where the spec takes one, an Idempotency-Key."""
        headers = {TENANT_HEADER: self.tenant_id, "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if key is not None:
            headers["Idempotency-Key"] = key
        text = None if body is None else dumps_exact(body)
        return HttpRequest(method, path, params=dict(params or {}), headers=headers, body=text)

    # -- writes ----------------------------------------------------------------------------------------

    def _natural_key(self, cmd: SignedLedgerCommand) -> str:
        """`<ContactID>|<number>`, what the document is found again by; one that could not be found is refused."""
        encode_origin(cmd.erp_external_ref)  # the Idempotency-Key is made from it: refused here, before any intent
        kind = cmd.operation.value
        number = cmd.po_number if kind == DRAFT_PO else cmd.doc_number
        _require_findable(kind, number)
        _require_unit_precision(cmd, UNIT_DECIMALS[kind])
        return _key(self.master.vendors[cmd.supplier_tax_id], number)

    def _send_create(self, cmd: SignedLedgerCommand) -> str:
        kind = cmd.operation.value
        document = self._po_body(cmd) if kind == DRAFT_PO else self._bill_body(cmd)
        request = self._request(
            "PUT", PATH[kind], params=WRITE_PARAMS[kind], body={COLLECTION[kind]: [document]},
            key=encode_origin(cmd.erp_external_ref),
        )  # fmt: skip
        return self._created_id(self._write(request), kind)

    def _common(self, cmd: SignedLedgerCommand) -> dict:
        lines = [
            {
                "ItemCode": self.master.items[line.sku],
                "Description": line.sku,
                "Quantity": parse_decimal(line.qty_decimal),
                "UnitAmount": from_minor(line.unit_price_minor, cmd.currency),
            }
            for line in cmd.lines
        ]
        return {
            "Contact": {"ContactID": self.master.vendors[cmd.supplier_tax_id]},
            "CurrencyCode": self.master.currency(cmd.currency),
            "LineAmountTypes": "Exclusive",
            "LineItems": lines,
        }

    def _bill_body(self, cmd: SignedLedgerCommand) -> dict:
        status = "AUTHORISED" if self.landing == LANDING_DIRECT else "DRAFT"
        return {"Type": "ACCPAY", "InvoiceNumber": cmd.doc_number, "Status": status, **self._common(cmd)}

    def _po_body(self, cmd: SignedLedgerCommand) -> dict:
        common = self._common(cmd)
        return {"PurchaseOrderNumber": cmd.po_number, "Reference": cmd.erp_external_ref, "Status": "DRAFT", **common}

    def _created_id(self, response: HttpResponse, kind: str) -> str:
        """The id of the one clean document a 2xx carries. The write has happened by now: anything less is unknown."""
        what = f"PUT {PATH[kind]} answered {response.status}"
        try:
            documents = self._documents(response, kind)
        except LedgerReadError as unreadable:
            raise LedgerOutcomeUnknown(f"{what} with a body that cannot be read") from unreadable
        created = documents[0] if len(documents) == 1 else {}
        external_id = created.get(ID_FIELD[kind])
        if created.get("ValidationErrors") or not _usable_id(external_id):
            raise LedgerOutcomeUnknown(f"{what} without one clean {ID_FIELD[kind]}; the write may have landed")
        return str(external_id)

    def _delete_draft(self, external_id: str) -> None:
        """Status DELETED, sent only to a PO that reads DRAFT or SUBMITTED right before; gone or deleted is done."""
        current = self._read_before_delete(external_id)
        status = None if current is None else current.get("Status")
        if current is None or status == "DELETED":
            return
        if status not in DELETABLE_PO:
            detail = f"{external_id} reads {str(status)[:20]!r} in Xero; a PO approved or billed there is not deleted."
            raise WritebackExecutionError("PO_NO_LONGER_A_DRAFT", detail)
        body = {COLLECTION[DRAFT_PO]: [{ID_FIELD[DRAFT_PO]: external_id, "Status": "DELETED"}]}
        request = self._request(
            "POST", f"{PATH[DRAFT_PO]}/{_path(external_id)}", body=body, key=f"NARVI-delete-{external_id}"
        )
        response = self._write(request, gone_is_done=True)
        if response.status != 404:
            self._confirm_deleted(response, external_id)

    def _read_before_delete(self, external_id: str) -> dict | None:
        try:
            return self._get(DRAFT_PO, external_id)
        except LedgerReadError as unread:
            code = nothing_sent_code(unread) if isinstance(unread, ErpReadError) else "ERP_UNREADABLE"
            detail = f"Nothing sent: {external_id} could not be read first ({unread})."
            raise WritebackExecutionError(code, detail) from unread

    def _confirm_deleted(self, response: HttpResponse, external_id: str) -> None:
        try:
            statuses = [document.get("Status") for document in self._documents(response, DRAFT_PO)]
        except LedgerReadError as unreadable:
            detail = f"the delete of {external_id} answered a body that cannot be read"
            raise LedgerOutcomeUnknown(detail) from unreadable
        if statuses != ["DELETED"]:
            raise LedgerOutcomeUnknown(f"the delete of {external_id} answered 2xx, but the PO does not read DELETED")

    # -- reads -----------------------------------------------------------------------------------------

    def _documents(self, response: HttpResponse, kind: str) -> list[dict]:
        body = self._json(response)
        documents = body.get(COLLECTION[kind]) if isinstance(body, dict) else None
        if not isinstance(documents, list) or not all(isinstance(document, dict) for document in documents):
            raise LedgerReadError(f"Xero answered no list of {COLLECTION[kind]}")
        return documents

    def _get(self, kind: str, external_id: str) -> dict | None:
        path = f"{PATH[kind]}/{_path(external_id)}"
        response = self._read(self._request("GET", path, params=READ_PARAMS[kind]))
        if response is None:
            return None
        documents = self._documents(response, kind)
        if len(documents) != 1 or str(documents[0].get(ID_FIELD[kind])).lower() != external_id.lower():
            raise LedgerReadError(f"GET {path} answered something other than that one document")
        return documents[0]

    def _bill_page(self, params: dict[str, str]) -> list[dict]:
        response = self._read(self._request("GET", PATH[BILL], params={**params, **READ_PARAMS[BILL]}))
        if response is None:
            raise LedgerReadError(f"GET {PATH[BILL]} answered 404")
        return self._documents(response, BILL)

    def _bills(self, params: dict[str, str]) -> list[dict]:
        """Every bill the filter matches, page by page: up to 100 a page, and a page of fewer is the last.

        A bill listed twice, or more bills than a listing may hold, stops the read at once.
        """
        bills: list[dict] = []
        seen: set[str] = set()
        for page in range(1, MAX_PAGES + 1):
            batch = self._bill_page({**params, "page": str(page)})
            for bill in batch:
                external_id = self._raw_id(bill)
                if external_id in seen:
                    raise LedgerReadError("Xero listed one bill twice while paging; the listing is not a snapshot")
                seen.add(external_id)
            bills += batch
            if len(bills) > MAX_LISTED_DOCUMENTS:
                raise LedgerReadError(f"Xero listed more than {MAX_LISTED_DOCUMENTS} bills; scope the listing")
            if len(batch) < PAGE_SIZE:
                return bills
        raise LedgerReadError(f"Xero kept paging past {MAX_PAGES} pages")

    def _lookup_unbound(self, origin: str, kind: str, natural_key: str | None) -> tuple[str, dict] | None:
        """This origin's document under its natural key, if one landed: live ones first, never another origin's.

        Only a bill this app created, and only once `_adoptable` says a create of this origin went out; a draft
        PO also has to carry the origin in its Reference.
        """
        if natural_key is None:
            return None  # Xero keeps no key that names an origin: only an intent says what to look for
        contact, _, number = natural_key.partition("|")
        found = self._found_under(kind, contact, number, mine=True)
        same = [raw for raw in found if raw.get(NUMBER_FIELD[kind]) == number and _contact_of(raw) == contact]
        if kind == DRAFT_PO:  # the connector stamps its drafts: a PO typed in Xero under this number is not one
            same = [raw for raw in same if raw.get("Reference") == origin]
        free = [(self._id_of(raw, kind), raw) for raw in same]
        free = [(external_id, raw) for external_id, raw in free if self._free_for(origin, external_id)]
        if not free or not self._adoptable(origin, kind, natural_key):
            return None
        free.sort(key=lambda pair: (pair[1].get("Status") in NOT_LIVE, pair[0]))
        return free[0]

    def _live_documents_under_key(self, origin: str, kind: str, natural_key: str) -> list[tuple[str, bool]]:
        """Every live bill of the contact under the number, or live PO under the number (unique in the organisation),
        whoever wrote it. Only a bill this app created, or a PO stamped with the origin, may be this origin's."""
        contact, _, number = natural_key.partition("|")
        found = self._found_under(kind, contact, number, mine=False)
        live = [
            raw for raw in found
            if raw.get(NUMBER_FIELD[kind]) == number and raw.get("Status") not in NOT_LIVE
            and (kind == DRAFT_PO or _contact_of(raw) == contact)
        ]  # fmt: skip
        if kind == DRAFT_PO:
            return [(self._id_of(raw, kind), raw.get("Reference") == origin) for raw in live]
        mine = {self._id_of(raw, kind) for raw in self._bills_under(contact, number, mine=True)} if live else set()
        return [(self._id_of(raw, kind), self._id_of(raw, kind) in mine) for raw in live]

    def _found_under(self, kind: str, contact: str, number: str, *, mine: bool) -> list[dict]:
        return self._bills_under(contact, number, mine=mine) if kind == BILL else self._purchase_orders_numbered(number)

    def _bills_under(self, contact: str, number: str, *, mine: bool) -> list[dict]:
        params = {"where": BILLS_ONLY, "ContactIDs": contact, "InvoiceNumbers": number}
        return self._bills({**params, "createdByMyApp": "true"} if mine else params)

    def _purchase_orders_numbered(self, number: str) -> list[dict]:
        response = self._read(self._request("GET", f"{PATH[DRAFT_PO]}/{_path(number)}"))
        return [] if response is None else self._documents(response, DRAFT_PO)

    def _free_for(self, origin: str, external_id: str) -> bool:
        binding = self.state.binding_of(external_id)
        return binding is None or binding.origin_ref == origin

    def _list_bills(self) -> list[dict]:
        """Every live bill; the ones this app created are noted, since only those can be this connector's writes."""
        listing = {"where": BILLS_ONLY, "Statuses": LIVE_STATUSES}
        bills = self._bills(listing)
        self._listed_mine = {self._raw_id(bill) for bill in self._bills({**listing, "createdByMyApp": "true"})}
        return bills

    def _id_of(self, raw: dict, kind: str) -> str:
        return require_safe_id(raw.get(ID_FIELD[kind]))

    def _raw_id(self, raw: dict) -> str:
        return self._id_of(raw, BILL)

    def _origin_marked_on(self, raw: dict) -> str | None:
        """Xero marks no origin on a bill: the one sent intent under its key, for a bill this app created.

        A bill someone else typed under that key is reported against the origin only once the origin's own
        bill is bound, so it shows as that bill's DUPLICATE_ORIGIN; it is never bound, and never stands in
        for a write that did not land (it is then an orphan).
        """
        contact, number = _contact_of(raw), raw.get(NUMBER_FIELD[BILL])
        if contact is None or not isinstance(number, str):
            return None
        origin = self._origin_by_natural_key(BILL, _key(contact, number))
        if origin is None or self._raw_id(raw) in self._listed_mine:
            return origin
        return origin if self.state.binding(origin) is not None else None

    def _document(self, raw: dict, kind: str, origin: str | None) -> LedgerDocument:
        external_id = self._id_of(raw, kind)
        currency = self._currency(raw, external_id)
        net, tax, gross = _amounts(raw, currency, external_id)
        common = {
            "external_id": external_id,
            "origin": origin,
            "kind": kind,
            "supplier_tax_id": self._supplier(raw),
            "currency": currency,
            "net_minor": net,
        }
        if kind == DRAFT_PO:
            status = DOC_CANCELLED if raw.get("Status") == "DELETED" else DOC_DRAFT
            return self._assemble(**common, po_number=str(raw.get(NUMBER_FIELD[DRAFT_PO], "")), status=status)
        if raw.get("Type") != "ACCPAY":
            raise LedgerReadError(f"{external_id} is not a bill (Type {str(raw.get('Type'))[:16]!r})")
        return self._assemble(
            **common, po_number=self._po_number(origin), status=_bill_status(raw, external_id), tax_minor=tax,
            gross_minor=gross,
        )  # fmt: skip

    def _currency(self, raw: dict, external_id: str) -> str:
        code = raw.get("CurrencyCode")
        if not isinstance(code, str):
            raise LedgerReadError(f"{external_id}: no CurrencyCode")
        return self.master.reverse(self.master.currencies, code) or code

    def _supplier(self, raw: dict) -> str:
        contact = _contact_of(raw)
        return self._vendor_of.get(contact or "", f"xero:contact:{clip(contact, 64)}")

    def _po_number(self, origin: str | None) -> str:
        """Xero bills carry no PO: a bill this connector wrote reports its intent's PO, any other bill UNLINKED."""
        intent = None if origin is None else self.state.intent(origin)
        return UNLINKED_PO if intent is None else intent.po_number

    def _error_code(self, response: HttpResponse) -> str:
        """Xero's error `Type` (ValidationException, ...) if the body is its Error JSON and the type a plain token."""
        try:
            body = self._json(response)
        except LedgerReadError:
            return ""
        error_type = body.get("Type") if isinstance(body, dict) else None
        return error_type if isinstance(error_type, str) and _ERROR_TYPE.fullmatch(error_type) else ""


def _key(contact: str, number: str) -> str:
    return f"{contact.lower()}|{number}"


def _contact_of(raw: dict) -> str | None:
    contact = raw.get("Contact")
    contact_id = contact.get("ContactID") if isinstance(contact, dict) else None
    return contact_id.lower() if isinstance(contact_id, str) else None


def _path(segment: str) -> str:
    """One URL path segment: every reserved character escaped, `/` included."""
    return quote(segment, safe="")


def _usable_id(value: object) -> bool:
    try:
        require_safe_id(value)
    except ErpReadError:
        return False
    return value != ZERO_GUID


def _require_findable(kind: str, number: str) -> None:
    """A number the connector could not look up again is refused before anything is written."""
    if kind == DRAFT_PO:
        if _GUID.fullmatch(number):
            raise WritebackExecutionError(
                "PO_NUMBER_READS_AS_AN_ID", f"{number!r}: /PurchaseOrders/{{key}} would read it as an id; nothing sent."
            )
        if not number.strip("."):  # "", "." and ".." would name another path, not this PO
            raise WritebackExecutionError(
                "PO_NUMBER_NOT_A_PATH", f"{number!r}: /PurchaseOrders/{{key}} cannot carry it; nothing sent."
            )
        return
    if not number or any(mark in number for mark in _LIST_SEPARATORS):
        raise WritebackExecutionError(
            "DOC_NUMBER_NOT_QUERYABLE",
            f"{number[:40]!r}: InvoiceNumbers is a comma-separated list, so this number could not be looked up "
            "again after a lost answer; nothing sent.",
        )


def _require_unit_precision(cmd: SignedLedgerCommand, decimals: int) -> None:
    step = Decimal(1).scaleb(-decimals)
    for line in cmd.lines:
        price = from_minor(line.unit_price_minor, cmd.currency)
        if price != price.quantize(step):
            detail = f"{line.sku}: {price} needs more than {decimals} decimals on this endpoint; nothing sent."
            raise WritebackExecutionError("UNIT_PRICE_TOO_PRECISE", detail)


def _bill_status(raw: dict, external_id: str) -> str:
    status = raw.get("Status")
    if not isinstance(status, str) or status not in BILL_STATUS_OF:
        raise LedgerReadError(f"{external_id}: a bill status the connector does not know ({str(status)[:16]!r})")
    return BILL_STATUS_OF[status]


def _number(value: object) -> Decimal | int:
    if isinstance(value, (Decimal, int)) and not isinstance(value, bool):
        return value
    raise TypeError(f"{str(value)[:24]!r} is not a JSON number")


def _amounts(raw: dict, currency: str, external_id: str) -> tuple[int, int, int]:
    try:
        net, tax, gross = (to_minor(_number(raw[name]), currency) for name in ("SubTotal", "TotalTax", "Total"))
    except (KeyError, TypeError, ValueError) as unreadable:
        raise LedgerReadError(f"{external_id}: amounts unreadable ({unreadable})") from unreadable
    return net, tax, gross
