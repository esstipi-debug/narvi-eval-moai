"""Oracle NetSuite over SuiteTalk REST web services: record API for writes and reads, SuiteQL for listing.

What the connector relies on, and where it was read (docs.oracle.com, NetSuite help, 2026-11-19;
details and links in docs/connectors/SOURCES.md):

  - External IDs: a record is identified by its type plus its external ID; the REST URL takes
    `eid:<externalId>` wherever an internal ID goes; external IDs hold letters, digits, `_` and `-`
    ("Using External IDs"). The seam's origin is written there (`origin.encode_origin`).
  - Create: `POST /services/rest/record/v1/<type>` answers 204 with the new record's URL in
    `Location`. Delete: `DELETE .../<type>/<id>` answers 204.
  - Record transformation: `POST .../<type>/<id>/!transform/<target>` (documented with salesOrder ->
    invoice). The vendor bill is made from its purchase order this way, so NetSuite keeps the link.
  - SuiteQL: `POST /services/rest/query/v1/suiteql` with `Prefer: transient`, body `{"q": ...}`,
    paged with `limit` and `offset`; the answer carries `items`, `count`, `offset`, `totalResults`.
  - Errors: `{"type", "title", "status", "o:errorDetails": [{"detail", "o:errorCode"}]}`; a
    concurrency limit answers 429 (`CONCURRENCY_LIMIT_EXCEEDED`) with no `Retry-After` documented.
  - Vendor bill approvals: "Pending Approval" has no accounting impact; "Approved" does.

Not found in what was read, so the connector does not depend on it: what a POST with a repeated
externalId answers (a 4xx is re-checked by looking the external ID up), and the exact JSON field
names of a vendor bill (`tranId`, `entity`, `currency`, `approvalStatus`, `createdFrom`, `total`,
`taxTotal`, the `item` sublist). Those are the connector's working assumptions, and the fake in
tests/fakes/netsuite.py is built on the same ones: to be checked against a sandbox.
"""

from __future__ import annotations

import re
from decimal import Decimal
from urllib.parse import quote, urlparse

from ...wire import SignedLedgerCommand, parse_decimal
from ..money import from_minor, to_minor
from ..port import DOC_DRAFT, ConnectorCapabilities, LedgerDocument, LedgerOutcomeUnknown, LedgerReadError
from .base import BILL, DRAFT_PO, LANDING_DIRECT, UNLINKED_PO, LiveLedgerConnector, require_safe_id
from .jsonwire import dumps_exact
from .origin import decode_origin, encode_origin
from .transport import HttpRequest, HttpResponse

RECORD = "/services/rest/record/v1"
SUITEQL = "/services/rest/query/v1/suiteql"
TYPE_OF_KIND = {BILL: "vendorBill", DRAFT_PO: "purchaseOrder"}
APPROVAL_PENDING, APPROVAL_APPROVED, APPROVAL_REJECTED = "1", "2", "3"
LIST_BILLS_QUERY = "SELECT id FROM transaction WHERE type = 'VendBill' ORDER BY id"
PAGE_SIZE = 1000

NETSUITE_CAPABILITIES = ConnectorCapabilities(
    connector="netsuite",
    verification="contract-mock",
    supports_native_fencing=False,
    supports_unique_origin_key=True,
    supports_retry_idempotency_key=False,
    supports_optimistic_etag=False,
    supports_draft_delete=True,
    supports_bill_staging=True,
    supports_native_po_link=True,
    tax_and_rounding_model=(
        "ERP_COMPUTES: NetSuite prices the lines and computes tax with its own engine; the net is compared with "
        "the seam's under the parity policy, and the tax is frozen the first time the bill is read as posted"
    ),
    min_recovery_age_seconds=1.0,
    known_gaps=(
        "NO_NATIVE_FENCING: NetSuite takes no fencing token; a request that already left can land after recovery "
        "gave it up. BidirectionalReconciler lists it as ORPHAN_GL_ENTRY and locks the PO",
        "NO_VERSION_CHECK_ON_DELETE: no ETag or If-Match is documented for the record API, so a draft PO is "
        "deleted even if someone edited it in NetSuite meanwhile",
        "NOT_RUN_AGAINST_A_LIVE_LEDGER: built from the documentation and tested against tests/fakes/netsuite.py",
        "UNIQUE_EXTERNAL_ID_IMPLIED: the help says a record is identified by type plus external ID, not that a "
        "second one is refused; if one lands, reconciliation reports it as DUPLICATE_ORIGIN",
        "STAGING_DEPENDS_ON_THE_ACCOUNT: a bill is sent as Pending Approval, but SuiteApprovals does not route "
        "records made through web services; a bill that posts anyway raises BILL_POSTED_NOT_STAGED",
        "FIELD_NAMES_ASSUMED: vendor bill field names and the purchaseOrder-to-vendorBill transform are the "
        "connector's assumptions; the documentation read shows the generic forms only",
        "TAX_BASELINE_AT_FIRST_POSTED_READ: a tax edit made between approval in NetSuite and the first read is "
        "not seen",
    ),
)


class NetSuiteConnector(LiveLedgerConnector):
    """See the module docstring. `transport` must already carry NetSuite's authentication."""

    TEMPLATE = NETSUITE_CAPABILITIES

    # -- writes ----------------------------------------------------------------------------------

    def _missing_links(self, cmd: SignedLedgerCommand) -> list[str]:
        if cmd.operation.value == BILL and self._po_id(cmd.po_number) is None:
            return [f"purchase order {cmd.po_number} (not created through this connector)"]
        return []

    def _po_id(self, po_number: str) -> str | None:
        return self.state.erp_po_id_of(po_number) or self.master.purchase_orders.get(po_number)

    def _natural_key(self, cmd: SignedLedgerCommand) -> str:
        return encode_origin(cmd.erp_external_ref)

    def _lines(self, cmd: SignedLedgerCommand) -> list[dict]:
        return [
            {
                "item": {"id": self.master.items[line.sku]},
                "quantity": parse_decimal(line.qty_decimal),
                "rate": from_minor(line.unit_price_minor, cmd.currency),
            }
            for line in cmd.lines
        ]

    def _send_create(self, cmd: SignedLedgerCommand) -> str:
        external = encode_origin(cmd.erp_external_ref)
        if cmd.operation.value == DRAFT_PO:
            path = f"{RECORD}/purchaseOrder"
            body = {
                "externalId": external,
                "tranId": cmd.po_number,
                "entity": {"id": self.master.vendors[cmd.supplier_tax_id]},
                "currency": {"id": self.master.currency(cmd.currency)},
                "approvalStatus": {"id": APPROVAL_PENDING},
                "memo": cmd.erp_external_ref,
                "item": {"items": self._lines(cmd)},
            }
        else:
            path = f"{RECORD}/purchaseOrder/{self._po_id(cmd.po_number)}/!transform/vendorBill"
            approval = APPROVAL_APPROVED if self.landing == LANDING_DIRECT else APPROVAL_PENDING
            body = {
                "externalId": external,
                "tranId": cmd.doc_number,
                "approvalStatus": {"id": approval},
                "memo": cmd.erp_external_ref,
                "item": {"items": self._lines(cmd)},
            }
        response = self._write(HttpRequest("POST", path, headers=_JSON_HEADERS, body=_dumps(body)))
        return self._created_id(response, TYPE_OF_KIND[cmd.operation.value], external)

    def _created_id(self, response: HttpResponse, record_type: str, external: str) -> str:
        """The id at the end of `Location`, if it is a record URL of this type; otherwise found by external ID.

        The write has happened by now: whatever goes wrong from here is an unknown outcome, never a refusal.
        """
        location = urlparse(response.header("Location") or "").path.rstrip("/")
        head, _, last = location.rpartition("/")
        if head.endswith(f"{RECORD}/{record_type}") and _SAFE_ID.fullmatch(last):
            return last
        try:
            found = self._get_by_external_id(record_type, external)
        except LedgerReadError as unread:
            raise LedgerOutcomeUnknown(f"{record_type} {external} was created; its id could not be read") from unread
        if found is None:
            raise LedgerOutcomeUnknown(f"{record_type} {external} answered 2xx but cannot be found yet")
        return self._raw_id(found)

    def _delete_draft(self, external_id: str) -> None:
        """A 404 is done: someone deleted the draft in NetSuite, or an earlier attempt did."""
        self._write(HttpRequest("DELETE", f"{RECORD}/purchaseOrder/{_path(external_id)}"), gone_is_done=True)

    # -- reads -----------------------------------------------------------------------------------------

    def _get(self, kind: str, external_id: str) -> dict | None:
        request = HttpRequest(
            "GET", f"{RECORD}/{TYPE_OF_KIND[kind]}/{_path(external_id)}", params={"expandSubResources": "true"}
        )
        response = self._read(request)
        return None if response is None else self._record(response)

    def _get_by_external_id(self, record_type: str, external: str) -> dict | None:
        request = HttpRequest(
            "GET", f"{RECORD}/{record_type}/eid:{_path(external)}", params={"expandSubResources": "true"}
        )
        response = self._read(request)
        return None if response is None else self._record(response)

    def _record(self, response: HttpResponse) -> dict:
        record = self._json(response)
        if not isinstance(record, dict) or "id" not in record:
            raise LedgerReadError("NetSuite answered something that is not a record")
        return record

    def _lookup_unbound(self, origin: str, kind: str, natural_key: str | None) -> tuple[str, dict] | None:
        del natural_key  # the external ID is the key, and it is known from the origin alone
        raw = self._get_by_external_id(TYPE_OF_KIND[kind], encode_origin(origin))
        return None if raw is None else (self._raw_id(raw), raw)

    def _suiteql_page(self, offset: int) -> tuple[list[str], int, int]:
        request = HttpRequest(
            "POST",
            SUITEQL,
            params={"limit": str(PAGE_SIZE), "offset": str(offset)},
            headers={**_JSON_HEADERS, "Prefer": "transient"},
            body=_dumps({"q": LIST_BILLS_QUERY}),
        )
        response = self._read(request)
        page = self._json(response) if response is not None else None
        items = page.get("items") if isinstance(page, dict) else None
        count, total = (page.get("count"), page.get("totalResults")) if isinstance(page, dict) else (None, None)
        if not isinstance(items, list) or not all(isinstance(n, int) and n >= 0 for n in (count, total)):
            raise LedgerReadError("SuiteQL answered a page that cannot be read")
        if count != len(items) or not all(isinstance(item, dict) for item in items):
            raise LedgerReadError("SuiteQL answered a page whose count does not match its items")
        return [require_safe_id(str(item.get("id"))) for item in items], count, total

    def _list_bills(self) -> list[dict]:
        ids: list[str] = []
        offset = 0
        for _ in range(MAX_PAGES):
            page_ids, count, total = self._suiteql_page(offset)
            ids += page_ids
            offset += count
            if count == 0 or offset >= total:
                break
        else:
            raise LedgerReadError(f"SuiteQL kept paging past {MAX_PAGES} pages")
        if len(ids) != len(set(ids)):
            raise LedgerReadError("SuiteQL listed one bill twice while paging; the listing is not a snapshot")
        bills = [self._get(BILL, bill_id) for bill_id in ids]
        return [bill for bill in bills if bill is not None]

    def _raw_id(self, raw: dict) -> str:
        return require_safe_id(str(raw["id"]))

    def _origin_marked_on(self, raw: dict) -> str | None:
        return decode_origin(raw.get("externalId"))

    def _document(self, raw: dict, kind: str, origin: str | None) -> LedgerDocument:
        currency = self.master.reverse(self.master.currencies, _ref(raw, "currency")) or str(_ref(raw, "currency"))
        try:
            net = sum(to_minor(_amount(line["amount"]), currency) for line in raw["item"]["items"])
            tax = to_minor(_amount(raw.get("taxTotal", 0)), currency)
            gross = to_minor(_amount(raw["total"]), currency)
        except (KeyError, TypeError, ValueError) as unreadable:
            raise LedgerReadError(f"{raw.get('id')}: amounts unreadable ({unreadable})") from unreadable
        vendor = _ref(raw, "entity")
        common = {
            "external_id": str(raw["id"]),
            "origin": origin,
            "kind": kind,
            "supplier_tax_id": self.master.reverse(self.master.vendors, vendor) or f"netsuite:vendor:{vendor}",
            "currency": currency,
            "net_minor": net,
        }
        if kind == DRAFT_PO:
            return self._assemble(**common, po_number=str(raw.get("tranId", "")), status=DOC_DRAFT)
        approval = _ref(raw, "approvalStatus")
        status = self.bill_status(
            posted=approval == APPROVAL_APPROVED,
            voided=_ref(raw, "status") == "voided",
            rejected=approval == APPROVAL_REJECTED,
        )
        return self._assemble(
            **common, po_number=self._po_number(raw), status=status, tax_minor=tax, gross_minor=gross
        )

    def _po_number(self, raw: dict) -> str:
        po_id = _ref(raw, "createdFrom")
        if po_id is None:
            return UNLINKED_PO
        known = self.state.po_number_of(str(po_id)) or self.master.reverse(self.master.purchase_orders, str(po_id))
        return known or f"netsuite:po:{po_id}"

    def _error_code(self, response: HttpResponse) -> str:
        """NetSuite's `o:errorCode`, if the body is its error JSON and the code is a plain token; else ""."""
        try:
            body = self._json(response)
        except LedgerReadError:
            return ""
        details = body.get("o:errorDetails") if isinstance(body, dict) else None
        first = details[0] if isinstance(details, list) and details else None
        code = first.get("o:errorCode") if isinstance(first, dict) else None
        return code if isinstance(code, str) and _ERROR_CODE.fullmatch(code) else ""


_JSON_HEADERS = {"Content-Type": "application/json"}
_dumps = dumps_exact
_SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_ERROR_CODE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
MAX_PAGES = 10_000


def _path(segment: str) -> str:
    """One URL path segment: every reserved character escaped, `/` included."""
    return quote(segment, safe="")


def _ref(raw: dict, name: str) -> str | None:
    value = raw.get(name)
    return None if not isinstance(value, dict) or value.get("id") is None else str(value["id"])


def _amount(value: object) -> Decimal | int | str:
    if isinstance(value, (Decimal, int, str)) and not isinstance(value, bool):
        return value
    raise TypeError(f"{value!r} is not an amount")
