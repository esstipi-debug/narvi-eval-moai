"""Microsoft Dynamics 365 Business Central over API v2.0: purchase orders and purchase invoices.

What the connector relies on, and where it was read (learn.microsoft.com, 2026-11-19; links in
docs/connectors/SOURCES.md):

  - Endpoint `https://api.businesscentral.dynamics.com/v2.0/<environment>/api/v2.0`, or with the
    tenant `/v2.0/<tenant>/<environment>/api/v2.0`; every resource lives under `companies(<id>)`.
  - `POST .../purchaseInvoices` and `POST .../purchaseOrders` answer 201 with the new object, whose
    status is Draft. A POST may carry the lines nested (deep insert, "one atomic request").
  - `POST .../purchaseInvoices(<id>)/Microsoft.NAV.post` posts a draft and answers 204; the API id of
    an unposted invoice is carried to the posted one.
  - DELETE needs `If-Match`: with an ETag that no longer matches, nothing is changed.
  - Invoice status " ", Draft, In Review, Open, Paid, Canceled, Corrective; `orderId` and
    `orderNumber` are read-only; totals (`totalAmountExcludingTax`, `totalTaxAmount`,
    `totalAmountIncludingTax`) are read-only. A purchase order's `number` is not marked read-only,
    and BC answers "You may not enter numbers manually" where the number series has no Manual Nos.
  - Errors are `{"error": {"code", "message"}}`; `Request_EntityChanged` is "Another user has already
    changed the record".
  - Limits: 429 for rate, connections and queue; a request runs at most 8 minutes (408), waits at
    most 8 minutes in the queue (503), and is aborted at 10 minutes (504). Paging: `Prefer:
    odata.maxpagesize=<n>`, continued through `@odata.nextLink`.
  - `Data-Access-Intent: ReadWrite` reads the primary database, never a read-only replica.

Where Business Central leaves a choice, the connector:

  Finds a document by a natural key, since no field can hold the seam's origin: the BC vendor id plus
  the vendor invoice number for a bill, plus the PO number (written into `number`) for a draft PO.
  Numbers are sent trimmed and uppercased, as BC keeps Code fields, so the key BC holds is the key
  the connector looks up. A lookup filters on the number with OData `$filter` (quotes doubled) and
  keeps the vendor's documents that no other origin is bound to. One found there is taken for this
  connector's own write only once a create of that origin went out (BC records no creator that could
  tell a lost write from an accountant's entry); before the first send, a live document under the key
  is refused as DOC_NUMBER_TAKEN_IN_LEDGER, never adopted and never written twice.

  Writes a document and its lines in ONE deep insert, so a lost answer leaves all of it or none of it,
  and reads it back at once: a document whose vendor, currency or net is not what was signed (beyond
  the parity tolerance) is deleted with `If-Match` and refused as ERP_TOTALS_DIFFER; if the delete
  does not go through, the outcome is unknown and CREATE_NOT_UNDONE says where the document is.

  Stages a bill as the Draft the API creates; lands it directly by calling the `post` action next.
  The bill exists by then, so a post that fails leaves it staged with an alert, never a refusal.

  Deletes a draft PO only while BC still calls it a Draft, with the ETag of a fresh read: an edit made
  in between makes BC refuse the delete, a definite refusal.

Not found in what was read, and so assumed (the fake in tests/fakes/business_central.py plays the same):
several nested lines in one deep insert; a `number` sent on create kept as sent where Manual Nos. is on
(NATURAL_KEY_NOT_KEPT says when it is not); the ETag in `@odata.etag` (or the ETag header); enum values
with a space written either way ("In Review", "In_x0020_Review"); `vendorInvoiceNumber` kept uppercased;
`@odata.nextLink` absolute and naming the same environment, company and collection (a tenant written in
is accepted, and the next page is asked for on the connector's own path).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, NoReturn
from urllib.parse import quote, unquote, urlsplit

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
    LANDING_DIRECT,
    MAX_LISTED_DOCUMENTS,
    UNLINKED_PO,
    ErpReadError,
    LiveLedgerConnector,
    nothing_sent_code,
    require_safe_id,
)
from .jsonwire import dumps_exact
from .state import clip
from .transport import HttpRequest, HttpResponse

COLLECTION = {BILL: "purchaseInvoices", DRAFT_PO: "purchaseOrders"}
LINES = {BILL: "purchaseInvoiceLines", DRAFT_PO: "purchaseOrderLines"}
UNIT_PRICE = {BILL: "unitCost", DRAFT_PO: "directUnitCost"}
NUMBER_FIELD = {BILL: "vendorInvoiceNumber", DRAFT_PO: "number"}
TOTALS = ("totalAmountExcludingTax", "totalTaxAmount", "totalAmountIncludingTax")
DRAFT, CANCELED = "Draft", "Canceled"
POSTED = frozenset({"Open", "Paid", "Corrective"})
UNPOSTED = frozenset({" ", "_x0020_", DRAFT, "In Review", "In_x0020_Review"})
KNOWN_STATUSES = POSTED | UNPOSTED | {CANCELED}
ZERO_GUID = "00000000-0000-0000-0000-000000000000"
PAGE_SIZE = 1000
MAX_PAGES = 10_000
REQUEST_ABORT_SECONDS = 10 * 60  # BC aborts a request it cannot answer in 10 minutes; before that it may still run

BUSINESS_CENTRAL_CAPABILITIES = ConnectorCapabilities(
    connector="business_central",
    verification="contract-mock",
    supports_native_fencing=False,
    supports_unique_origin_key=False,
    supports_retry_idempotency_key=False,
    supports_optimistic_etag=True,
    supports_draft_delete=True,
    supports_bill_staging=True,
    supports_native_po_link=False,
    tax_and_rounding_model=(
        "ERP_COMPUTES: Business Central prices the lines and computes tax from its own setup; the connector sends "
        "net unit costs, reads the invoice totals, compares the net with the seam's under the parity policy when the "
        "document is created and at every reconciliation, and freezes the tax the first time the bill reads as posted"
    ),
    min_recovery_age_seconds=900.0,  # each instance sets its own, above the ceiling
    processing_ceiling_seconds=REQUEST_ABORT_SECONDS,
    known_gaps=(
        "NO_NATIVE_FENCING: Business Central takes no fencing token; a request that already left can land after "
        "recovery gave it up. BidirectionalReconciler lists it as ORPHAN_GL_ENTRY and locks the PO",
        "NO_UNIQUE_ORIGIN_KEY: no field holds the seam's origin and vendorInvoiceNumber is not documented as unique; "
        "a document is found by vendor plus number. Before the first send one already there is refused "
        "(DOC_NUMBER_TAKEN_IN_LEDGER); after a lost answer the one there is taken for the write, even one typed "
        "meanwhile, whose amounts are still reconciled; a second one under that key is reported as DUPLICATE_ORIGIN",
        "NO_NATIVE_PO_LINK: orderId and orderNumber are read-only, so a bill is not tied to its PO in BC; a bill is "
        "reported under the PO it was written for, a move made in BC cannot be seen, and only a bill BC made from an "
        "order reports that order",
        "NOT_RUN_AGAINST_A_LIVE_LEDGER: built from the documentation and tested against "
        "tests/fakes/business_central.py",
        "PO_NUMBER_NEEDS_MANUAL_NOS: the seam's PO number is written into purchaseOrder.number, which BC refuses "
        "(nothing written) unless the purchase-order number series allows manual numbers; a number BC does not keep "
        "raises NATURAL_KEY_NOT_KEPT, and that draft cannot be found again after a lost answer",
        "SEVERAL_LINES_IN_ONE_DEEP_INSERT: deep insert is documented with one nested line; every line is nested in "
        "one POST and the document is read back: a net other than the signed one is deleted and refused as "
        "ERP_TOTALS_DIFFER, or left in flight with CREATE_NOT_UNDONE when the delete fails",
        "RECOVERY_AGE_ABOVE_THE_ABORT: a recovery age of 600 seconds or less is refused, since Business Central aborts "
        "a request it cannot answer within 10 minutes (504) and a request may wait in its queue for 8 of them; "
        "whether an aborted request is rolled back is not documented, and one that still lands is ORPHAN_GL_ENTRY",
        "POST_IS_A_SECOND_REQUEST: direct landing creates a draft, then calls Microsoft.NAV.post; a post that is "
        "refused, unconfirmed or not checked leaves the bill staged with BILL_LEFT_STAGED or BILL_POST_UNCONFIRMED",
        "READ_INTENT_OVERRIDE: reads send Data-Access-Intent ReadWrite so a lookup after a lost answer never reads "
        "a lagging replica; an entry in page 9880 Database Access Intent List outranks the header",
        "TAX_BASELINE_AT_FIRST_POSTED_READ: a tax edit made between posting in BC and the first read is not seen",
        "FIELD_FORMS_ASSUMED: the ETag in @odata.etag, enum values with a space in both spellings, and "
        "vendorInvoiceNumber kept uppercased were not seen in a live answer",
    ),
)


class BusinessCentralConnector(LiveLedgerConnector):
    """See the module docstring. `transport` must already carry the Microsoft Entra ID token."""

    TEMPLATE = BUSINESS_CENTRAL_CAPABILITIES

    def __init__(
        self,
        *,
        company_id: str,
        environment: str,
        min_recovery_age_seconds: float,
        tenant: str | None = None,
        **options: Any,
    ) -> None:
        if not isinstance(company_id, str) or not _GUID.fullmatch(company_id):
            raise ValueError(f"company_id must be the company's GUID, got {company_id!r}.")
        if not _SEGMENT.fullmatch(str(environment)) or (tenant is not None and not _TENANT.fullmatch(str(tenant))):
            raise ValueError("environment and tenant must be plain names: letters, digits, '.', '_' and '-'.")
        # The template's processing ceiling makes the port refuse an age of 600 s or less.
        super().__init__(min_recovery_age_seconds=min_recovery_age_seconds, **options)
        self._company_tail = f"/{quote(environment, safe='')}/api/v2.0/companies({company_id.lower()})"
        prefix = f"/v2.0/{quote(tenant, safe='')}" if tenant else "/v2.0"
        self.company_path = prefix + self._company_tail

    # -- paths -----------------------------------------------------------------------------------

    def _collection_path(self, kind: str) -> str:
        return f"{self.company_path}/{COLLECTION[kind]}"

    def _entity_path(self, kind: str, external_id: str) -> str:
        """An OData key goes into the URL unquoted, so only a GUID is put there."""
        if not _GUID.fullmatch(external_id):
            raise ErpReadError(f"{external_id[:80]!r} is not a Business Central id.", status=None, code="ERP_ID_UNSAFE")
        return f"{self._collection_path(kind)}({quote(external_id, safe='')})"

    # -- writes ----------------------------------------------------------------------------------

    def _natural_key(self, cmd: SignedLedgerCommand) -> str:
        number = _number_of(cmd)
        if not number:
            what = "vendor invoice number" if cmd.operation.value == BILL else "PO number"
            raise WritebackExecutionError(
                "NATURAL_KEY_MISSING", f"Nothing sent: without a {what} Business Central keeps no key to find it by."
            )
        return _key(self.master.vendors[cmd.supplier_tax_id], number)

    def _send_create(self, cmd: SignedLedgerCommand) -> str:
        kind = cmd.operation.value
        body = dumps_exact(self._create_body(cmd, kind))
        response = self._write(HttpRequest("POST", self._collection_path(kind), headers=_JSON_HEADERS, body=body))
        new_id = self._created_id(response)
        verified = self._verify_created(cmd, kind, new_id)
        if kind == BILL and self.landing == LANDING_DIRECT:
            self._post(new_id, verified=verified)
        return new_id

    def _create_body(self, cmd: SignedLedgerCommand, kind: str) -> dict:
        """Header and every line in one deep insert; an empty currency map lets BC take the ISO code."""
        currencies = self.master.currencies
        currency = {"currencyId": currencies[cmd.currency]} if currencies else {"currencyCode": cmd.currency}
        lines = [
            {
                "lineType": "Item",
                "itemId": self.master.items[line.sku],
                "quantity": parse_decimal(line.qty_decimal),
                UNIT_PRICE[kind]: from_minor(line.unit_price_minor, cmd.currency),
            }
            for line in cmd.lines
        ]
        return {
            NUMBER_FIELD[kind]: _number_of(cmd),
            "vendorId": self.master.vendors[cmd.supplier_tax_id],
            **currency,
            LINES[kind]: lines,
        }

    def _created_id(self, response: HttpResponse) -> str:
        """The id in the 201 body. The write has happened: an answer without one is an unknown outcome."""
        try:
            return self._raw_id(self._json(response))
        except LedgerReadError as unread:
            detail = f"Business Central created the document; its id could not be read ({unread})"
            raise LedgerOutcomeUnknown(detail) from unread

    def _verify_created(self, cmd: SignedLedgerCommand, kind: str, new_id: str) -> bool:
        """Read the new document back; one that differs from what was signed is deleted and refused.

        False when it could not be read: it stays, unchecked, with CREATE_NOT_VERIFIED.
        """
        try:
            raw = self._get(kind, new_id)
            if raw is None:
                raise LedgerReadError("not found right after it was created")
            difference = self._difference(cmd, kind, raw)
        except LedgerReadError as unread:
            self.state.raise_alert("CREATE_NOT_VERIFIED", new_id, str(unread))
            return False
        if difference is not None:
            self._undo_create(kind, new_id, difference, ours=_key_of(raw, kind) == self._natural_key(cmd))
        return True

    def _difference(self, cmd: SignedLedgerCommand, kind: str, raw: dict) -> str | None:
        document = self._document(raw, kind, cmd.erp_external_ref)
        field = NUMBER_FIELD[kind]
        if _canonical(raw.get(field)) != _number_of(cmd):
            self.state.raise_alert("NATURAL_KEY_NOT_KEPT", document["external_id"], f"{field} reads {raw.get(field)!r}")
        expected = _net_of(cmd)
        same_party = (document["supplier_tax_id"], document["currency"]) == (cmd.supplier_tax_id, cmd.currency)
        if same_party and abs(document["amount_minor"] - expected) <= self.parity_policy.net_tolerance_minor:
            return None
        return (
            f"Business Central holds {document['amount_minor']} {document['currency']} from "
            f"{document['supplier_tax_id']}; the seam signed {expected} {cmd.currency} from {cmd.supplier_tax_id}"
        )

    def _undo_create(self, kind: str, new_id: str, difference: str, *, ours: bool) -> NoReturn:
        """Deleted: a definite refusal, nothing stays. Not deleted: nobody can say it is gone.

        Only a document that carries this create's vendor and number is deleted: an answer pointing at
        any other one is not trusted with a delete.
        """
        try:
            if not ours:
                raise LedgerReadError(f"{new_id} does not carry the vendor and number just sent; it is not deleted")
            self._delete_checked(kind, new_id)
        except (WritebackExecutionError, LedgerOutcomeUnknown, LedgerReadError) as stuck:
            self.state.raise_alert("CREATE_NOT_UNDONE", new_id, f"{difference}; the delete failed: {stuck}")
            raise LedgerOutcomeUnknown(f"{new_id}: {difference}; it could not be deleted and may stay") from stuck
        raise WritebackExecutionError("ERP_TOTALS_DIFFER", f"{difference}. {new_id} was deleted: nothing stays.")

    def _post(self, bill_id: str, *, verified: bool) -> None:
        """Direct landing: post the new draft. It exists already, so what goes wrong leaves it staged, with an alert."""
        if not verified:
            self.state.raise_alert("BILL_LEFT_STAGED", bill_id, "not posted: it could not be checked first")
            return
        try:
            self._write(HttpRequest("POST", f"{self._entity_path(BILL, bill_id)}/Microsoft.NAV.post"))
        except WritebackExecutionError as refused:
            self.state.raise_alert("BILL_LEFT_STAGED", bill_id, f"the post action was refused ({refused})")
        except LedgerOutcomeUnknown as unknown:
            self.state.raise_alert("BILL_POST_UNCONFIRMED", bill_id, f"the post action may not have run ({unknown})")

    def _delete_draft(self, external_id: str) -> None:
        """A draft PO, deleted with the ETag of a fresh read; one that is gone already is done."""
        try:
            self._delete_checked(DRAFT_PO, external_id)
        except LedgerReadError as unread:
            code = nothing_sent_code(unread) if isinstance(unread, ErpReadError) else "ERP_UNREADABLE"
            detail = f"Nothing deleted: {external_id} could not be read first ({unread})."
            raise WritebackExecutionError(code, detail) from unread

    def _delete_checked(self, kind: str, external_id: str) -> None:
        """DELETE with If-Match from a fresh GET, only while BC still calls it a Draft."""
        path = self._entity_path(kind, external_id)
        response = self._read(HttpRequest("GET", path, headers=_READ_HEADERS))
        if response is None:
            return  # deleted in Business Central already, or by an earlier attempt
        raw = self._entity(response, external_id)
        if raw.get("status") != DRAFT:
            status = str(raw.get("status"))[:40]
            raise WritebackExecutionError("NOT_A_DRAFT_IN_ERP", f"{external_id} reads {status!r} in Business Central.")
        etag = _etag(raw, response)
        if etag is None:
            raise WritebackExecutionError("ERP_ETAG_MISSING", f"{external_id} came without an ETag; nothing deleted.")
        self._write(HttpRequest("DELETE", path, headers={"If-Match": etag}), gone_is_done=True)

    # -- reads -----------------------------------------------------------------------------------

    def _get(self, kind: str, external_id: str) -> dict | None:
        response = self._read(HttpRequest("GET", self._entity_path(kind, external_id), headers=_READ_HEADERS))
        return None if response is None else self._entity(response, external_id)

    def _entity(self, response: HttpResponse, external_id: str) -> dict:
        raw = self._json(response)
        if not isinstance(raw, dict) or self._raw_id(raw) != external_id:
            raise LedgerReadError(f"Business Central answered something other than {external_id}")
        return raw

    def _lookup_unbound(self, origin: str, kind: str, natural_key: str | None) -> tuple[str, dict] | None:
        """This origin's own document under its key: the first of that vendor no origin is bound to, and only if
        `_adoptable` says a create of this origin went out (BC records no creator to tell whose it is)."""
        if not natural_key:
            return None
        free = [(external_id, raw) for external_id, raw in self._under_key(kind, natural_key)
                if self.state.binding_of(external_id) is None]  # fmt: skip
        if not free or not self._adoptable(origin, kind, natural_key):
            return None
        return free[0]

    def _live_documents_under_key(self, origin: str, kind: str, natural_key: str) -> list[tuple[str, bool]]:
        """BC records no creator, so any live document of the vendor under the number may be this connector's."""
        del origin
        return [(external_id, True) for external_id, raw in self._under_key(kind, natural_key)
                if raw.get("status") != CANCELED]  # fmt: skip

    def _under_key(self, kind: str, natural_key: str) -> list[tuple[str, dict]]:
        """Every document of the vendor under the number, by id: filtered on the number, the vendor checked here."""
        number = natural_key.partition("|")[2]
        query = {"$filter": f"{NUMBER_FIELD[kind]} eq {_literal(number)}"}
        rows = sorted(self._collection(kind, query), key=self._raw_id)
        return [(self._raw_id(raw), raw) for raw in rows if _key_of(raw, kind) == natural_key]

    def _list_bills(self) -> list[dict]:
        return self._collection(BILL, {})

    def _collection(self, kind: str, params: Mapping[str, str]) -> list[dict]:
        """Every object of a collection, page by page through @odata.nextLink; an id listed twice is refused."""
        path = self._collection_path(kind)
        headers = {**_READ_HEADERS, "Prefer": f"odata.maxpagesize={PAGE_SIZE}"}
        rows: list[dict] = []
        seen: set[str] = set()
        query: Mapping[str, str] | None = params
        for _ in range(MAX_PAGES):
            request = HttpRequest("GET", path, params=dict(query or {}), headers=headers)
            page, query = self._page(request, kind, params)
            for raw in page:
                external_id = self._raw_id(raw)
                if external_id in seen:
                    raise LedgerReadError(f"{COLLECTION[kind]} listed {external_id} twice: not one snapshot")
                seen.add(external_id)
                rows.append(raw)
            if len(rows) > MAX_LISTED_DOCUMENTS:
                raise LedgerReadError(f"{COLLECTION[kind]} listed more than {MAX_LISTED_DOCUMENTS}; scope the listing")
            if query is None:
                return rows
        raise LedgerReadError(f"{COLLECTION[kind]} kept paging past {MAX_PAGES} pages")

    def _page(
        self, request: HttpRequest, kind: str, asked: Mapping[str, str]
    ) -> tuple[list[dict], dict[str, str] | None]:
        """One page and the query of the next one, asked for on this connector's own path with the query it sent."""
        response = self._read(request)
        body = self._json(response) if response is not None else None
        rows = body.get("value") if isinstance(body, dict) else None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise LedgerReadError(f"{request.path} answered a page that cannot be read")
        link = body.get("@odata.nextLink")
        if link is None:
            return rows, None
        query = _next_query(link, f"{self._company_tail}/{COLLECTION[kind]}")
        if any(query.get(name) != value for name, value in asked.items()):
            raise LedgerReadError("@odata.nextLink changed the query being read")
        return rows, query

    def _raw_id(self, raw: dict) -> str:
        value = require_safe_id(raw.get("id") if isinstance(raw, dict) else None)
        if not _GUID.fullmatch(value):
            raise ErpReadError(f"{value!r} is not a Business Central id.", status=None, code="ERP_ID_UNSAFE")
        return value.lower()

    def _origin_marked_on(self, raw: dict) -> str | None:
        key = _key_of(raw, BILL)
        return None if key is None else self._origin_by_natural_key(BILL, key)

    def _document(self, raw: dict, kind: str, origin: str | None) -> LedgerDocument:
        external_id = self._raw_id(raw)
        currency = self._currency_of(raw)
        try:
            net, tax, gross = (to_minor(_amount(raw.get(name)), currency) for name in TOTALS)
        except (TypeError, ValueError) as unreadable:
            raise LedgerReadError(f"{external_id}: amounts unreadable ({unreadable})") from unreadable
        vendor = raw.get("vendorId")
        common = {
            "external_id": external_id,
            "origin": origin,
            "kind": kind,
            "supplier_tax_id": _reverse(self.master.vendors, vendor) or f"business_central:vendor:{clip(vendor, 64)}",
            "currency": currency,
            "net_minor": net,
        }
        intent = self.state.intent(origin) if origin is not None else None
        if kind == DRAFT_PO:
            po_number = intent.po_number if intent is not None else _canonical(raw.get("number"))
            return self._assemble(**common, po_number=po_number, status=DOC_DRAFT)
        po_number = self._order_of(raw) or (intent.po_number if intent is not None else UNLINKED_PO)
        status = self._status(raw)
        return self._assemble(**common, po_number=po_number, status=status, tax_minor=tax, gross_minor=gross)

    def _currency_of(self, raw: dict) -> str:
        """The master's code for `currencyId` when it maps currencies; otherwise BC's own `currencyCode`."""
        code = raw.get("currencyCode")
        return _reverse(self.master.currencies, raw.get("currencyId")) or (
            code.strip().upper() if isinstance(code, str) else ""
        )

    def _status(self, raw: dict) -> str:
        status = raw.get("status")
        if isinstance(status, str) and status in KNOWN_STATUSES:
            return self.bill_status(posted=status in POSTED, voided=status == CANCELED)
        raise LedgerReadError(f"{raw.get('id')}: status {str(status)[:40]!r} is not one Business Central documents")

    def _order_of(self, raw: dict) -> str | None:
        """The PO of an invoice BC made from an order (orderId set); None for one typed or sent without it."""
        order_id = raw.get("orderId")
        if not isinstance(order_id, str) or not _GUID.fullmatch(order_id) or order_id == ZERO_GUID:
            return None
        known = self.state.po_number_of(order_id.lower()) or _reverse(self.master.purchase_orders, order_id)
        return known or f"business_central:po:{str(raw.get('orderNumber') or order_id)[:40]}"

    def _error_code(self, response: HttpResponse) -> str:
        """Business Central's `error.code`, if the body is its error JSON and the code is a plain token; else ""."""
        try:
            body = self._json(response)
        except LedgerReadError:
            return ""
        error = body.get("error") if isinstance(body, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        return code if isinstance(code, str) and _ERROR_CODE.fullmatch(code) else ""


_GUID = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")
_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_TENANT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,252}")
_ERROR_CODE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_ENTITY_TAG = re.compile(r'(?:W/)?"[\x21\x23-\x7e]*"')  # RFC 9110 entity-tag, without obs-text
_JSON_HEADERS = {"Content-Type": "application/json"}
_READ_HEADERS = {"Data-Access-Intent": "ReadWrite"}


def _canonical(number: object) -> str:
    """How BC keeps a Code field: trimmed and uppercased."""
    return number.strip().upper() if isinstance(number, str) else ""


def _number_of(cmd: SignedLedgerCommand) -> str:
    return _canonical(cmd.doc_number if cmd.operation.value == BILL else cmd.po_number)


def _key(vendor_id: str, number: str) -> str:
    return f"{vendor_id.strip().lower()}|{number}"


def _key_of(raw: dict, kind: str) -> str | None:
    vendor, number = raw.get("vendorId"), _canonical(raw.get(NUMBER_FIELD[kind]))
    return _key(vendor, number) if isinstance(vendor, str) and vendor.strip() and number else None


def _literal(text: str) -> str:
    """An OData string literal: in single quotes, a quote inside doubled."""
    return "'" + text.replace("'", "''") + "'"


def _net_of(cmd: SignedLedgerCommand) -> int:
    """What the lines come to at the seam's prices, half-up per line: the net BC should hold."""
    return sum(line_amount_minor(parse_decimal(line.qty_decimal), line.unit_price_minor) for line in cmd.lines)


def _reverse(mapping: Mapping[str, str], erp_id: object) -> str | None:
    """The seam key whose BC id is `erp_id`; GUIDs compare without regard to case."""
    wanted = erp_id.strip().lower() if isinstance(erp_id, str) else None
    return next((key for key, value in mapping.items() if value.strip().lower() == wanted), None)


def _amount(value: object) -> Decimal | int:
    if isinstance(value, (Decimal, int)) and not isinstance(value, bool):
        return value
    raise TypeError(f"{str(value)[:40]!r} is not an amount")


def _etag(raw: dict, response: HttpResponse) -> str | None:
    """The entity's ETag (`@odata.etag`, else the ETag header), only if it is a well-formed entity tag."""
    for candidate in (raw.get("@odata.etag"), response.header("ETag")):
        if isinstance(candidate, str) and _ENTITY_TAG.fullmatch(candidate):
            return candidate
    return None


def _next_query(link: object, tail: str) -> dict[str, str]:
    """The query of a continuation link, which must name the environment, company and collection being read.

    Only the end of its path is compared (`tail`): Business Central may write the tenant into a link the
    connector asked for without one. Each `name=value` is percent-decoded as it is (a `+` stays a `+`), and
    a name may appear once.
    """
    try:
        parts = urlsplit(link) if isinstance(link, str) else None
    except ValueError as broken:
        raise LedgerReadError(f"@odata.nextLink cannot be read ({broken})") from broken
    if parts is None:
        raise LedgerReadError("@odata.nextLink is not a link")
    fields = [field.partition("=") for field in parts.query.split("&")]
    query = {unquote(name): unquote(value) for name, _, value in fields}
    readable = bool(parts.query) and all(name and sep for name, sep, _ in fields) and len(query) == len(fields)
    if not unquote(parts.path).lower().endswith(tail.lower()) or not readable:
        raise LedgerReadError("@odata.nextLink points away from the collection being read")
    return query
