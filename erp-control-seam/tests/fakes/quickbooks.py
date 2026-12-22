"""A fake QuickBooks Online: the Accounting API v3 as the connector's sources and assumptions describe it.

Documented (developer.intuit.com and the official SDKs, read 2026-11-19) and played as written:
`/v3/company/<realm>/<entity>` paths, create, read, `?operation=delete` with Id and SyncToken
answered `{"PurchaseOrder": {"status": "Deleted"}}`, `GET .../query?query=` answered with a
`QueryResponse` page (startPosition, maxResults, at most 1000 rows, `{}` when empty), a repeated
`requestid` answered with the first answer (or, switched on, with error 600), the Fault body, 610 for
an object that is not there, 5010 for a stale SyncToken, 6140 for a DocNumber that type already uses
in the company, 6070 for an Amount that is not Qty x UnitPrice, 2050 for a DocNumber over 21
characters, 2130 for a malformed request id, 429 with no Retry-After, TotalAmt with the tax in it,
and GlobalTaxCalculation required of a non-US company.
Assumed, the same way the connector assumes it: 6070 compares with Qty x UnitPrice rounded half-up
to the cent (`amount_check="exact"` plays the stricter reading), a voided bill carries status Voided
with its amounts at zero, a PurchaseOrder takes the Bill's line shape, a PurchaseOrder a bill links
cannot be deleted (800), and a GlobalTaxCalculation sent to a US company is refused.
Codes the error list read does not have are the fake's own: 4000 for a query it cannot parse, 6000
for any other refusal.
"""

from __future__ import annotations

import copy
import re
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from erp_control_seam.adapters.live.base import BILL, LANDING_DIRECT, MasterData
from erp_control_seam.adapters.live.jsonwire import dumps_exact, loads_exact
from erp_control_seam.adapters.live.quickbooks import (
    ACCOUNT_LINE,
    ITEM_LINE,
    TAX_EXCLUDED,
    QuickBooksConnector,
    natural_key_parts,
    throttle_retry,
)
from erp_control_seam.adapters.live.transport import HttpRequest, HttpResponse
from erp_control_seam.adapters.money import from_minor
from erp_control_seam.wire import SignedLedgerCommand

from fakes.http import FaultyTransport

REALM = "4620816365291390"
TIME = "2026-11-19T09:00:00.000-08:00"
VENDOR_IDS, ITEM_IDS = frozenset({"56", "57"}), frozenset({"11", "12"})
MASTER = MasterData(vendors={"76.111.111-1": "56", "76.222.222-2": "57"}, items={"SKU-1": "11", "SKU-2": "12"})
CENT = Decimal("0.01")
RESOURCES = {"bill": "Bill", "purchaseorder": "PurchaseOrder", "query": None}
_PATH = re.compile(r"/v3/company/(?P<realm>[^/]+)/(?P<resource>[a-z]+)(?:/(?P<id>[^/]+))?")
_QUERY = re.compile(
    r"select \* from (?P<entity>Bill|PurchaseOrder)(?: where DocNumber = '(?P<number>[^'\\]*)')?"
    r" startPosition (?P<start>[1-9][0-9]*) maxResults (?P<size>[1-9][0-9]*)"
)
_REQUEST_ID = re.compile(r"[A-Za-z0-9-]{1,50}")
_HEADERS = {"Content-Type": "application/json", "intuit_tid": "1-6f0e9c-fake"}


def fault_response(status: int, kind: str, code: str, message: str) -> HttpResponse:
    error = {"Message": message, "Detail": f"{message} : {code}", "code": code, "element": ""}
    return HttpResponse(status, dict(_HEADERS), dumps_exact({"Fault": {"Error": [error], "type": kind}, "time": TIME}))


def entity_response(entity: str, record: dict) -> HttpResponse:
    return HttpResponse(200, dict(_HEADERS), dumps_exact({entity: record, "time": TIME}))


def _value(record: dict, name: str) -> object:
    reference = record.get(name)
    return reference.get("value") if isinstance(reference, dict) else None


def _order(record: dict) -> tuple[int, str]:
    return len(record["Id"]), record["Id"]


class FakeQuickBooks:
    def __init__(
        self,
        *,
        us_company: bool = True,
        tax_rate: Decimal = Decimal("0"),
        repeated_request_id: str = "replay",
        unique_doc_numbers: bool = True,
        amount_check: str = "half_up",
    ) -> None:
        self.realm = REALM
        self.us_company, self.tax_rate = us_company, tax_rate
        self.repeated_request_id, self.unique_doc_numbers, self.amount_check = (
            repeated_request_id,
            unique_doc_numbers,
            amount_check,
        )
        self.entities: dict[str, dict[str, dict]] = {"Bill": {}, "PurchaseOrder": {}}
        self.answers: dict[str, HttpResponse] = {}
        self.snapshots: dict[str, dict] = {}
        self.refuse_next_write = self.repeat_on_next_page = self.misreport_count = False
        self.edit_before_next_delete = False
        self.reject_auth = self.reject_auth_writes = self.rate_limited = self.rate_limited_writes = 0
        self.server_errors = self.query_lag = 0
        self.override_next_write: tuple[HttpResponse, bool] | None = None  # (answer, apply the write first)
        self.override_next_read: HttpResponse | None = None
        self._next_id = 100

    # -- HTTP ------------------------------------------------------------------------------------------

    def is_write(self, request: HttpRequest) -> bool:
        return request.method == "POST"

    def handle(self, request: HttpRequest) -> HttpResponse:
        early = self._infrastructure(request)
        if early is not None:
            return early
        return self._write(request) if self.is_write(request) else self._read(request)

    def _take(self, name: str) -> bool:
        """Spend one of a counted fault; False when none is left."""
        left = getattr(self, name)
        if left:
            setattr(self, name, left - 1)
        return bool(left)

    def _infrastructure(self, request: HttpRequest) -> HttpResponse | None:
        """What happens before the service processes anything: a rejected token, throttling, an outage."""
        write = self.is_write(request)
        if self._take("reject_auth") or (write and self._take("reject_auth_writes")):
            return fault_response(401, "AuthenticationFault", "3200", "message=AuthenticationFailed; statusCode=401")
        if self._take("rate_limited") or (write and self._take("rate_limited_writes")):
            return HttpResponse(429, {"Content-Type": "text/plain"}, "Too Many Requests")
        if write and self._take("server_errors"):
            return fault_response(500, "SystemFault", "10000", "An application error has occurred")
        return None

    def _route(self, request: HttpRequest) -> tuple[str | None, str | None] | HttpResponse:
        match = _PATH.fullmatch(request.path)
        if match is None or match["resource"] not in RESOURCES:
            return HttpResponse(404, {"Content-Type": "text/html"}, "<html>Not Found</html>")
        if match["realm"] != self.realm:
            return fault_response(403, "AuthorizationFault", "3100", "ApplicationAuthorizationFailed")
        return RESOURCES[match["resource"]], match["id"]

    def _write(self, request: HttpRequest) -> HttpResponse:
        route = self._route(request)
        if isinstance(route, HttpResponse):
            return route
        entity, entity_id = route
        if entity is None or entity_id is not None:
            return HttpResponse(404, {"Content-Type": "text/html"}, "<html>Not Found</html>")
        if self.override_next_write is not None:
            (answer, apply_first), self.override_next_write = self.override_next_write, None
            if apply_first:
                self._apply(entity, request)
            return answer
        request_id = request.params.get("requestid")
        if request_id is not None and not _REQUEST_ID.fullmatch(request_id):
            return fault_response(400, "ValidationFault", "2130", "Invalid Request Id Format")
        if request_id in self.answers:
            if self.repeated_request_id == "replay":
                return self.answers[request_id]
            return fault_response(400, "ValidationFault", "600", "Duplicate Request ID")
        answer = self._apply(entity, request)
        if request_id is not None:
            self.answers[request_id] = answer
        return answer

    def _apply(self, entity: str, request: HttpRequest) -> HttpResponse:
        body = loads_exact(request.body or "{}")
        if self.refuse_next_write:
            self.refuse_next_write = False
            return fault_response(400, "ValidationFault", "6000", "A business validation error has occurred")
        if request.params.get("operation") == "delete":
            return self._delete(entity, body)
        problem = self._header_problem(entity, body, request.params) or self._lines_problem(body.get("Line"))
        return problem if problem is not None else entity_response(entity, self._store(entity, body))

    def _header_problem(self, entity: str, body: dict, params: dict) -> HttpResponse | None:
        number = body.get("DocNumber")
        if not isinstance(number, str) or len(number) > 21:
            return fault_response(400, "ValidationFault", "2050", "Invalid String Length")
        taken = any(record.get("DocNumber") == number for record in self.entities[entity].values())
        if taken and self.unique_doc_numbers and params.get("include") != "allowduplicatedocnum":
            return fault_response(400, "ValidationFault", "6140", "Duplicate Document Number Error")
        if _value(body, "VendorRef") not in VENDOR_IDS:
            return fault_response(400, "ValidationFault", "6000", "Invalid vendor reference")
        if ("GlobalTaxCalculation" in body) == self.us_company:
            return fault_response(400, "ValidationFault", "6000", "GlobalTaxCalculation: required abroad, not applicable in the US")
        links = [link.get("TxnId") for link in body.get("LinkedTxn", []) if link.get("TxnType") == "PurchaseOrder"]
        if any(link not in self.entities["PurchaseOrder"] for link in links):
            return fault_response(400, "ValidationFault", "610", "Object Not Found")
        return None

    def _lines_problem(self, lines: object) -> HttpResponse | None:
        if not isinstance(lines, list) or not lines:
            return fault_response(400, "ValidationFault", "6000", "A transaction needs at least one line")
        for line in lines:
            detail = line.get(ITEM_LINE) if line.get("DetailType") == ITEM_LINE else None
            if not isinstance(detail, dict) or _value(detail, "ItemRef") not in ITEM_IDS:
                return fault_response(400, "ValidationFault", "6000", "Invalid line")
            product = Decimal(detail["Qty"]) * Decimal(detail["UnitPrice"])
            expected = product if self.amount_check == "exact" else product.quantize(CENT, rounding=ROUND_HALF_UP)
            if Decimal(line["Amount"]) != expected:
                return fault_response(400, "ValidationFault", "6070", "Amount is not equal to UnitPrice * Qty")
        return None

    def _store(self, entity: str, body: dict) -> dict:
        self._next_id += 1
        lines = [{**line, "Id": str(number), "LineNum": number} for number, line in enumerate(body["Line"], start=1)]
        net = sum((Decimal(line["Amount"]) for line in lines), Decimal("0"))
        taxed = not self.us_company and body.get("GlobalTaxCalculation") == TAX_EXCLUDED
        tax = (net * self.tax_rate).quantize(CENT, rounding=ROUND_HALF_UP) if taxed else Decimal("0")
        record = {key: value for key, value in body.items() if key != "Line"} | {
            "Id": str(self._next_id), "SyncToken": "0", "domain": "QBO", "sparse": False,
            "MetaData": {"CreateTime": TIME, "LastUpdatedTime": TIME}, "Line": lines, "TotalAmt": net + tax,
        }  # fmt: skip
        if not self.us_company:
            record["TxnTaxDetail"] = {"TotalTax": tax}
        if entity == "PurchaseOrder":
            record["POStatus"] = "Open"
        self.entities[entity][record["Id"]] = record
        return record

    def _delete(self, entity: str, body: dict) -> HttpResponse:
        record = self.entities[entity].get(str(body.get("Id")))
        if record is None:
            return fault_response(400, "ValidationFault", "610", "Object Not Found")
        if self.edit_before_next_delete:  # someone saves the draft in QuickBooks just before the delete arrives
            self.edit_before_next_delete = False
            self._touch(record)
        if body.get("SyncToken") != record["SyncToken"]:
            return fault_response(400, "ValidationFault", "5010", "Stale Object Error")
        if entity == "PurchaseOrder" and self._billed(record["Id"]):
            return fault_response(400, "ValidationFault", "800", "The object you are trying to delete is linked to others")
        del self.entities[entity][record["Id"]]
        return entity_response(entity, {"Id": record["Id"], "status": "Deleted", "domain": "QBO"})

    def _billed(self, po_id: str) -> bool:
        for bill in self.entities["Bill"].values():
            links = [*bill.get("LinkedTxn", []), *(link for line in bill["Line"] for link in line.get("LinkedTxn", []))]
            if any(link.get("TxnId") == po_id for link in links):
                return True
        return False

    def _read(self, request: HttpRequest) -> HttpResponse:
        if self.override_next_read is not None:
            answer, self.override_next_read = self.override_next_read, None
            return answer
        route = self._route(request)
        if isinstance(route, HttpResponse):
            return route
        entity, entity_id = route
        if entity is None:
            return self._query(request.params.get("query", ""))
        record = self.entities[entity].get(entity_id or "")
        return entity_response(entity, record) if record is not None else fault_response(400, "ValidationFault", "610", "Object Not Found")

    def _query(self, text: str) -> HttpResponse:
        match = _QUERY.fullmatch(text)
        if match is None or int(match["size"]) > 1000:
            return fault_response(400, "ValidationFault", "4000", "QueryParserError: Encountered an unexpected token")
        rows = self._visible(match["entity"], match["number"])
        start = int(match["start"])
        page = rows[start - 1 : start - 1 + int(match["size"])]
        if self.repeat_on_next_page and start > 1:
            self.repeat_on_next_page = False
            page = [rows[start - 2], *page]  # the page starts one row early: the row before shows twice
        reported = len(page) + (1 if self.misreport_count else 0)
        body = {match["entity"]: page, "startPosition": start, "maxResults": reported, "totalCount": len(rows)}
        return HttpResponse(200, dict(_HEADERS), dumps_exact({"QueryResponse": body if page else {}, "time": TIME}))

    def _visible(self, entity: str, number: str | None) -> list[dict]:
        rows = sorted(self.entities[entity].values(), key=_order)
        if self.query_lag:  # "timing issues": the newest document does not show in a query yet
            self.query_lag -= 1
            rows = rows[:-1]
        return [row for row in rows if number is None or row.get("DocNumber") == number]

    # -- an accountant working in QuickBooks ------------------------------------------------------------

    def bill(self, bill_id: str) -> dict:
        return self.entities["Bill"][bill_id]

    def purchase_order(self, po_number: str) -> dict:
        return next(po for po in self.entities["PurchaseOrder"].values() if po.get("DocNumber") == po_number)

    @staticmethod
    def _touch(record: dict) -> None:
        record["SyncToken"] = str(int(record["SyncToken"]) + 1)

    def edit_po(self, po_number: str) -> None:
        """Someone opens the draft in QuickBooks and saves it: its SyncToken moves on."""
        self._touch(self.purchase_order(po_number))

    def _retotal(self, bill: dict) -> None:
        lines = [line for line in bill["Line"] if line.get("DetailType") in (ITEM_LINE, ACCOUNT_LINE)]
        net = sum((Decimal(line["Amount"]) for line in lines), Decimal("0"))
        tax = Decimal((bill.get("TxnTaxDetail") or {}).get("TotalTax", 0))
        bill["TotalAmt"] = net if bill.get("GlobalTaxCalculation") == "TaxInclusive" else net + tax
        self._touch(bill)

    def void(self, bill_id: str, *, keep_status: bool = True) -> None:
        bill = self.bill(bill_id)
        self.snapshots[bill_id] = copy.deepcopy(bill)
        for line in bill["Line"]:
            line["Amount"] = Decimal("0")
        if "TxnTaxDetail" in bill:
            bill["TxnTaxDetail"] = {"TotalTax": Decimal("0")}
        if keep_status:
            bill["status"] = "Voided"
        self._retotal(bill)

    def repost(self, bill_id: str) -> None:
        restored = self.snapshots.pop(bill_id)
        self.entities["Bill"][bill_id] = restored
        self._touch(restored)

    def edit_net(self, bill_id: str, net_minor: int) -> None:
        bill = self.bill(bill_id)
        others = sum((Decimal(line["Amount"]) for line in bill["Line"][1:]), Decimal("0"))
        bill["Line"][0]["Amount"] = from_minor(net_minor, "USD") - others
        self._retotal(bill)

    def edit_tax(self, bill_id: str, tax_minor: int) -> None:
        bill = self.bill(bill_id)
        bill["TxnTaxDetail"] = {"TotalTax": from_minor(tax_minor, "USD")}
        self._retotal(bill)

    def move_to_po(self, bill_id: str, po_number: str) -> None:
        bill = self.bill(bill_id)
        bill["LinkedTxn"] = [{"TxnId": self.purchase_order(po_number)["Id"], "TxnType": "PurchaseOrder"}]
        self._touch(bill)

    def typed_bill(self, net_minor: int, *, vendor: str = "56", po_number: str | None = None, **fields: object) -> str:
        """A bill an accountant types in QuickBooks' own screens: one item line, no request id, no checks."""
        self._next_id += 1
        amount = from_minor(net_minor, "USD")
        line = {"Id": "1", "LineNum": 1, "DetailType": ITEM_LINE, "Amount": amount,
                ITEM_LINE: {"ItemRef": {"value": "11"}, "Qty": Decimal("1"), "UnitPrice": amount}}  # fmt: skip
        bill = {"Id": str(self._next_id), "SyncToken": "0", "domain": "QBO", "DocNumber": f"HAND-{self._next_id}",
                "VendorRef": {"value": vendor}, "CurrencyRef": {"value": "USD"}, "Line": [line], "TotalAmt": amount}  # fmt: skip
        if po_number is not None:
            bill["LinkedTxn"] = [{"TxnId": self.purchase_order(po_number)["Id"], "TxnType": "PurchaseOrder"}]
        bill |= fields
        self.entities["Bill"][bill["Id"]] = bill
        return bill["Id"]

    def loose_entry(self, po_number: str, net_minor: int) -> str:
        """A bill an accountant makes for the PO in QuickBooks: linked to it, under a number of its own."""
        return self.typed_bill(net_minor, vendor=str(_value(self.purchase_order(po_number), "VendorRef")),
                               po_number=po_number)  # fmt: skip

    def count_natural_key(self, entity: str, vendor: str, number: str) -> int:
        return sum(
            1 for record in self.entities[entity].values()
            if record.get("DocNumber") == number and _value(record, "VendorRef") == vendor
        )  # fmt: skip


class QuickBooksKit:
    """The contract kit: the connector over a fake QuickBooks Online, with the network and the accountant played."""

    name = "quickbooks"

    def __init__(self, **server_options: object) -> None:
        self.server = FakeQuickBooks(**server_options)
        self.transport = FaultyTransport(self.server)
        self.sleeps: list[float] = []
        self.erp: QuickBooksConnector | None = None

    def make_erp(self, db: Path | str, **options: object) -> QuickBooksConnector:
        defaults = {
            "realm_id": REALM,
            "global_tax_calculation": None if self.server.us_company else TAX_EXCLUDED,
            "master": MASTER,
            "min_recovery_age_seconds": 180.0,  # above the 120 s a QuickBooks request may run
            "retry": throttle_retry(sleep=self.sleeps.append),
            "landing": LANDING_DIRECT,  # a QuickBooks bill cannot wait for approval: it posts
        }
        self.erp = QuickBooksConnector(transport=self.transport, state=db, **{**defaults, **options})
        return self.erp

    @property
    def _erp(self) -> QuickBooksConnector:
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
        """What QuickBooks holds under the vendor and DocNumber the connector recorded for the origin."""
        intent = self._erp.state.intent(origin_ref)
        if intent is None:
            return 0
        vendor, number = natural_key_parts(intent.natural_key)
        return self.server.count_natural_key("Bill" if intent.doc_kind == BILL else "PurchaseOrder", vendor, number)

    def void(self, external_id: str) -> None:
        self.server.void(external_id)

    def repost(self, external_id: str) -> None:
        self.server.repost(external_id)

    def edit_amount(self, external_id: str, amount_minor: int) -> None:
        self.server.edit_net(external_id, amount_minor)

    def move_to_po(self, external_id: str, po_number: str) -> None:
        self.server.move_to_po(external_id, po_number)

    def loose_entry(self, po_number: str, amount_minor: int) -> str:
        return self.server.loose_entry(po_number, amount_minor)
