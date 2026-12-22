"""A fake Business Central: API v2.0 purchase invoices and purchase orders, as the connector's sources describe them.

Documented (learn.microsoft.com, 2026-11-19) and played as written: paths under
/v2.0[/<tenant>]/<environment>/api/v2.0/companies(<id>); POST answers 201 with the object, and a new one
is a Draft; lines nested in the POST (deep insert); Microsoft.NAV.post answers 204 and keeps the id;
DELETE needs If-Match and answers 204; `Prefer: odata.maxpagesize` with `@odata.nextLink`; 429 when
throttled; the `{"error": {"code", "message"}}` body; "You may not enter numbers manually" without
Manual Nos.; the status names; totals the client cannot write.

Assumed, the same way the connector assumes it: several nested lines in one deep insert; the ETag in
`@odata.etag`; a stale ETag answered 409 Request_EntityChanged and a missing one 400
BadRequest_InvalidToken; a repeated PO number 400 Internal_EntityWithSameKeyExists; `number` and
`vendorInvoiceNumber` kept trimmed and uppercased, and filtered exactly; `$filter` on them as `eq`
terms joined by `or`, quotes doubled; `@odata.nextLink` absolute, carrying a `$skiptoken`; line amounts
rounded per line (half-up unless `rounding` says otherwise) and tax half-up per line; nothing to post
without lines; an unposted invoice deleted, not cancelled, when an accountant voids it.
"""

from __future__ import annotations

import itertools
import re
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from urllib.parse import quote, urlencode

from erp_control_seam.adapters.live.base import BILL, DRAFT_PO, MasterData, RetryPolicy
from erp_control_seam.adapters.live.business_central import BusinessCentralConnector
from erp_control_seam.adapters.live.jsonwire import JsonWireError, dumps_exact, loads_exact
from erp_control_seam.adapters.live.transport import HttpRequest, HttpResponse
from erp_control_seam.adapters.money import from_minor
from erp_control_seam.wire import SignedLedgerCommand

from fakes.http import FaultyTransport

HOST = "https://api.businesscentral.dynamics.com"
ENVIRONMENT = "production"
COMPANY = "c0a1b2c3-0000-4000-8000-000000000001"
VENDOR_A, VENDOR_B = "0e1d0000-0000-4000-8000-00000000000a", "0e1d0000-0000-4000-8000-00000000000b"
ITEM_1, ITEM_2 = "1a000000-0000-4000-8000-000000000001", "1a000000-0000-4000-8000-000000000002"
USD, EUR = "c0000000-0000-4000-8000-000000000840", "c0000000-0000-4000-8000-000000000978"
ZERO = "00000000-0000-0000-0000-000000000000"
MASTER = MasterData(
    vendors={"76.111.111-1": VENDOR_A, "76.222.222-2": VENDOR_B},
    items={"SKU-1": ITEM_1, "SKU-2": ITEM_2},
    currencies={"USD": USD},
)
CURRENCY_CODES = {USD: "USD", EUR: "EUR"}
INVOICES, ORDERS = "purchaseInvoices", "purchaseOrders"
SET_OF_KIND = {BILL: INVOICES, DRAFT_PO: ORDERS}
LINES = {INVOICES: "purchaseInvoiceLines", ORDERS: "purchaseOrderLines"}
PRICE = {INVOICES: "unitCost", ORDERS: "directUnitCost"}
NUMBER = {INVOICES: "vendorInvoiceNumber", ORDERS: "number"}
CENT = Decimal("0.01")
JSON = {"Content-Type": "application/json; odata.metadata=minimal"}
MANUAL_NOS = (
    "You may not enter numbers manually. If you want to enter numbers manually, please activate Manual Nos. in "
    "No. Series P-ORD."
)
INVALID_TOKEN = (
    "Could not validate the client concurrency token required by the service. Please provide a valid token in "
    "the client request."
)

_PATH = re.compile(
    r"/v2\.0/(?:(?P<tenant>[^/]+)/)?(?P<env>[^/]+)/api/v2\.0/companies\((?P<company>[^)]*)\)"
    r"/(?P<set>purchaseInvoices|purchaseOrders)(?:\((?P<id>[^)]*)\))?(?P<action>/Microsoft\.NAV\.post)?"
)
_TERM = re.compile(r"(?P<field>[A-Za-z]+) eq '(?P<value>(?:[^']|'')*)'")


def _error(status: int, code: str, message: str, headers: dict | None = None) -> HttpResponse:
    return HttpResponse(status, {**JSON, **(headers or {})}, dumps_exact({"error": {"code": code, "message": message}}))


def _ok(status: int, body: object) -> HttpResponse:
    return HttpResponse(status, JSON, dumps_exact(body))


def _code(value: object) -> str:
    """How BC keeps a Code field: trimmed and uppercased."""
    return value.strip().upper() if isinstance(value, str) else ""


def _header(request: HttpRequest, name: str) -> str | None:
    return next((value for key, value in request.headers.items() if key.lower() == name.lower()), None)


def _filter_values(text: str, field: str) -> set[str] | None:
    """`<field> eq '<value>'` terms joined by ` or `; None for anything else (BC answers a syntax error)."""
    values: set[str] = set()
    position = 0
    while True:
        match = _TERM.match(text, position)
        if match is None or match["field"] != field:
            return None
        values.add(match["value"].replace("''", "'"))
        position = match.end()
        if position == len(text):
            return values
        if not text.startswith(" or ", position):
            return None
        position += len(" or ")


def _etag(record: dict) -> str:
    return f'W/"JzQ0O{record["_version"]}Jw=="'


def _retotal(record: dict) -> None:
    lines = record["_lines"]
    net = sum((line["amountExcludingTax"] for line in lines), Decimal("0"))
    tax = sum((line["totalTaxAmount"] for line in lines), Decimal("0"))
    record.update(totalAmountExcludingTax=net, totalTaxAmount=tax, totalAmountIncludingTax=net + tax)


class FakeBusinessCentral:
    def __init__(
        self,
        *,
        tax_rate: Decimal = Decimal("0"),
        rounding: str = ROUND_HALF_UP,
        page_size: int = 20_000,
        manual_po_numbers: bool = True,
        keeps_po_numbers: bool = True,
        nested_line_limit: int | None = None,
        tenant: str | None = None,
    ) -> None:
        self.sets: dict[str, dict[str, dict]] = {INVOICES: {}, ORDERS: {}}
        self.tax_rate, self.rounding, self.page_size, self.tenant = tax_rate, rounding, page_size, tenant
        self.manual_po_numbers, self.keeps_po_numbers = manual_po_numbers, keeps_po_numbers
        self.nested_line_limit = nested_line_limit
        self.refuse_next_write_with: str | None = None  # a raw body to refuse the next write with (400)
        self.refuse_next_write = self.garble_next_read = self.omit_etag = False
        self.concurrent_edit_before_delete = self.repeat_on_next_page = False
        self.reject_auth = self.reject_auth_writes = self.rate_limited = self.rate_limited_writes = 0
        self.server_errors = 0
        self.retry_after: str | None = None
        self.next_post_status: int | None = None
        self.create_answer: str | None = None  # a body to answer the next create with, instead of the object
        self.next_link_path: str | None = None  # where @odata.nextLink points, instead of the collection read
        self._ids = itertools.count(1)
        self._numbers = itertools.count(1001)
        self._deleted: dict[str, dict] = {}
        self._before_void: dict[str, str] = {}

    # -- HTTP ------------------------------------------------------------------------------------------

    def is_write(self, request: HttpRequest) -> bool:
        return request.method != "GET"

    def handle(self, request: HttpRequest) -> HttpResponse:
        fault = self._fault(request)
        return fault if fault is not None else self._route(request)

    def _fault(self, request: HttpRequest) -> HttpResponse | None:
        write = self.is_write(request)
        if self.reject_auth or (self.reject_auth_writes and write):
            if self.reject_auth:
                self.reject_auth -= 1
            else:
                self.reject_auth_writes -= 1
            return _error(401, "Authentication_InvalidCredentials", "The server has rejected the client credentials")
        if self.rate_limited or (self.rate_limited_writes and write):
            if self.rate_limited:
                self.rate_limited -= 1
            else:
                self.rate_limited_writes -= 1
            extra = {"Retry-After": self.retry_after} if self.retry_after else {}
            return _error(429, "TooManyRequests", "Too many requests.", extra)
        return self._write_fault(request) if write else self._read_fault()

    def _write_fault(self, request: HttpRequest) -> HttpResponse | None:
        del request
        if self.server_errors:
            self.server_errors -= 1
            return _error(500, "Internal_ServerError", "Cannot establish a connection to the SQL Server/Database.")
        if self.refuse_next_write:
            self.refuse_next_write = False
            return _error(400, "Application_FieldValidationException", "Vendor Posting Group must have a value.")
        if self.refuse_next_write_with is not None:
            body, self.refuse_next_write_with = self.refuse_next_write_with, None
            return HttpResponse(400, {"Content-Type": "text/plain"}, body)
        return None

    def _read_fault(self) -> HttpResponse | None:
        if self.garble_next_read:
            self.garble_next_read = False
            return HttpResponse(200, JSON, "<html>maintenance</html>")
        return None

    def _route(self, request: HttpRequest) -> HttpResponse:
        match = _PATH.fullmatch(request.path)
        ours = match is not None and (match["tenant"], match["env"], match["company"]) == (
            self.tenant, ENVIRONMENT, COMPANY
        )
        if not ours:
            return _error(404, "BadRequest_ResourceNotFound", f"Resource not found for the segment {request.path!r}.")
        entity_set, key = match["set"], match["id"]
        if key is None:
            return self._collection(request, entity_set)
        record = self.sets[entity_set].get(key)
        if record is None:
            return _error(404, "BadRequest_NotFound", f"The {entity_set} record {key} does not exist.")
        if match["action"]:
            return self._post(request, entity_set, record)
        if request.method == "DELETE":
            return self._delete(request, entity_set, record)
        if request.method == "GET":
            return _ok(200, self._view(record))
        return _error(405, "BadRequest_MethodNotAllowed", f"{request.method} is not allowed here.")

    def _view(self, record: dict) -> dict:
        view = {key: value for key, value in record.items() if not key.startswith("_")}
        return view if self.omit_etag else {"@odata.etag": _etag(record), **view}

    # -- collections ---------------------------------------------------------------------------------

    def _collection(self, request: HttpRequest, entity_set: str) -> HttpResponse:
        if request.method == "POST":
            return self._create(entity_set, request.body)
        if request.method != "GET":
            return _error(405, "BadRequest_MethodNotAllowed", f"{request.method} is not allowed on a collection.")
        rows = sorted(self.sets[entity_set].values(), key=lambda record: record["id"])
        text = request.params.get("$filter")
        if text is not None:
            values = _filter_values(text, NUMBER[entity_set])
            if values is None:
                return _error(400, "BadRequest_NotFound", "Bad Request - Error in query syntax")
            rows = [record for record in rows if record[NUMBER[entity_set]] in values]
        return self._page_of(request, rows)

    def _page_of(self, request: HttpRequest, rows: list[dict]) -> HttpResponse:
        prefer = _header(request, "Prefer") or ""
        asked = int(prefer.split("=", 1)[1]) if prefer.startswith("odata.maxpagesize=") else self.page_size
        size, offset = min(asked, self.page_size), int(request.params.get("$skiptoken", "0"))
        page = [self._view(record) for record in rows[offset : offset + size]]
        if self.repeat_on_next_page and offset:
            page.insert(0, self._view(rows[0]))
        body: dict = {"@odata.context": f"{HOST}{request.path}/$metadata", "value": page}
        if offset + size < len(rows):
            params = {**{k: v for k, v in request.params.items() if k != "$skiptoken"}, "$skiptoken": str(offset + size)}
            body["@odata.nextLink"] = f"{HOST}{self.next_link_path or request.path}?{urlencode(params, quote_via=quote)}"
        return _ok(200, body)

    def _create(self, entity_set: str, text: str | None) -> HttpResponse:
        try:
            body = loads_exact(text or "")
        except JsonWireError:
            body = None
        if not isinstance(body, dict):
            return _error(400, "BadRequest", "Invalid Request Body")
        number = self._number_for(entity_set, body)
        if isinstance(number, HttpResponse):
            return number
        try:
            lines = [self._line(entity_set, line, n) for n, line in enumerate(body.get(LINES[entity_set], []), start=1)]
        except (KeyError, TypeError, ArithmeticError):
            return _error(400, "BadRequest", "Invalid Request Body")
        record = self._record(entity_set, body, number, lines[: self.nested_line_limit])
        if self.create_answer is not None:
            answer, self.create_answer = self.create_answer, None
            return HttpResponse(201, JSON, answer)
        return _ok(201, self._view(record))

    def _number_for(self, entity_set: str, body: dict) -> str | HttpResponse:
        if entity_set == INVOICES:
            return _code(body.get("vendorInvoiceNumber"))
        sent = body.get("number")
        if sent is not None and not self.manual_po_numbers:
            return _error(400, "Application_DialogException", MANUAL_NOS)
        number = _code(sent) if sent is not None and self.keeps_po_numbers else f"106{next(self._numbers)}"
        if any(record["number"] == number for record in self.sets[ORDERS].values()):
            return _error(400, "Internal_EntityWithSameKeyExists", f"The Purchase Header {number} already exists.")
        return number

    def _line(self, entity_set: str, line: dict, sequence: int) -> dict:
        price_field = PRICE[entity_set]
        quantity, price = Decimal(line["quantity"]), Decimal(line[price_field])
        amount = (quantity * price).quantize(CENT, rounding=self.rounding)
        tax = (amount * self.tax_rate).quantize(CENT, rounding=ROUND_HALF_UP)
        return {"id": self._new_id(), "sequence": 10_000 * sequence, "lineType": line.get("lineType"),
                "itemId": line.get("itemId"), "quantity": quantity, price_field: price, "amountExcludingTax": amount,
                "totalTaxAmount": tax, "amountIncludingTax": amount + tax}  # fmt: skip

    def _record(self, entity_set: str, body: dict, number: str, lines: list[dict]) -> dict:
        currency_id = body.get("currencyId", ZERO)
        record = {"id": self._new_id(), "number": number, "vendorId": body.get("vendorId"), "currencyId": currency_id,
                  "currencyCode": CURRENCY_CODES.get(currency_id, body.get("currencyCode", "")), "status": "Draft",
                  "_lines": lines, "_version": 1}  # fmt: skip
        if entity_set == INVOICES:
            record.update(number=f"108{next(self._numbers)}", vendorInvoiceNumber=number, orderId=ZERO, orderNumber="")
        _retotal(record)
        self.sets[entity_set][record["id"]] = record
        return record

    def _new_id(self) -> str:
        n = next(self._ids)
        return f"{n:08x}-0000-4000-8000-{n:012x}"

    # -- one document ---------------------------------------------------------------------------------

    def _post(self, request: HttpRequest, entity_set: str, record: dict) -> HttpResponse:
        if request.method != "POST" or entity_set != INVOICES:
            return _error(400, "BadRequest_MethodNotImplemented", "Entity does not support bound actions.")
        if self.next_post_status is not None:
            status, self.next_post_status = self.next_post_status, None
            return _error(status, "Application_DialogException", "The posting date is not within your allowed range.")
        if not record["_lines"]:
            return _error(400, "Application_DialogException", "There is nothing to post.")
        record.update(status="Open", number=f"PPI{next(self._numbers)}")
        record["_version"] += 1
        return HttpResponse(204)

    def _delete(self, request: HttpRequest, entity_set: str, record: dict) -> HttpResponse:
        if self.concurrent_edit_before_delete:  # someone edits it in BC between the connector's read and its delete
            self.concurrent_edit_before_delete = False
            record["_version"] += 1
        tag = _header(request, "If-Match")
        if tag is None:
            return _error(400, "BadRequest_InvalidToken", INVALID_TOKEN)
        if tag not in ("*", _etag(record)):
            return _error(409, "Request_EntityChanged", "Another user has already changed the record.")
        del self.sets[entity_set][record["id"]]
        return HttpResponse(204)

    # -- an accountant working in Business Central --------------------------------------------------------

    def invoice(self, invoice_id: str) -> dict:
        return self.sets[INVOICES][invoice_id]

    def order(self, po_number: str) -> dict:
        return next(record for record in self.sets[ORDERS].values() if record["number"] == po_number)

    def touch(self, entity_set: str, record_id: str) -> None:
        self.sets[entity_set][record_id]["_version"] += 1

    def void(self, invoice_id: str) -> None:
        """A posted invoice is cancelled; an unposted one is deleted, which is what voiding it means in BC."""
        record = self.invoice(invoice_id)
        self._before_void[invoice_id] = record["status"]
        if record["status"] == "Draft":
            self._deleted[invoice_id] = self.sets[INVOICES].pop(invoice_id)
            return
        record["status"] = "Canceled"
        record["_version"] += 1

    def repost(self, invoice_id: str) -> None:
        """Test-only undo of `void`."""
        if invoice_id in self._deleted:
            self.sets[INVOICES][invoice_id] = self._deleted.pop(invoice_id)
        record = self.invoice(invoice_id)
        record["status"] = self._before_void.pop(invoice_id)
        record["_version"] += 1

    def edit_amount(self, invoice_id: str, net_minor: int) -> None:
        record = self.invoice(invoice_id)
        first, *others = record["_lines"]
        first["amountExcludingTax"] = from_minor(net_minor, "USD") - sum(
            (line["amountExcludingTax"] for line in others), Decimal("0")
        )
        first["amountIncludingTax"] = first["amountExcludingTax"] + first["totalTaxAmount"]
        _retotal(record)
        record["_version"] += 1

    def edit_tax(self, invoice_id: str, tax_minor: int) -> None:
        record = self.invoice(invoice_id)
        first, *others = record["_lines"]
        first["totalTaxAmount"] = from_minor(tax_minor, "USD") - sum(
            (line["totalTaxAmount"] for line in others), Decimal("0")
        )
        first["amountIncludingTax"] = first["amountExcludingTax"] + first["totalTaxAmount"]
        _retotal(record)
        record["_version"] += 1

    def move_to_po(self, invoice_id: str, po_number: str) -> None:
        """What an invoice BC made from another order would carry; BC itself lets no client set it."""
        order = self.order(po_number)
        self.invoice(invoice_id).update(orderId=order["id"], orderNumber=order["number"])

    def typed_invoice(
        self, vendor_id: str, vendor_invoice_number: str, net_minor: int, *, order: dict | None = None
    ) -> str:
        """A posted invoice typed in BC's own screens, from an order when `order` is given."""
        line = {"lineType": "Item", "itemId": ITEM_1, "quantity": Decimal("1"), "unitCost": from_minor(net_minor, "USD")}
        body = {"vendorId": vendor_id, "currencyId": USD}
        record = self._record(INVOICES, body, _code(vendor_invoice_number), [self._line(INVOICES, line, 1)])
        record["status"] = "Open"
        if order is not None:
            record.update(orderId=order["id"], orderNumber=order["number"])
        return record["id"]

    def loose_entry(self, po_number: str, net_minor: int) -> str:
        """An invoice an accountant types for that PO's vendor: no order link and no number the seam wrote."""
        return self.typed_invoice(self.order(po_number)["vendorId"], f"HAND-{next(self._numbers)}", net_minor)

    def bill_from_order(self, po_number: str, net_minor: int) -> str:
        order = self.order(po_number)
        return self.typed_invoice(order["vendorId"], f"HAND-{next(self._numbers)}", net_minor, order=order)

    def count(self, kind: str, natural_key: str) -> int:
        entity_set = SET_OF_KIND[kind]
        vendor, _, number = natural_key.partition("|")
        return sum(
            1
            for record in self.sets[entity_set].values()
            if str(record["vendorId"]).lower() == vendor and record[NUMBER[entity_set]] == number
        )


class BusinessCentralKit:
    """The contract kit: the connector over a fake Business Central, with the network and the accountant played."""

    name = "business_central"

    def __init__(self, **server_options: object) -> None:
        self.server = FakeBusinessCentral(**server_options)
        self.transport = FaultyTransport(self.server)
        self.sleeps: list[float] = []
        self.erp: BusinessCentralConnector | None = None

    def make_erp(self, db: Path | str, **options: object) -> BusinessCentralConnector:
        defaults = {
            "master": MASTER,
            "company_id": COMPANY,
            "environment": ENVIRONMENT,
            "tenant": self.server.tenant,
            "min_recovery_age_seconds": 900.0,
            "retry": RetryPolicy(sleep=self.sleeps.append),
        }
        self.erp = BusinessCentralConnector(transport=self.transport, state=db, **{**defaults, **options})
        return self.erp

    @property
    def _erp(self) -> BusinessCentralConnector:
        if self.erp is None:
            raise AssertionError("make_erp was not called")
        return self.erp

    def lose_next_response(self) -> None:
        self.transport.lose_next_write()

    def stall_next_write(self) -> None:
        self.transport.stall_next_write()

    def land_stalled_write(self) -> None:
        self.transport.land_stalled()

    def refuse_next_write(self, cmd: SignedLedgerCommand) -> None:
        del cmd
        self.server.refuse_next_write = True

    def fail_next_read(self) -> None:
        self.transport.fail_next_read()

    def documents_for(self, origin_ref: str) -> int:
        intent = self._erp.state.intent(origin_ref)
        return 0 if intent is None else self.server.count(intent.doc_kind, intent.natural_key)

    def void(self, external_id: str) -> None:
        self.server.void(external_id)

    def repost(self, external_id: str) -> None:
        self.server.repost(external_id)

    def edit_amount(self, external_id: str, amount_minor: int) -> None:
        self.server.edit_amount(external_id, amount_minor)

    def move_to_po(self, external_id: str, po_number: str) -> None:
        self.server.move_to_po(external_id, po_number)

    def loose_entry(self, po_number: str, amount_minor: int) -> str:
        return self.server.loose_entry(po_number, amount_minor)
