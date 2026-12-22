"""A fake Xero Accounting API (api.xro 2.0): ACCPAY bills and purchase orders, as the connector's sources say.

Played as the OpenAPI spec (XeroAPI/Xero-OpenAPI, xero_accounting.yaml) writes it: the xero-tenant-id header on
every path; PUT /Invoices and PUT /PurchaseOrders answering 200 with the documents, a refusal as a 400 Error body
when summarizeErrors=true or as the document's ValidationErrors inside a 200 when it is not; GET /Invoices with
where Type=="ACCPAY", Statuses, ContactIDs and InvoiceNumbers (comma-separated lists) and createdByMyApp, up to
100 a page with a pagination object; GET one invoice or PO by id; GET /PurchaseOrders/{PurchaseOrderNumber};
POST /PurchaseOrders/{id} with Status DELETED, refused as a 400; PurchaseOrderNumber unique ("Order number must
be unique"); LineAmount = Quantity x UnitAmount; LineAmountTypes Exclusive when not given; Total = SubTotal +
TotalTax; dates as /Date(...)/ strings. The organisation also holds a sales invoice (ACCREC), so a listing that
forgot `where` would read it.
Played as the official SDKs read it: 429 with Retry-After seconds and X-Rate-Limit-Problem.
Assumed, the way the connector assumes it and never more forgiving: 404 for an unknown id or number; 403 without
the tenant header; 406 without Accept: application/json and 415 for a write without a JSON Content-Type (what
Xero does then is not in the spec); 401 for a rejected token; a unit amount kept to two decimals unless unitdp=4;
LineAmount and TaxAmount rounded half up (the rounding is configurable); an Idempotency-Key forgotten as soon as
it is answered, the shortest retention the spec allows (`keeps_idempotency_keys=True` plays the promise, and then
a key reused with another body answers 400); a billed PO cannot be deleted; voiding a draft bill deletes it.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from urllib.parse import unquote

from erp_control_seam.adapters.live.base import MasterData, RetryPolicy
from erp_control_seam.adapters.live.jsonwire import JsonWireError, dumps_exact, loads_exact
from erp_control_seam.adapters.live.transport import HttpResponse
from erp_control_seam.adapters.live.xero import API, BILLS_ONLY, XeroConnector
from erp_control_seam.adapters.money import currency_exponent, from_minor
from erp_control_seam.wire import SignedLedgerCommand

from fakes.http import FaultyTransport

TENANT = "6b8f3c2e-1d4a-4e5b-9c7d-0a1b2c3d4e5f"
CONTACT_A, CONTACT_B = "1f0e2d3c-4b5a-4968-8776-655443322110", "2a1b0c9d-8e7f-4a6b-9c5d-4e3f2a1b0c9d"
CUSTOMER = "3c2b1a09-8f7e-4d6c-9b5a-493827160504"
MASTER = MasterData(
    vendors={"76.111.111-1": CONTACT_A, "76.222.222-2": CONTACT_B},
    items={"SKU-1": "WIDGET-1", "SKU-2": "WIDGET-2"},
)
PAGE = 100
ID = {"Invoices": "InvoiceID", "PurchaseOrders": "PurchaseOrderID"}
TODAY, TODAY_MS, NOW_MS = "2026-11-19T00:00:00", "/Date(1763510400000+0000)/", "/Date(1763560800000+0000)/"
_ONE = re.compile(rf"{re.escape(API)}/(?P<collection>Invoices|PurchaseOrders)/(?P<key>[^/]+)")
_GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_JSON = {"Content-Type": "application/json"}


def _header(request, name: str) -> str | None:
    return next((value for key, value in request.headers.items() if key.lower() == name.lower()), None)


def _error(status: int, message: str, *, error_type: str = "ValidationException", headers: dict | None = None):
    body = {"ErrorNumber": 10, "Type": error_type, "Message": message,
            "Elements": [{"ValidationErrors": [{"Message": message}]}]}  # fmt: skip
    return HttpResponse(status, {**_JSON, **(headers or {})}, dumps_exact(body))


def _not_found():
    return HttpResponse(404, {"Content-Type": "text/plain"}, "The resource you're looking for cannot be found")


def _minor(currency: str) -> Decimal:
    return Decimal(1).scaleb(-currency_exponent(currency))


def _listed(text: str) -> set[str]:
    return {part.strip().lower() for part in text.split(",")}


class FakeXero:
    def __init__(
        self,
        *,
        tax_rate: Decimal = Decimal("0"),
        rounding: str = ROUND_HALF_UP,
        keeps_idempotency_keys: bool = False,
        currencies: tuple[str, ...] = ("USD", "AUD", "KWD"),
    ) -> None:
        self.documents: dict[str, dict[str, dict]] = {"Invoices": {}, "PurchaseOrders": {}}
        self.by_app: set[str] = set()
        self.tax_rate, self.rounding = tax_rate, rounding
        self.keeps_idempotency_keys = keeps_idempotency_keys
        self.keys: dict[str, tuple[str | None, object]] = {}
        self.currencies = frozenset(currencies)
        self.contacts = {CONTACT_A: "Proveedor Alpha", CONTACT_B: "Proveedor Beta", CUSTOMER: "A Customer"}
        self.items = {"WIDGET-1", "WIDGET-2"}
        self.refuse_next_write = self.garble_next_read = False
        self.reject_auth = self.rate_limited = self.rate_limited_writes = self.server_errors = 0
        self.retry_after: str | None = None
        self._previous: dict[str, str] = {}
        self._next = 0
        self._sale()

    # -- HTTP ------------------------------------------------------------------------------------------

    def is_write(self, request) -> bool:
        return request.method != "GET"

    def handle(self, request):
        refused = self._gate(request) or self._faults(request)
        return refused if refused is not None else self._route(request)

    def _gate(self, request):
        if _header(request, "xero-tenant-id") != TENANT:
            return _error(403, "AuthorizationUnsuccessful", error_type="Forbidden")
        if _header(request, "Accept") != "application/json":  # the SDKs ask for JSON; what Xero sends otherwise is
            return _error(406, "Not Acceptable", error_type="NotAcceptable")  # not in the spec: refused here
        if self.is_write(request) and _header(request, "Content-Type") != "application/json":
            return _error(415, "Unsupported Media Type", error_type="UnsupportedMediaType")
        if self.reject_auth:
            self.reject_auth -= 1
            return _error(401, "AuthenticationUnsuccessful", error_type="Unauthorized")
        return None

    def _faults(self, request):
        write = self.is_write(request)
        if self.garble_next_read and not write:
            self.garble_next_read = False
            return HttpResponse(200, _JSON, "<html>Xero is down for maintenance</html>")
        if self.rate_limited or (self.rate_limited_writes and write):
            if self.rate_limited:
                self.rate_limited -= 1
            else:
                self.rate_limited_writes -= 1
            extra = {"X-Rate-Limit-Problem": "minute", **({"Retry-After": self.retry_after} if self.retry_after else {})}
            return _error(429, "Rate limit exceeded", error_type="RateLimit", headers=extra)
        if write and self.server_errors:
            self.server_errors -= 1
            return _error(500, "An unexpected error occurred", error_type="UnknownError")
        return None

    def _route(self, request):
        method, path = request.method, request.path
        if path in (f"{API}/Invoices", f"{API}/PurchaseOrders") and method == "PUT":
            collection = path.rsplit("/", 1)[-1]
            return self._idempotent(request, lambda: self._create(collection, request))
        if path == f"{API}/Invoices" and method == "GET":
            return self._list(request.params)
        match = _ONE.fullmatch(path)
        if match is None:
            return _not_found()
        collection, key = match["collection"], unquote(match["key"])
        if method == "GET":
            return self._get(collection, key)
        if method == "POST" and collection == "PurchaseOrders":
            return self._idempotent(request, lambda: self._delete_po(key, request))
        return _not_found()

    def _idempotent(self, request, apply: Callable[[], object]):
        key = _header(request, "Idempotency-Key")
        if key is not None and len(key) > 128:
            return _error(400, "Idempotency-Key is longer than 128 characters")
        held = self.keys.get(key) if key is not None else None
        if held is not None:
            body, answer = held
            return answer if body == request.body else _error(400, "This Idempotency-Key was used with another body")
        answer = apply()
        if key is not None and self.keeps_idempotency_keys:
            self.keys[key] = (request.body, answer)
        return answer

    def _answer(self, collection: str, documents: list[dict], pagination: dict | None = None):
        self._next += 1
        body: dict = {"Id": f"00000000-0000-4000-9000-{self._next:012x}", "Status": "OK",
                      "ProviderName": "narvi fake", "DateTimeUTC": NOW_MS}  # fmt: skip
        if pagination is not None:
            body["pagination"] = pagination
        body[collection] = documents
        return HttpResponse(200, _JSON, dumps_exact(body))

    # -- writes ----------------------------------------------------------------------------------------

    def _incoming(self, request, collection: str) -> dict | None:
        try:
            body = loads_exact(request.body or "")
        except JsonWireError:
            return None
        documents = body.get(collection) if isinstance(body, dict) else None
        ok = isinstance(documents, list) and len(documents) == 1 and isinstance(documents[0], dict)
        return documents[0] if ok else None

    def _create(self, collection: str, request):
        draft = self._incoming(request, collection)
        if draft is None:
            return _error(400, f"The body must hold {collection} with one document")
        errors = self._refusals() + self._common_errors(draft) + self._kind_errors(collection, draft)
        if errors:
            return self._refused(request, collection, draft, errors)
        unitdp = request.params.get("unitdp") if collection == "Invoices" else None
        return self._answer(collection, [self._store(collection, draft, unitdp=unitdp, by_app=True)])

    def _refusals(self) -> list[str]:
        refused, self.refuse_next_write = self.refuse_next_write, False
        return ["Refused for the test"] if refused else []

    def _refused(self, request, collection: str, draft: dict, errors: list[str]):
        if request.params.get("summarizeErrors") == "true":
            return _error(400, "; ".join(errors))
        echo = {**draft, ID[collection]: "00000000-0000-0000-0000-000000000000", "HasErrors": True,
                "StatusAttributeString": "ERROR", "ValidationErrors": [{"Message": error} for error in errors]}  # fmt: skip
        return self._answer(collection, [echo])

    def _common_errors(self, draft: dict) -> list[str]:
        contact = draft.get("Contact")
        contact_id = contact.get("ContactID") if isinstance(contact, dict) else None
        errors = [] if isinstance(contact_id, str) and contact_id.lower() in self.contacts else ["Contact not found"]
        if draft.get("CurrencyCode") not in self.currencies:
            errors.append("The currency is not enabled for this organisation")
        if draft.get("LineAmountTypes", "Exclusive") not in ("Exclusive", "Inclusive", "NoTax"):
            errors.append("LineAmountTypes is not valid")
        items = draft.get("LineItems")
        if not isinstance(items, list) or not items:
            return [*errors, "A document needs at least one line item"]
        return errors + [problem for item in items if (problem := self._line_error(item))]

    def _line_error(self, item: object) -> str | None:
        if not isinstance(item, dict) or item.get("ItemCode") not in self.items:
            return "Item code is not valid"
        quantity, unit = item.get("Quantity"), item.get("UnitAmount")
        if not isinstance(quantity, (int, Decimal)) or quantity <= 0:
            return "Quantity must be above zero"
        if not isinstance(unit, (int, Decimal)) or unit < 0:
            return "Unit amount cannot be negative"
        return None

    def _kind_errors(self, collection: str, draft: dict) -> list[str]:
        if collection == "Invoices":
            errors = [] if draft.get("Type") == "ACCPAY" else ["This fake creates bills (ACCPAY) only"]
            if draft.get("Status", "DRAFT") not in ("DRAFT", "SUBMITTED", "AUTHORISED"):
                errors.append("A bill is created DRAFT, SUBMITTED or AUTHORISED")
            return errors
        number = draft.get("PurchaseOrderNumber")
        if not isinstance(number, str) or not number:
            return ["This fake needs a PurchaseOrderNumber"]
        taken = any(po["PurchaseOrderNumber"] == number for po in self.documents["PurchaseOrders"].values())
        return ["Order number must be unique"] if taken else []

    def _store(self, collection: str, draft: dict, *, unitdp: str | None, by_app: bool) -> dict:
        self._next += 1
        ident = f"00000000-0000-4000-8000-{self._next:012x}"
        contact_id = draft["Contact"]["ContactID"].lower()
        amount_types = draft.get("LineAmountTypes", "Exclusive")
        if collection == "Invoices":
            own = {"Type": draft["Type"], "InvoiceNumber": draft.get("InvoiceNumber", "")}
        else:
            own = {"PurchaseOrderNumber": draft["PurchaseOrderNumber"], "Reference": draft.get("Reference", "")}
        document = {
            ID[collection]: ident, **own, "Contact": {"ContactID": contact_id, "Name": self.contacts[contact_id]},
            "DateString": TODAY, "Date": TODAY_MS, "Status": draft.get("Status", "DRAFT"),
            "LineAmountTypes": amount_types, "CurrencyCode": draft["CurrencyCode"], "UpdatedDateUTC": NOW_MS,
            "LineItems": self._priced(draft["LineItems"], draft["CurrencyCode"], amount_types, unitdp),
        }  # fmt: skip
        self._total(document)
        self.documents[collection][ident] = document
        if by_app:
            self.by_app.add(ident)
        return document

    def _priced(self, items: list[dict], currency: str, amount_types: str, unitdp: str | None) -> list[dict]:
        minor = _minor(currency)
        priced = []
        for item in items:
            unit = Decimal(item["UnitAmount"])
            unit = unit.quantize(Decimal("0.0001")) if unitdp == "4" else unit.quantize(Decimal("0.01"), ROUND_HALF_UP)
            quantity = Decimal(item["Quantity"]).quantize(Decimal("0.0001"))
            amount = (quantity * unit).quantize(minor, rounding=self.rounding)
            self._next += 1
            priced.append({"LineItemID": f"00000000-0000-4000-a000-{self._next:012x}", "ItemCode": item["ItemCode"],
                           "Description": item.get("Description", item["ItemCode"]), "Quantity": quantity,
                           "UnitAmount": unit, "TaxType": "INPUT", "AccountCode": "300", "LineAmount": amount,
                           "TaxAmount": self._line_tax(amount, amount_types, minor)})  # fmt: skip
        return priced

    def _line_tax(self, amount: Decimal, amount_types: str, minor: Decimal) -> Decimal:
        if amount_types == "NoTax":
            return Decimal(0).quantize(minor)
        if amount_types == "Inclusive":
            return (amount - amount / (1 + self.tax_rate)).quantize(minor, rounding=ROUND_HALF_UP)
        return (amount * self.tax_rate).quantize(minor, rounding=ROUND_HALF_UP)

    def _total(self, document: dict) -> None:
        lines = document["LineItems"]
        tax = sum((line["TaxAmount"] for line in lines), Decimal("0"))
        amounts = sum((line["LineAmount"] for line in lines), Decimal("0"))
        net = amounts - tax if document["LineAmountTypes"] == "Inclusive" else amounts
        document["SubTotal"], document["TotalTax"], document["Total"] = net, tax, net + tax

    def _delete_po(self, key: str, request):
        po = self.documents["PurchaseOrders"].get(key.lower())
        if po is None:
            return _not_found()
        change = self._incoming(request, "PurchaseOrders")
        errors = self._refusals()
        if change is None or change.get("Status") != "DELETED" or set(change) - {"PurchaseOrderID", "Status"}:
            errors.append("This fake plays one update: Status DELETED")
        if po["Status"] == "BILLED":
            errors.append("A billed purchase order cannot be deleted")
        if errors:
            return _error(400, "; ".join(errors))
        po["Status"] = "DELETED"
        return self._answer("PurchaseOrders", [po])

    # -- reads -----------------------------------------------------------------------------------------

    def _get(self, collection: str, key: str):
        store = self.documents[collection]
        if collection == "Invoices" or _GUID.fullmatch(key.lower()):
            found = [store[key.lower()]] if key.lower() in store else []
        else:
            found = [po for po in store.values() if po["PurchaseOrderNumber"] == key]
        return self._answer(collection, found) if found else _not_found()

    def _list(self, params):
        if "where" in params and params["where"] != BILLS_ONLY:
            return _error(400, 'This fake answers where Type=="ACCPAY" only')
        if params.get("pageSize", str(PAGE)) != str(PAGE):
            return _error(400, "This fake pages by 100")
        matching = [invoice for invoice in self.documents["Invoices"].values() if self._matches(invoice, params)]
        page = int(params.get("page", "1"))
        pagination = {"page": page, "pageSize": PAGE, "pageCount": max(1, -(-len(matching) // PAGE)),
                      "itemCount": len(matching)}  # fmt: skip
        return self._answer("Invoices", matching[(page - 1) * PAGE : page * PAGE], pagination)

    def _matches(self, invoice: dict, params) -> bool:
        if params.get("where") == BILLS_ONLY and invoice["Type"] != "ACCPAY":
            return False
        for name, value in (("Statuses", invoice["Status"]), ("ContactIDs", invoice["Contact"]["ContactID"]),
                            ("InvoiceNumbers", invoice["InvoiceNumber"])):  # fmt: skip
            if name in params and value.lower() not in _listed(params[name]):
                return False
        return params.get("createdByMyApp") != "true" or invoice["InvoiceID"] in self.by_app

    # -- the organisation, and an accountant working in Xero ---------------------------------------------

    def _sale(self) -> None:
        """A sales invoice (ACCREC) to a customer: Xero keeps sales and bills in one /Invoices collection."""
        draft = {"Type": "ACCREC", "Contact": {"ContactID": CUSTOMER}, "InvoiceNumber": "INV-0001",
                 "Status": "AUTHORISED", "CurrencyCode": "USD",
                 "LineItems": [{"ItemCode": "WIDGET-1", "Quantity": Decimal("1"), "UnitAmount": Decimal("99.00")}]}  # fmt: skip
        self._store("Invoices", draft, unitdp=None, by_app=False)

    @property
    def invoices(self) -> dict[str, dict]:
        return self.documents["Invoices"]

    @property
    def purchase_orders(self) -> dict[str, dict]:
        return self.documents["PurchaseOrders"]

    def bills(self) -> list[dict]:
        return [invoice for invoice in self.invoices.values() if invoice["Type"] == "ACCPAY"]

    def bill(self, invoice_id: str) -> dict:
        return self.invoices[invoice_id]

    def hand_entry(
        self, contact_id: str, number: str, net_minor: int, *, status: str = "AUTHORISED", by_app: bool = False
    ) -> str:
        """A bill typed in Xero's own screens (`by_app=True`: one this app wrote, placed by the test as it is)."""
        draft = {"Type": "ACCPAY", "Contact": {"ContactID": contact_id}, "InvoiceNumber": number, "Status": status,
                 "CurrencyCode": "USD", "LineItems": [{"ItemCode": "WIDGET-1", "Quantity": Decimal("1"),
                                                       "UnitAmount": from_minor(net_minor, "USD")}]}  # fmt: skip
        return self._store("Invoices", draft, unitdp="4", by_app=by_app)["InvoiceID"]

    def loose_entry(self, po_number: str, net_minor: int) -> str:
        """A bill typed in Xero for a PO's supplier; Xero bills carry no PO, so nothing ties it to `po_number`."""
        del po_number
        return self.hand_entry(CONTACT_A, f"HAND-{self._next + 1}", net_minor)

    def void(self, invoice_id: str) -> None:
        """What Xero's screens allow: a draft or submitted bill is deleted, an approved one is voided."""
        bill = self.bill(invoice_id)
        self._previous[invoice_id] = bill["Status"]
        bill["Status"] = "DELETED" if bill["Status"] in ("DRAFT", "SUBMITTED") else "VOIDED"

    def repost(self, invoice_id: str) -> None:
        """Test-only: Xero cannot undo a void; the fake puts the bill back as it was."""
        self.bill(invoice_id)["Status"] = self._previous.pop(invoice_id)

    def edit_net(self, invoice_id: str, net_minor: int) -> None:
        bill = self.bill(invoice_id)
        first, others = bill["LineItems"][0], bill["LineItems"][1:]
        amount = from_minor(net_minor, bill["CurrencyCode"]) - sum((line["LineAmount"] for line in others), Decimal(0))
        first.update(Quantity=Decimal("1.0000"), UnitAmount=amount, LineAmount=amount)
        first["TaxAmount"] = self._line_tax(amount, bill["LineAmountTypes"], _minor(bill["CurrencyCode"]))
        self._total(bill)

    def edit_tax(self, invoice_id: str, tax_minor: int) -> None:
        """TaxAmount "can be overriden if the calculated TaxAmount is not correct" (spec, LineItem.TaxAmount)."""
        bill = self.bill(invoice_id)
        others = sum((line["TaxAmount"] for line in bill["LineItems"][1:]), Decimal(0))
        bill["LineItems"][0]["TaxAmount"] = from_minor(tax_minor, bill["CurrencyCode"]) - others
        self._total(bill)

    def make_inclusive(self, invoice_id: str) -> None:
        """Someone switches the bill to tax-inclusive line amounts: the lines stay, the net drops by the tax."""
        bill = self.bill(invoice_id)
        bill["LineAmountTypes"] = "Inclusive"
        for line in bill["LineItems"]:
            line["TaxAmount"] = self._line_tax(line["LineAmount"], "Inclusive", _minor(bill["CurrencyCode"]))
        self._total(bill)

    def hand_po(self, contact_id: str, number: str, net_minor: int) -> str:
        """A purchase order typed in Xero's own screens: no Reference, so no origin stamped on it."""
        draft = {"Contact": {"ContactID": contact_id}, "PurchaseOrderNumber": number, "CurrencyCode": "USD",
                 "LineItems": [{"ItemCode": "WIDGET-1", "Quantity": Decimal("1"),
                                "UnitAmount": from_minor(net_minor, "USD")}]}  # fmt: skip
        return self._store("PurchaseOrders", draft, unitdp=None, by_app=False)["PurchaseOrderID"]

    def mark_billed(self, po_number: str) -> None:
        next(po for po in self.purchase_orders.values() if po["PurchaseOrderNumber"] == po_number)["Status"] = "BILLED"

    def count(self, kind: str, natural_key: str) -> int:
        """Documents Xero holds under a natural key, in any status: what the ledger has, not what anyone believes."""
        contact, _, number = natural_key.partition("|")
        if kind == "CREATE_DRAFT_PO":
            pool, field = self.purchase_orders.values(), "PurchaseOrderNumber"
        else:
            pool, field = self.bills(), "InvoiceNumber"
        return sum(1 for doc in pool if doc[field] == number and doc["Contact"]["ContactID"] == contact.lower())


class XeroKit:
    """The contract kit: the connector over a fake Xero, with the network and the accountant played."""

    name = "xero"

    def __init__(self, **server_options: object) -> None:
        self.server = FakeXero(**server_options)
        self.transport = FaultyTransport(self.server)
        self.sleeps: list[float] = []
        self.erp: XeroConnector | None = None

    def make_erp(self, db: Path | str, **options: object) -> XeroConnector:
        defaults = {"master": MASTER, "tenant_id": TENANT, "min_recovery_age_seconds": 60.0,
                    "retry": RetryPolicy(sleep=self.sleeps.append)}  # fmt: skip
        self.erp = XeroConnector(transport=self.transport, state=db, **{**defaults, **options})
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
        intent = None if self.erp is None else self.erp.state.intent(origin_ref)
        return 0 if intent is None else self.server.count(intent.doc_kind, intent.natural_key)

    def void(self, external_id: str) -> None:
        self.server.void(external_id)

    def repost(self, external_id: str) -> None:
        self.server.repost(external_id)

    def edit_amount(self, external_id: str, amount_minor: int) -> None:
        self.server.edit_net(external_id, amount_minor)

    def move_to_po(self, external_id: str, po_number: str) -> None:
        raise AssertionError(f"Xero bills carry no purchase-order field: {external_id} cannot move to {po_number}")

    def loose_entry(self, po_number: str, amount_minor: int) -> str:
        return self.server.loose_entry(po_number, amount_minor)
