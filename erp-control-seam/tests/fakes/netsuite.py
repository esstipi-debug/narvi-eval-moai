"""A fake NetSuite: the REST record API and SuiteQL, as the connector's documented assumptions describe them.

Documented (docs.oracle.com, 2026-11-19) and played as written: `eid:` lookups, 204 + `Location`
on create, 204 on delete, record transformation, SuiteQL with `Prefer: transient` and offset paging,
the `o:errorDetails` error body, and 429 for the concurrency limit with no `Retry-After`.
Assumed, the same way the connector assumes it: the vendor bill's field names, a duplicate external
ID refused with a plain 400, and line amounts and tax computed per line.
"""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from erp_control_seam.adapters.live.base import MasterData, RetryPolicy
from erp_control_seam.adapters.live.jsonwire import dumps_exact, loads_exact
from erp_control_seam.adapters.live.netsuite import LIST_BILLS_QUERY, SUITEQL, NetSuiteConnector
from erp_control_seam.adapters.live.origin import encode_origin
from erp_control_seam.adapters.live.transport import HttpRequest, HttpResponse
from erp_control_seam.adapters.money import from_minor
from erp_control_seam.wire import SignedLedgerCommand

from fakes.http import FaultyTransport

HOST = "https://123456.suitetalk.api.netsuite.com"
_CREATE = re.compile(r"/services/rest/record/v1/purchaseOrder")
_TRANSFORM = re.compile(r"/services/rest/record/v1/purchaseOrder/(?P<po>\d+)/!transform/vendorBill")
_RECORD = re.compile(r"/services/rest/record/v1/(?P<type>purchaseOrder|vendorBill)/(?P<key>eid:[A-Za-z0-9_-]+|\d+)")
_EXTERNAL_ID = re.compile(r"[A-Za-z0-9_-]+")
CENT = Decimal("0.01")

MASTER = MasterData(
    vendors={"76.111.111-1": "501", "76.222.222-2": "502"},
    items={"SKU-1": "901", "SKU-2": "902"},
    currencies={"USD": "1"},
)


def _error(status: int, code: str, detail: str, headers: dict | None = None) -> HttpResponse:
    body = {"type": "https://www.rfc-editor.org/rfc/rfc9110.html", "title": detail, "status": status,
            "o:errorDetails": [{"detail": detail, "o:errorCode": code}]}  # fmt: skip
    return HttpResponse(status, {"Content-Type": "application/vnd.oracle.resource+json", **(headers or {})},
                        dumps_exact(body))  # fmt: skip


class FakeNetSuite:
    def __init__(
        self,
        *,
        tax_rate: Decimal = Decimal("0"),
        rounding: str = ROUND_HALF_UP,
        unique_external_ids: bool = True,
        honours_approval_status: bool = True,
        page_size: int = 1000,
    ) -> None:
        self.records: dict[str, dict[str, dict]] = {"purchaseOrder": {}, "vendorBill": {}}
        self.tax_rate, self.rounding = tax_rate, rounding
        self.unique_external_ids = unique_external_ids
        self.honours_approval_status = honours_approval_status
        self.page_size = page_size
        self.refuse_next_write = False
        self.reject_auth = self.reject_auth_writes = self.rate_limited = self.rate_limited_writes = 0
        self.server_errors = 0
        self.retry_after: str | None = None
        self.omit_location = self.garble_next_read = self.plain_text_refusal = False
        self._next_id = 1000

    # -- HTTP ------------------------------------------------------------------------------------------

    def is_write(self, request: HttpRequest) -> bool:
        return request.method != "GET" and request.path != SUITEQL

    def handle(self, request: HttpRequest) -> HttpResponse:
        if self.reject_auth or (self.reject_auth_writes and self.is_write(request)):
            if self.reject_auth:
                self.reject_auth -= 1
            else:
                self.reject_auth_writes -= 1
            return _error(401, "INVALID_LOGIN", "Invalid login attempt.")
        if self.garble_next_read and not self.is_write(request):
            self.garble_next_read = False
            return HttpResponse(200, {"Content-Type": "application/json"}, "<html>maintenance</html>")
        if self.plain_text_refusal and self.is_write(request):
            self.plain_text_refusal = False
            return HttpResponse(400, {"Content-Type": "text/plain"}, "Bad Request")
        limited_write = self.rate_limited_writes and self.is_write(request)
        if self.rate_limited or limited_write:
            if self.rate_limited:
                self.rate_limited -= 1
            else:
                self.rate_limited_writes -= 1
            extra = {"Retry-After": self.retry_after} if self.retry_after else {}
            return _error(429, "CONCURRENCY_LIMIT_EXCEEDED", "Concurrent request limit exceeded. Request blocked.", extra)
        if self.is_write(request) and self.server_errors:
            self.server_errors -= 1
            return _error(500, "UNEXPECTED_ERROR", "An unexpected error occurred.")
        if self.is_write(request) and self.refuse_next_write:
            self.refuse_next_write = False
            return _error(400, "USER_ERROR", "Invalid field value.")
        return self._route(request)

    def _route(self, request: HttpRequest) -> HttpResponse:
        path = request.path
        if request.method == "POST" and path == SUITEQL:
            return self._suiteql(request)
        if request.method == "POST" and _CREATE.fullmatch(path):
            return self._create("purchaseOrder", loads_exact(request.body or "{}"), created_from=None)
        if request.method == "POST" and (match := _TRANSFORM.fullmatch(path)):
            return self._transform(match["po"], loads_exact(request.body or "{}"))
        if (match := _RECORD.fullmatch(path)) and request.method in ("GET", "DELETE"):
            record = self._find(match["type"], match["key"])
            if record is None:
                return _error(404, "NONEXISTENT_ID", "The record instance does not exist.")
            if request.method == "GET":
                return HttpResponse(200, {"Content-Type": "application/vnd.oracle.resource+json"}, dumps_exact(record))
            return self._delete(match["type"], record)
        return _error(404, "INVALID_URL", f"No route for {request.method} {path}.")

    def _find(self, record_type: str, key: str) -> dict | None:
        if key.startswith("eid:"):
            return next((r for r in self.records[record_type].values() if r.get("externalId") == key[4:]), None)
        return self.records[record_type].get(key)

    def _lines(self, items: list[dict]) -> tuple[list[dict], Decimal, Decimal]:
        lines, net, tax = [], Decimal("0"), Decimal("0")
        for number, item in enumerate(items, start=1):
            amount = (Decimal(item["quantity"]) * Decimal(item["rate"])).quantize(CENT, rounding=self.rounding)
            line_tax = (amount * self.tax_rate).quantize(CENT, rounding=ROUND_HALF_UP)
            lines.append({**item, "line": number, "amount": amount, "taxAmount": line_tax})
            net, tax = net + amount, tax + line_tax
        return lines, net, tax

    def _create(self, record_type: str, body: dict, *, created_from: dict | None) -> HttpResponse:
        external = body.get("externalId")
        if external is not None and not _EXTERNAL_ID.fullmatch(str(external)):
            return _error(400, "INVALID_FLD_VALUE", "Invalid external ID.")
        if external is not None and self.unique_external_ids and self._find(record_type, f"eid:{external}"):
            return _error(400, "USER_ERROR", "A record with this external ID already exists.")
        lines, net, tax = self._lines(body.get("item", {}).get("items", []))
        approval = body.get("approvalStatus", {}).get("id", "2")
        if record_type == "vendorBill" and not self.honours_approval_status:
            approval = "2"  # records made through web services are not routed for approval
        self._next_id += 1
        record = {
            **{key: value for key, value in body.items() if key != "item"},
            "id": str(self._next_id),
            "approvalStatus": {"id": approval},
            "status": {"id": "pendingApproval" if approval == "1" else "open"},
            "item": {"items": lines},
            "taxTotal": tax,
            "total": net + tax,
            **({"createdFrom": created_from} if created_from else {}),
        }
        self.records[record_type][record["id"]] = record
        location = f"{HOST}/services/rest/record/v1/{record_type}/{record['id']}"
        return HttpResponse(204, {} if self.omit_location else {"Location": location})

    def _transform(self, po_id: str, body: dict) -> HttpResponse:
        po = self.records["purchaseOrder"].get(po_id)
        if po is None:
            return _error(404, "NONEXISTENT_ID", "The record instance does not exist.")
        bill = {"entity": po["entity"], "currency": po["currency"], **body}
        return self._create("vendorBill", bill, created_from={"id": po_id})

    def _delete(self, record_type: str, record: dict) -> HttpResponse:
        dependents = [b for b in self.records["vendorBill"].values() if b.get("createdFrom", {}).get("id") == record["id"]]
        if record_type == "purchaseOrder" and dependents:
            return _error(400, "THIS_RECORD_CANNOT_BE_DELETED", "This record has dependent records.")
        del self.records[record_type][record["id"]]
        return HttpResponse(204)

    def _suiteql(self, request: HttpRequest) -> HttpResponse:
        if request.headers.get("Prefer") != "transient":
            return _error(400, "INVALID_HEADER", "The Prefer: transient header is required.")
        if loads_exact(request.body or "{}").get("q") != LIST_BILLS_QUERY:
            return _error(400, "INVALID_PARAMETER", "This fake answers one query only.")
        offset, limit = int(request.params.get("offset", "0")), min(int(request.params.get("limit", "1000")), self.page_size)
        ids = sorted(self.records["vendorBill"], key=lambda key: (len(key), key))
        page = ids[offset : offset + limit]
        body = {"links": [], "count": len(page), "hasMore": offset + len(page) < len(ids), "offset": offset,
                "totalResults": len(ids), "items": [{"id": bill_id} for bill_id in page]}  # fmt: skip
        return HttpResponse(200, {"Content-Type": "application/json"}, dumps_exact(body))

    # -- an accountant working in NetSuite ---------------------------------------------------------------

    def bill(self, bill_id: str) -> dict:
        return self.records["vendorBill"][bill_id]

    def _retotal(self, bill: dict) -> None:
        net = sum((line["amount"] for line in bill["item"]["items"]), Decimal("0"))
        bill["total"] = net + bill["taxTotal"]

    def void(self, bill_id: str) -> None:
        self.bill(bill_id)["status"] = {"id": "voided"}

    def repost(self, bill_id: str) -> None:
        self.bill(bill_id)["status"] = {"id": "open"}

    def edit_net(self, bill_id: str, net_minor: int) -> None:
        bill = self.bill(bill_id)
        others = sum((line["amount"] for line in bill["item"]["items"][1:]), Decimal("0"))
        bill["item"]["items"][0]["amount"] = from_minor(net_minor, "USD") - others
        self._retotal(bill)

    def edit_tax(self, bill_id: str, tax_minor: int) -> None:
        bill = self.bill(bill_id)
        bill["taxTotal"] = from_minor(tax_minor, "USD")
        self._retotal(bill)

    def approve(self, bill_id: str) -> None:
        self.bill(bill_id)["approvalStatus"] = {"id": "2"}
        self.bill(bill_id)["status"] = {"id": "open"}

    def move_to_po(self, bill_id: str, po_number: str) -> None:
        po = next(r for r in self.records["purchaseOrder"].values() if r.get("tranId") == po_number)
        self.bill(bill_id)["createdFrom"] = {"id": po["id"]}

    def loose_entry(self, po_number: str, net_minor: int) -> str:
        """A bill an accountant makes from the PO in NetSuite's own screens: no external ID."""
        po = next(r for r in self.records["purchaseOrder"].values() if r.get("tranId") == po_number)
        body = {"tranId": f"HAND-{self._next_id + 1}", "approvalStatus": {"id": "2"},
                "item": {"items": [{"item": {"id": "901"}, "quantity": Decimal("1"),
                                    "rate": from_minor(net_minor, "USD")}]}}  # fmt: skip
        location = self._transform(po["id"], body).header("Location") or ""
        return location.rsplit("/", 1)[-1]

    def bill_without_po(self, net_minor: int) -> str:
        """A bill typed in NetSuite with no purchase order behind it."""
        body = {"tranId": f"HAND-{self._next_id + 1}", "entity": {"id": "501"}, "currency": {"id": "1"},
                "approvalStatus": {"id": "2"},
                "item": {"items": [{"item": {"id": "901"}, "quantity": Decimal("1"),
                                    "rate": from_minor(net_minor, "USD")}]}}  # fmt: skip
        location = self._create("vendorBill", body, created_from=None).header("Location") or ""
        return location.rsplit("/", 1)[-1]

    def count_external_id(self, external: str) -> int:
        return sum(1 for records in self.records.values() for r in records.values() if r.get("externalId") == external)


class NetSuiteKit:
    """The contract kit: the connector over a fake NetSuite, with the network and the accountant played."""

    name = "netsuite"

    def __init__(self, **server_options: object) -> None:
        self.server = FakeNetSuite(**server_options)
        self.transport = FaultyTransport(self.server)
        self.sleeps: list[float] = []
        self.erp: NetSuiteConnector | None = None

    def make_erp(self, db: Path | str, **options: object) -> NetSuiteConnector:
        defaults = {"master": MASTER, "min_recovery_age_seconds": 60.0, "retry": RetryPolicy(sleep=self.sleeps.append)}
        self.erp = NetSuiteConnector(transport=self.transport, state=db, **{**defaults, **options})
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
        return self.server.count_external_id(encode_origin(origin_ref))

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
