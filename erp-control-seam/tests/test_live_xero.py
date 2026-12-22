"""What is Xero's own: ACCPAY bills found again by contact and number, staging, tax, unitdp, 429, the tenant, deletes.

Everything runs against tests/fakes/xero.py through an injected transport: no network, no credentials. Tests that
need a command Xero would never get through the queue build it by hand; the connector checks no signature itself.
"""

from __future__ import annotations

import hashlib
from datetime import timedelta
from decimal import ROUND_HALF_EVEN, Decimal

import pytest

from erp_control_seam.adapters.live.base import LANDING_DIRECT, MasterData
from erp_control_seam.adapters.live.origin import encode_origin
from erp_control_seam.adapters.live.transport import HttpResponse
from erp_control_seam.adapters.live.xero import BILLS_ONLY, LIVE_STATUSES, XERO_CAPABILITIES
from erp_control_seam.adapters.port import LedgerOutcomeUnknown, LedgerReadError, ParityPolicy, WritebackExecutionError
from erp_control_seam.wire import (
    AuthorizationProof,
    CommandLine,
    LedgerOperation,
    SignedLedgerCommand,
    Taint,
    derive_risk_tier,
)

from fakes.xero import CONTACT_A, CONTACT_B, CUSTOMER, MASTER, TENANT, XeroKit
from ledger_flows import NOTHING, approved_bill, books, code, draft, recover
from stack import SUPPLIER_A, SUPPLIER_B, T0, close_stack, make_stack


@pytest.fixture()
def built():
    """A whole stack over a fake Xero; every stack built is closed at the end."""
    stacks = []

    def build(kit: XeroKit | None = None, **options: object):
        kit = kit or XeroKit()
        stack = make_stack(None, erp_factory=lambda db: kit.make_erp(db, **options))
        stacks.append(stack)
        return kit, stack

    yield build
    for stack in stacks:
        close_stack(stack)


@pytest.fixture()
def bare():
    """The connector alone over a fake Xero, for commands built by hand."""
    erps = []

    def build(kit: XeroKit | None = None, **options: object):
        kit = kit or XeroKit()
        erps.append(kit.make_erp(":memory:", **options))
        return kit, erps[-1]

    yield build
    for erp in erps:
        erp.close()


def command(
    kind: str = "bill",
    *,
    number: str = "INV-X1",
    po: str = "PO-X1",
    currency: str = "USD",
    price: int = 1000,
    tag: str = "one",
    supplier: str = SUPPLIER_A,
    origin: str | None = None,
) -> SignedLedgerCommand:
    operation = LedgerOperation.POST_VENDOR_BILL if kind == "bill" else LedgerOperation.CREATE_DRAFT_PO
    origin = origin or f"NARVI:{'bill' if kind == 'bill' else 'dpo'}-{hashlib.sha256(tag.encode()).hexdigest()[:20]}"
    proof = AuthorizationProof(
        mode="STANDING_CHARTER", charter_hash_sha256="0" * 64, principal_id="tests@empresa.cl", nonce="nonce-for-tests",
        issued_at_utc=T0, expires_at_utc=T0 + timedelta(minutes=5), reason_code="TEST",
    )  # fmt: skip
    return SignedLedgerCommand(
        idempotency_key=f"key-{origin[6:]}", erp_external_ref=origin, operation=operation, po_number=po,
        supplier_tax_id=supplier, doc_number=number if kind == "bill" else po, currency=currency,
        lines=(CommandLine(sku="SKU-1", uom_code="EA", qty_decimal="10", unit_price_minor=price),),
        risk_tier=derive_risk_tier(operation), source_taint=Taint.TRUSTED_CORE, computed_exposure_minor=0,
        content_hash_sha256="a" * 64, authorization=proof,
    )  # fmt: skip


def _bill_puts(kit: XeroKit):
    return [request for request in kit.transport.writes() if request.path.endswith("/Invoices")]


# -- what a bill is in Xero --------------------------------------------------------------------------------------


def test_a_bill_lands_as_an_accpay_draft_under_its_key_with_every_header(built) -> None:
    kit, s = built()
    command_, t_sign = approved_bill(s, "PO-X1")
    outcome = s["wb"].execute(command_, now_utc=t_sign)
    bill = kit.server.bill(outcome.external_id)
    assert (bill["Type"], bill["Status"], bill["InvoiceNumber"], bill["LineAmountTypes"]) == (
        "ACCPAY", "DRAFT", "INV-PO-X1", "Exclusive"
    )  # fmt: skip
    assert bill["Contact"]["ContactID"] == CONTACT_A and bill["LineItems"][0]["ItemCode"] == "WIDGET-1"
    (put,) = _bill_puts(kit)
    assert (put.method, put.params) == ("PUT", {"summarizeErrors": "true", "unitdp": "4"})
    assert put.headers["Idempotency-Key"] == encode_origin(command_.erp_external_ref)
    assert {request.headers["xero-tenant-id"] for request in kit.transport.sent} == {TENANT}
    (document,) = s["erp"].posted_bill_documents()
    assert (document["status"], document["po_number"], document["amount_minor"], document["supplier_tax_id"]) == (
        "STAGED", "PO-X1", 10_000, SUPPLIER_A
    )  # fmt: skip
    po = next(iter(kit.server.purchase_orders.values()))
    assert (po["PurchaseOrderNumber"], po["Status"], po["Reference"][:10]) == ("PO-X1", "DRAFT", "NARVI:dpo-")
    assert s["rec"].reconcile(now_utc=t_sign + timedelta(hours=1)) == []  # a staged bill counts as written


def test_a_direct_bill_is_authorised_its_tax_frozen_and_a_tax_edit_locks_the_po(built) -> None:
    kit, s = built(XeroKit(tax_rate=Decimal("0.10")), landing=LANDING_DIRECT)
    command_, t_sign = approved_bill(s, "PO-X2")
    outcome = s["wb"].execute(command_, now_utc=t_sign)
    assert kit.server.bill(outcome.external_id)["Status"] == "AUTHORISED"
    document = s["erp"].find_by_origin(command_.erp_external_ref)
    assert (document["status"], document["amount_minor"], document["tax_amount_minor"]) == ("POSTED", 10_000, 1_000)
    assert (document["gross_amount_minor"], document["tax_baseline_minor"]) == (11_000, 1_000)
    assert s["rec"].reconcile(now_utc=t_sign + timedelta(hours=1)) == [] and s["erp"].state.alerts() == []
    kit.server.edit_tax(outcome.external_id, 900)  # TaxAmount "can be overriden": someone does, after approval
    findings = s["rec"].reconcile(now_utc=t_sign + timedelta(hours=2))
    assert [(f.kind, f.subledger_minor, f.external_gl_minor, f.blocking) for f in findings] == [
        ("EXTERNAL_TAX_EDIT", 1_000, 900, True)
    ]
    assert s["sub"].is_po_locked("PO-X2")


@pytest.mark.parametrize(
    ("xero", "seam"),
    [("DRAFT", "STAGED"), ("SUBMITTED", "STAGED"), ("AUTHORISED", "POSTED"), ("PAID", "POSTED"),
     ("VOIDED", "VOIDED"), ("DELETED", "CANCELLED")],
)  # fmt: skip
def test_every_xero_bill_status_reads_as_one_seam_status(built, xero: str, seam: str) -> None:
    kit, s = built()
    command_, t_sign = approved_bill(s, "PO-X3")
    outcome = s["wb"].execute(command_, now_utc=t_sign)
    kit.server.bill(outcome.external_id)["Status"] = xero
    assert s["erp"].find_by_origin(command_.erp_external_ref)["status"] == seam
    listed = [document["external_id"] for document in s["erp"].posted_bill_documents()]
    assert (outcome.external_id in listed) is (seam in ("STAGED", "POSTED"))


def test_net_is_subtotal_so_a_bill_switched_to_inclusive_in_xero_reads_a_lower_net(built) -> None:
    kit, s = built(XeroKit(tax_rate=Decimal("0.10")))
    command_, t_sign = approved_bill(s, "PO-XI")
    outcome = s["wb"].execute(command_, now_utc=t_sign)
    kit.server.make_inclusive(outcome.external_id)  # 100.00 now includes its tax: net 90.91, tax 9.09
    document = s["erp"].find_by_origin(command_.erp_external_ref)
    assert (document["amount_minor"], document["tax_amount_minor"], document["gross_amount_minor"]) == (9_091, 909, 10_000)
    findings = s["rec"].reconcile(now_utc=t_sign + timedelta(hours=1))
    assert [(f.kind, f.subledger_minor, f.external_gl_minor) for f in findings] == [
        ("EXTERNAL_VOID_OR_EDIT", 10_000, 9_091)
    ]


@pytest.mark.parametrize(
    ("tolerance", "kind", "locked"),
    [(0, "EXTERNAL_VOID_OR_EDIT", True), (1, "ROUNDING_TOLERATED", False)],
    ids=["exact", "one-cent-allowed"],
)
def test_a_cent_of_rounding_is_reported_and_allowed_only_within_the_tolerance(
    built, tolerance: int, kind: str, locked: bool
) -> None:
    kit, s = built(XeroKit(rounding=ROUND_HALF_EVEN), parity=ParityPolicy(net_tolerance_minor=tolerance))
    command_, t_sign = approved_bill(s, "PO-X4", qty="0.5", price=1001, lines=(("SKU-1", "10", 1001),), received="0.5")
    s["wb"].execute(command_, now_utc=t_sign)  # 0.5 x 10.01 = 5.005: half-up 5.01 here, half-even 5.00 in Xero
    findings = s["rec"].reconcile(now_utc=t_sign + timedelta(hours=1))
    assert [(f.kind, f.subledger_minor, f.external_gl_minor, f.delta_minor) for f in findings] == [(kind, 501, 500, 1)]
    assert s["sub"].is_po_locked("PO-X4") is locked


def test_a_three_decimal_unit_price_reaches_a_bill_but_not_a_purchase_order(bare) -> None:
    kit, erp = bare()
    bill = command(currency="KWD", price=1234)
    erp.create_document(bill, fencing_token=1)
    assert erp.find_by_origin(bill.erp_external_ref)["amount_minor"] == 12_340  # 10 x 1.234 KWD, kept by unitdp=4
    refused = command("draft", currency="KWD", price=1234, tag="fine")
    assert code(lambda: erp.create_document(refused, fencing_token=1)) == "UNIT_PRICE_TOO_PRECISE"
    assert erp.state.intent(refused.erp_external_ref) is None and len(kit.server.purchase_orders) == 0
    erp.create_document(command("draft", currency="KWD", price=1230, tag="even"), fencing_token=1)  # 1.230 fits
    assert [po["SubTotal"] for po in kit.server.purchase_orders.values()] == [Decimal("12.300")]


# -- the natural key: contact | number -------------------------------------------------------------------------


def test_a_lost_answer_is_found_among_this_apps_bills_not_a_hand_typed_twin(built) -> None:
    kit, s = built()
    command_, t_sign = approved_bill(s, "PO-X5")
    kit.lose_next_response()
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(command_, now_utc=t_sign)
    (landed,) = [bill["InvoiceID"] for bill in kit.server.bills()]
    twin = kit.server.hand_entry(CONTACT_A, command_.doc_number, 10_000, status="DRAFT")  # typed in Xero meanwhile
    assert recover(s, t_sign) == {**NOTHING, "recovered_applied": 1}
    assert s["erp"].find_by_origin(command_.erp_external_ref)["external_id"] == landed != twin
    lookup = next(r for r in kit.transport.sent if r.method == "GET" and "InvoiceNumbers" in r.params)
    assert lookup.params == {"where": BILLS_ONLY, "ContactIDs": CONTACT_A, "InvoiceNumbers": "INV-PO-X5",
                             "createdByMyApp": "true", "page": "1", "unitdp": "4"}  # fmt: skip
    findings = s["rec"].reconcile(now_utc=t_sign + timedelta(hours=1))
    assert [(f.po_number, f.kind, f.reference) for f in findings] == [("PO-X5", "DUPLICATE_ORIGIN", twin)]


def test_a_bill_typed_in_xero_for_the_same_invoice_refuses_the_seams_before_anything_is_sent(built) -> None:
    kit, s = built()
    command_, t_sign = approved_bill(s, "PO-X6")
    twin = kit.server.hand_entry(CONTACT_A, command_.doc_number, 10_000)
    assert code(lambda: s["wb"].execute(command_, now_utc=t_sign)) == "DOC_NUMBER_TAKEN_IN_LEDGER"
    assert [bill["InvoiceID"] for bill in kit.server.bills()] == [twin]  # one bill for one supplier invoice
    lookup = next(r for r in kit.transport.sent if "InvoiceNumbers" in r.params and "createdByMyApp" not in r.params)
    assert lookup.params["ContactIDs"] == CONTACT_A  # every bill of the contact under the number, whoever typed it
    assert not any(r.method == "PUT" and r.path.endswith("/Invoices") for r in kit.transport.sent)


def test_a_lost_write_voided_in_xero_before_recovery_is_still_found_and_reported(built) -> None:
    kit, s = built()
    command_, t_sign = approved_bill(s, "PO-X7")
    kit.lose_next_response()
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(command_, now_utc=t_sign)
    (landed,) = [bill["InvoiceID"] for bill in kit.server.bills()]
    kit.void(landed)  # a draft: Xero deletes it
    assert recover(s, t_sign) == {**NOTHING, "recovered_applied": 1}  # it landed: it is never written again
    findings = s["rec"].reconcile(now_utc=t_sign + timedelta(hours=1))
    assert [(f.po_number, f.kind) for f in findings] == [("PO-X7", "EXTERNAL_VOID_OR_EDIT")]


def test_among_this_apps_bills_under_one_key_a_live_one_is_taken_before_a_deleted_one(bare) -> None:
    kit, erp = bare()
    command_ = command(tag="two")
    kit.stall_next_write()  # the intent is written down; nothing lands
    with pytest.raises(LedgerOutcomeUnknown):
        erp.create_document(command_, fencing_token=1)
    deleted = kit.server.hand_entry(CONTACT_A, "INV-X1", 10_000, status="DELETED", by_app=True)
    live = kit.server.hand_entry(CONTACT_A, "INV-X1", 10_000, status="DRAFT", by_app=True)
    assert deleted < live and erp.find_by_origin(command_.erp_external_ref)["external_id"] == live


def test_a_second_origin_under_a_live_bills_key_is_refused_not_written_twice(bare) -> None:
    kit, erp = bare()
    first = erp.create_document(command(tag="first"), fencing_token=1)
    second = command(tag="second")  # another origin, same contact and number
    assert code(lambda: erp.create_document(second, fencing_token=1)) == "DOC_NUMBER_TAKEN_IN_LEDGER"
    assert [bill["InvoiceID"] for bill in kit.server.bills()] == [first]
    assert [(alert, reference) for alert, reference, _ in erp.state.alerts()] == [("DOC_NUMBER_TAKEN_IN_LEDGER", first)]


def test_an_origin_without_an_intent_is_not_looked_for(bare) -> None:
    kit, erp = bare()
    kit.server.hand_entry(CONTACT_A, "INV-X1", 10_000, by_app=True)
    assert erp.find_by_origin(command().erp_external_ref) is None and kit.transport.sent == []
    assert kit.documents_for(command().erp_external_ref) == 0


@pytest.mark.parametrize("number", ["INV,1001", 'INV"1001', ""])
def test_an_invoice_number_xero_could_not_look_up_again_is_refused_before_anything_is_sent(bare, number: str) -> None:
    kit, erp = bare()
    refused = command(number=number)
    assert code(lambda: erp.create_document(refused, fencing_token=1)) == "DOC_NUMBER_NOT_QUERYABLE"
    assert kit.transport.sent == [] and erp.state.intent(refused.erp_external_ref) is None


def test_a_po_number_shaped_like_a_xero_id_is_refused_before_anything_is_sent(bare) -> None:
    kit, erp = bare()
    refused = command("draft", po="9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d")
    assert code(lambda: erp.create_document(refused, fencing_token=1)) == "PO_NUMBER_READS_AS_AN_ID"
    assert code(lambda: erp.create_document(command(origin="SAP:bill-1"), fencing_token=1)) == "ORIGIN_REF_NOT_ENCODABLE"
    assert kit.transport.sent == []


def test_a_draft_whose_answer_was_lost_is_found_by_its_po_number(bare) -> None:
    kit, erp = bare()
    lost = command("draft", po="PO-XL")
    kit.lose_next_response()
    with pytest.raises(LedgerOutcomeUnknown):
        erp.create_document(lost, fencing_token=1)
    document = erp.find_by_origin(lost.erp_external_ref)
    assert (document["status"], document["po_number"], document["amount_minor"]) == ("DRAFT", "PO-XL", 10_000)
    assert erp.state.erp_po_id_of("PO-XL") == document["external_id"]
    assert kit.transport.sent[-1].path.endswith("/PurchaseOrders/PO-XL")


def test_a_po_typed_in_xero_under_the_seams_number_is_refused_not_adopted(bare) -> None:
    kit, erp = bare()
    typed = kit.server.hand_po(CONTACT_A, "PO-XT", 10_000)  # same supplier, same number, no origin stamped on it
    seams = command("draft", po="PO-XT")
    assert code(lambda: erp.create_document(seams, fencing_token=1)) == "DOC_NUMBER_TAKEN_IN_LEDGER"
    assert erp.state.binding(seams.erp_external_ref) is None and erp.state.binding_of(typed) is None
    assert not any(r.method == "PUT" for r in kit.transport.sent)  # refused before Xero had to say it


def test_a_po_number_xero_holds_for_another_supplier_is_refused_not_adopted(bare) -> None:
    kit, erp = bare()
    erp.create_document(command("draft", po="PO-XS", supplier=SUPPLIER_B, tag="b"), fencing_token=1)
    taken = command("draft", po="PO-XS", tag="a")
    assert code(lambda: erp.create_document(taken, fencing_token=1)) == "DOC_NUMBER_TAKEN_IN_LEDGER"  # unique per org
    assert len(kit.server.purchase_orders) == 1 and erp.state.binding(taken.erp_external_ref) is None


# -- the Idempotency-Key ---------------------------------------------------------------------------------------


def test_a_late_copy_of_a_write_is_not_processed_twice_while_xero_keeps_its_key(bare) -> None:
    kit, erp = bare(XeroKit(keeps_idempotency_keys=True))
    late = command(tag="late")
    kit.stall_next_write()
    with pytest.raises(LedgerOutcomeUnknown):
        erp.create_document(late, fencing_token=1)
    written = erp.create_document(late, fencing_token=2)  # nothing had landed: the new attempt sends again
    kit.land_stalled_write()  # the copy still in flight arrives, with the same key
    assert kit.documents_for(late.erp_external_ref) == 1 and [b["InvoiceID"] for b in kit.server.bills()] == [written]


def test_a_key_xero_has_forgotten_lets_the_late_copy_land_and_it_is_listed_second(bare) -> None:
    kit, erp = bare()  # the fake forgets a key once answered: the shortest retention the spec allows
    late = command(tag="late")
    kit.stall_next_write()
    with pytest.raises(LedgerOutcomeUnknown):
        erp.create_document(late, fencing_token=1)
    written = erp.create_document(late, fencing_token=2)
    kit.land_stalled_write()
    listed = erp.posted_bill_documents()
    assert [(d["origin_ref"], d["external_id"] == written) for d in listed] == [
        (late.erp_external_ref, True),
        (late.erp_external_ref, False),  # what reconciliation reports as DUPLICATE_ORIGIN
    ]


# -- what Xero answers -------------------------------------------------------------------------------------------


def test_a_429_waits_what_retry_after_says_or_doubles_when_it_says_nothing(built) -> None:
    kit, s = built()
    first, t_first = approved_bill(s, "PO-X8")
    kit.server.rate_limited = 2
    s["wb"].execute(first, now_utc=t_first)
    kit.server.rate_limited, kit.server.retry_after = 1, "7"
    second, t_second = approved_bill(s, "PO-X9", minutes=10)
    s["wb"].execute(second, now_utc=t_second)
    assert kit.sleeps == [1.0, 2.0, 7.0]


def test_a_429_that_does_not_end_gives_the_reservation_back(built) -> None:
    kit, s = built()
    command_, t_sign = approved_bill(s, "PO-XA")
    kit.server.rate_limited_writes = 10
    assert code(lambda: s["wb"].execute(command_, now_utc=t_sign)) == "ERP_RATE_LIMITED"
    assert books(s, command_) == ("ABORTED", "CLEARED") and kit.sleeps == [1.0, 2.0, 4.0]
    assert kit.server.bills() == []


def _break_the_next_read(kit: XeroKit, fault: str) -> None:
    if fault == "auth":
        kit.server.reject_auth = 1
    elif fault == "unreachable":
        kit.transport.unreachable_next()
    else:
        kit.server.rate_limited = 10


@pytest.mark.parametrize(
    ("fault", "expected"),
    [("auth", "ERP_AUTH_REJECTED"), ("unreachable", "ERP_UNREACHABLE"), ("rate_limit", "ERP_RATE_LIMITED")],
)
def test_a_create_that_cannot_read_xero_first_sends_nothing_and_says_why(built, fault: str, expected: str) -> None:
    kit, s = built()
    command_, _ = approved_bill(s, "PO-XB")
    _break_the_next_read(kit, fault)
    assert code(lambda: s["erp"].create_document(command_, fencing_token=1)) == expected
    assert _bill_puts(kit) == [] and kit.server.bills() == []


def test_writes_that_never_left_were_refused_or_failed_in_xero(built) -> None:
    kit, s = built()
    command_, t_sign = approved_bill(s, "PO-XC")
    kit.transport.unreachable_next_write()
    assert code(lambda: s["wb"].execute(command_, now_utc=t_sign)) == "ERP_UNREACHABLE"
    assert books(s, command_) == ("ABORTED", "CLEARED")
    other, t_other = approved_bill(s, "PO-XD", minutes=10)
    kit.server.server_errors = 1
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(other, now_utc=t_other)
    assert books(s, other) == ("PENDING_POST", "APPLYING")


def test_a_refusal_carries_xeros_error_type_only_when_it_is_a_plain_token(bare) -> None:
    kit, erp = bare()
    kit.server.refuse_next_write = True
    with pytest.raises(WritebackExecutionError, match="400 ValidationException") as refusal:
        erp.create_document(command(), fencing_token=1)
    assert refusal.value.code == "ERP_REJECTED" and kit.server.bills() == []
    assert erp._error_code(HttpResponse(400, {}, '{"Type": "BAD\\nTYPE"}')) == ""
    assert erp._error_code(HttpResponse(400, {}, "Bad Request")) == ""


@pytest.mark.parametrize(
    "answer",
    ["<html>ok</html>", '{"Invoices": []}', '{"Invoices": [{"InvoiceID": "00000000-0000-0000-0000-000000000000"}]}',
     '{"Invoices": [{"InvoiceID": "../../Contacts"}]}',
     '{"Invoices": [{"InvoiceID": "4f1e", "ValidationErrors": [{"Message": "Invoice not saved"}]}]}'],
    ids=["not-json", "no-document", "zero-id", "unsafe-id", "validation-errors"],
)  # fmt: skip
def test_a_2xx_without_one_clean_id_is_an_unknown_outcome(bare, answer: str) -> None:
    kit, erp = bare()
    real = kit.server._create

    def landed_but_garbled(collection, request):
        real(collection, request)  # the bill is created; only the answer cannot be used
        return HttpResponse(200, {"Content-Type": "application/json"}, answer)

    kit.server._create = landed_but_garbled
    with pytest.raises(LedgerOutcomeUnknown):
        erp.create_document(command(), fencing_token=1)
    assert len(kit.server.bills()) == 1


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [("Status", "ARCHIVED", "status the connector does not know"), ("Type", "ACCREC", "is not a bill"),
     ("SubTotal", "100.00", "amounts unreadable"), ("CurrencyCode", None, "no CurrencyCode"),
     ("InvoiceID", "../x", "other than that one document")],
)  # fmt: skip
def test_a_bill_the_connector_cannot_read_exactly_stops_the_read(bare, field: str, value, match: str) -> None:
    kit, erp = bare()
    created = command()
    bill_id = erp.create_document(created, fencing_token=1)
    kit.server.bill(bill_id)[field] = value
    with pytest.raises(LedgerReadError, match=match):
        erp.find_by_origin(created.erp_external_ref)


def test_answers_that_are_not_the_documents_asked_for_are_failed_reads(bare) -> None:
    kit, erp = bare()
    created = command()
    bill_id = erp.create_document(created, fencing_token=1)
    other = kit.server.hand_entry(CONTACT_B, "OTHER-1", 500)
    kit.server._get = lambda collection, key: kit.server._answer(collection, [kit.server.bill(other)])
    with pytest.raises(LedgerReadError, match="other than that one document"):
        erp.find_by_origin(created.erp_external_ref)
    kit.server._get = lambda collection, key: HttpResponse(200, {}, '{"Invoices": "none"}')
    with pytest.raises(LedgerReadError, match="no list of Invoices"):
        erp.find_by_origin(created.erp_external_ref)
    kit.server._list = lambda params: HttpResponse(404, {}, "gone")
    with pytest.raises(LedgerReadError, match="answered 404"):
        erp.posted_bill_documents()
    kit.server.garble_next_read = True
    with pytest.raises(LedgerReadError, match="unreadable answer"):
        erp.find_by_origin(created.erp_external_ref)
    assert bill_id in kit.server.invoices


# -- listing -----------------------------------------------------------------------------------------------------


def test_bills_are_listed_a_hundred_a_page_until_a_short_page(bare) -> None:
    kit, erp = bare()
    for number in range(150):
        kit.server.hand_entry(CONTACT_B, f"H-{number}", 100)
    listed = erp.posted_bill_documents()
    assert len(listed) == 150 and {d["po_number"] for d in listed} == {"UNLINKED"}  # the sale (ACCREC) is not there
    pages = [r.params for r in kit.transport.sent if r.path.endswith("/Invoices")]
    every = [page["page"] for page in pages if "createdByMyApp" not in page]
    mine = [page["page"] for page in pages if page.get("createdByMyApp") == "true"]
    assert (every, mine) == (["1", "2"], ["1"])  # then this app's own bills, to know which can be its writes
    assert all((page["where"], page["Statuses"]) == (BILLS_ONLY, LIVE_STATUSES) for page in pages)


def test_paging_that_never_ends_is_cut_off(bare, monkeypatch) -> None:
    kit, erp = bare()
    monkeypatch.setattr("erp_control_seam.adapters.live.xero.MAX_PAGES", 2)
    for number in range(250):
        kit.server.hand_entry(CONTACT_B, f"H-{number}", 100)
    with pytest.raises(LedgerReadError, match="kept paging"):
        erp.posted_bill_documents()


def test_a_bill_listed_twice_while_paging_stops_the_listing(bare) -> None:
    kit, erp = bare()
    for number in range(100):
        kit.server.hand_entry(CONTACT_B, f"H-{number}", 100)
    real = kit.server._list
    kit.server._list = lambda params: real({**params, "page": "1" if params["page"] == "2" else params["page"]})
    with pytest.raises(LedgerReadError, match="listed one bill twice"):
        erp.posted_bill_documents()


def test_a_listed_id_that_could_steer_a_url_stops_the_listing(bare) -> None:
    kit, erp = bare()
    hand = kit.server.hand_entry(CONTACT_B, "H-1", 100)
    kit.server.bill(hand)["InvoiceID"] = "../Contacts"
    with pytest.raises(LedgerReadError, match="cannot go into a path"):
        erp.posted_bill_documents()


def test_a_bill_from_a_contact_the_master_data_does_not_know_is_listed_unattributed(bare) -> None:
    kit, erp = bare()
    stranger = kit.server.hand_entry(CUSTOMER, "S-1", 700)
    unnumbered = kit.server.hand_entry(CONTACT_A, "S-2", 300)
    kit.server.bill(unnumbered)["InvoiceNumber"] = None
    listed = {d["external_id"]: (d["supplier_tax_id"], d["origin_ref"]) for d in erp.posted_bill_documents()}
    assert listed == {stranger: (f"xero:contact:{CUSTOMER}", None), unnumbered: (SUPPLIER_A, None)}


# -- the tenant and the master data ------------------------------------------------------------------------------


def test_the_tenant_id_is_required_and_sent_and_contact_ids_ignore_letter_case(bare) -> None:
    with pytest.raises(ValueError, match="tenant_id"):
        XeroKit().make_erp(":memory:", tenant_id="not a tenant")
    with pytest.raises(ValueError, match="letter case"):
        XeroKit().make_erp(":memory:", master=MasterData(vendors={"A": CONTACT_A, "B": CONTACT_A.upper()}, items={}))
    kit, erp = bare(tenant_id="7c1d0b2a-0000-4000-8000-000000000999")  # an organisation this token cannot see
    assert code(lambda: erp.create_document(command(), fencing_token=1)) == "ERP_AUTH_REJECTED"  # 403 on the look-up
    upper = MasterData(vendors={SUPPLIER_A: CONTACT_A.upper()}, items=dict(MASTER.items))
    kit, erp = bare(master=upper)
    erp.create_document(command(), fencing_token=1)
    assert [d["supplier_tax_id"] for d in erp.posted_bill_documents()] == [SUPPLIER_A]


def test_nothing_is_written_without_master_data(built) -> None:
    kit, s = built(master=MasterData(vendors={}, items=dict(MASTER.items)))
    assert code(lambda: s["wb"].execute(draft(s, "PO-XM"), now_utc=T0)) == "MASTER_DATA_UNMAPPED"
    assert kit.transport.writes() == []


def test_the_capabilities_say_what_xero_does_not_guarantee() -> None:
    caps = XERO_CAPABILITIES
    assert (caps.supports_unique_origin_key, caps.supports_retry_idempotency_key, caps.supports_native_po_link) == (
        False, True, False
    )  # fmt: skip
    assert {"NO_UNIQUE_ORIGIN_KEY", "NO_NATIVE_PO_LINK", "NO_VERSION_CHECK_ON_DELETE",
            "IDEMPOTENCY_KEY_RETENTION_UNKNOWN"} <= set(caps.gap_codes())  # fmt: skip


# -- draft purchase orders ---------------------------------------------------------------------------------------


def test_a_draft_deleted_in_xero_already_is_cancelled_without_a_second_delete(built) -> None:
    kit, s = built()
    command_ = draft(s, "PO-XE")
    outcome = s["wb"].execute(command_, now_utc=T0)
    kit.server.purchase_orders[outcome.external_id]["Status"] = "DELETED"
    assert s["erp"].find_by_origin(command_.erp_external_ref)["status"] == "CANCELLED"
    writes = len(kit.transport.writes())
    assert s["wb"].rollback_draft(command_.idempotency_key, reason="BORRADA_EN_XERO", now_utc=T0) == outcome.external_id
    assert s["sub"].get_po_status("PO-XE") == "CANCELLED" and len(kit.transport.writes()) == writes


@pytest.mark.parametrize("status", ["AUTHORISED", "BILLED"])
def test_a_purchase_order_approved_or_billed_in_xero_is_not_deleted(built, status: str) -> None:
    kit, s = built()
    command_ = draft(s, "PO-XF")
    outcome = s["wb"].execute(command_, now_utc=T0)
    kit.server.purchase_orders[outcome.external_id]["Status"] = status
    rollback = lambda: s["wb"].rollback_draft(command_.idempotency_key, reason="PEDIDO_DUPLICADO", now_utc=T0)
    assert code(rollback) == "PO_NO_LONGER_A_DRAFT"
    assert kit.server.purchase_orders[outcome.external_id]["Status"] == status
    assert s["sub"].get_po_status("PO-XF") == "OPEN"


def test_a_draft_that_cannot_be_read_first_is_not_deleted(built) -> None:
    kit, s = built()
    command_ = draft(s, "PO-XG")
    outcome = s["wb"].execute(command_, now_utc=T0)
    rollback = lambda: s["wb"].rollback_draft(command_.idempotency_key, reason="PEDIDO_DUPLICADO", now_utc=T0)
    kit.transport.unreachable_next()
    assert code(rollback) == "ERP_UNREACHABLE"
    kit.server.garble_next_read = True
    assert code(rollback) == "ERP_UNREADABLE"
    assert kit.server.purchase_orders[outcome.external_id]["Status"] == "DRAFT"
    assert s["sub"].get_po_status("PO-XG") == "OPEN"
    assert s["wb"].rollback_draft(command_.idempotency_key, reason="PEDIDO_DUPLICADO", now_utc=T0) == outcome.external_id


def test_a_delete_whose_answer_does_not_show_it_deleted_is_an_unknown_outcome(bare) -> None:
    kit, erp = bare()
    po_id = erp.create_document(command("draft"), fencing_token=1)
    kit.server._delete_po = lambda key, request: HttpResponse(200, {}, '{"PurchaseOrders": [{"Status": "DRAFT"}]}')
    with pytest.raises(LedgerOutcomeUnknown, match="does not read DELETED"):
        erp.unlink_draft(po_id)
    kit.server._delete_po = lambda key, request: HttpResponse(200, {}, "not json")
    with pytest.raises(LedgerOutcomeUnknown, match="cannot be read"):
        erp.unlink_draft(po_id)
    kit.server._delete_po = lambda key, request: HttpResponse(404, {}, "gone")  # deleted between the read and the write
    erp.unlink_draft(po_id)
    assert erp.state.buried(po_id)
    delete = kit.transport.writes()[-1]
    assert (delete.method, delete.headers["Idempotency-Key"]) == ("POST", f"NARVI-delete-{po_id}")


def test_a_draft_gone_from_xero_is_cancelled_and_a_refused_delete_is_definite(bare) -> None:
    kit, erp = bare()
    gone = erp.create_document(command("draft", tag="gone"), fencing_token=1)
    del kit.server.purchase_orders[gone]
    erp.unlink_draft(gone)
    assert erp.state.buried(gone)
    kept = erp.create_document(command("draft", po="PO-XK", tag="kept"), fencing_token=1)
    kit.server.refuse_next_write = True
    assert code(lambda: erp.unlink_draft(kept)) == "ERP_REJECTED"
    assert kit.server.purchase_orders[kept]["Status"] == "DRAFT" and not erp.state.buried(kept)
