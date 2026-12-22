"""What is QuickBooks Online's own: no origin key, no staging, request ids, SyncToken deletes, faults in a 200, paging.

Everything runs against tests/fakes/quickbooks.py through an injected transport: no network, no credentials.
"""

from __future__ import annotations

import dataclasses
import re
from datetime import timedelta
from decimal import Decimal

import pytest

from erp_control_seam.adapters.live import quickbooks
from erp_control_seam.adapters.live.base import BILL, UNLINKED_PO, MasterData
from erp_control_seam.adapters.live.jsonwire import dumps_exact, loads_exact
from erp_control_seam.adapters.live.quickbooks import QUICKBOOKS_CAPABILITIES, natural_key_of
from erp_control_seam.adapters.live.state import Intent
from erp_control_seam.adapters.live.transport import HttpResponse
from erp_control_seam.adapters.port import LedgerOutcomeUnknown, LedgerReadError, WritebackExecutionError
from erp_control_seam.ledger_parity import ledger_findings

from fakes.quickbooks import MASTER, REALM, QuickBooksKit, entity_response, fault_response
from ledger_flows import NOTHING, approved_bill, books, code, draft, open_po, recover
from stack import T0, approve, close_stack, invoice_proposal, make_stack, post_bill, receive

JSON = {"Content-Type": "application/json"}
HTML = {"Content-Type": "text/html"}


@pytest.fixture()
def built():
    """Build a stack over a fake QuickBooks Online; every stack built is closed at the end."""
    stacks = []

    def build(kit: QuickBooksKit | None = None, **options: object):
        kit = kit or QuickBooksKit()
        stack = make_stack(None, erp_factory=lambda db: kit.make_erp(db, **options))
        stacks.append(stack)
        return kit, stack

    yield build
    for stack in stacks:
        close_stack(stack)


def _only_bill(kit: QuickBooksKit) -> dict:
    (bill,) = kit.server.entities["Bill"].values()
    return bill


def _bill_writes(kit: QuickBooksKit) -> list:
    return [request for request in kit.transport.writes() if request.path.endswith("/bill")]


def _posted_bill(s, po: str, minutes: int = 0):
    command, t_sign = approved_bill(s, po, minutes)
    return command, t_sign, s["wb"].execute(command, now_utc=t_sign)


def _bill_numbered(s, po: str, doc: str):
    """A PO opened through QuickBooks and a signed bill for it under the invoice number `doc`."""
    open_po(s, po)
    staged = s["sub"].stage_three_way_match(invoice_proposal(po, doc, "10"))
    _, command, t_sign, _ = approve(s, staged, T0)
    return command, t_sign


# -- what is written ------------------------------------------------------------------------------------


def test_the_bill_links_its_po_carries_a_request_id_and_lands_posted(built) -> None:
    kit, s = built()
    command, t_sign, outcome = _posted_bill(s, "PO-Q1")
    bill, po_id = _only_bill(kit), s["erp"].state.erp_po_id_of("PO-Q1")
    assert (bill["Id"], bill["DocNumber"], bill["VendorRef"], bill["PrivateNote"]) == (
        outcome.external_id,
        "INV-PO-Q1",
        {"value": "56"},
        command.erp_external_ref,
    )
    assert bill["LinkedTxn"] == [{"TxnId": po_id, "TxnType": "PurchaseOrder"}] and "GlobalTaxCalculation" not in bill
    detail = bill["Line"][0]["ItemBasedExpenseLineDetail"]
    assert (bill["Line"][0]["Amount"], detail["Qty"], detail["UnitPrice"]) == (Decimal("100"), Decimal("10"), Decimal("10"))
    create = _bill_writes(kit)[0]
    assert (create.path, create.params["minorversion"]) == (f"/v3/company/{REALM}/bill", "75")
    assert re.fullmatch(r"[0-9a-f]{32}", create.params["requestid"])
    (document,) = s["erp"].posted_bill_documents()
    assert (document["status"], document["po_number"], document["amount_minor"], document["gross_amount_minor"]) == (
        "POSTED",
        "PO-Q1",
        10_000,
        10_000,
    )
    assert s["rec"].reconcile(now_utc=t_sign + timedelta(hours=1)) == []


def test_a_non_us_company_gets_net_lines_its_tax_frozen_and_a_tax_edit_reported(built) -> None:
    kit, s = built(QuickBooksKit(us_company=False, tax_rate=Decimal("0.10")))
    command, t_sign, outcome = _posted_bill(s, "PO-Q2")
    assert _only_bill(kit)["GlobalTaxCalculation"] == "TaxExcluded"
    document = s["erp"].find_by_origin(command.erp_external_ref)
    assert (document["amount_minor"], document["tax_amount_minor"], document["gross_amount_minor"]) == (10_000, 1_000, 11_000)
    assert document["tax_baseline_minor"] == 1_000 and s["rec"].reconcile(now_utc=t_sign + timedelta(hours=1)) == []
    kit.server.edit_tax(outcome.external_id, 900)  # someone changes the tax in QuickBooks after it posted
    findings = s["rec"].reconcile(now_utc=t_sign + timedelta(hours=2))
    assert [(f.kind, f.subledger_minor, f.external_gl_minor) for f in findings] == [("EXTERNAL_TAX_EDIT", 1_000, 900)]
    assert s["sub"].is_po_locked("PO-Q2")


def test_a_tax_inclusive_bill_reads_net_of_its_tax_and_totals_that_do_not_add_up_are_reported(built) -> None:
    kit, s = built()
    inclusive = kit.server.typed_bill(
        11_000, GlobalTaxCalculation="TaxInclusive", TxnTaxDetail={"TotalTax": Decimal("10.00")}
    )
    command, t_sign, outcome = _posted_bill(s, "PO-Q3")
    kit.server.bill(outcome.external_id)["TotalAmt"] = Decimal("101.00")  # not the lines plus the tax
    documents = {document["external_id"]: document for document in s["erp"].posted_bill_documents()}
    typed = documents[inclusive]
    assert (typed["amount_minor"], typed["tax_amount_minor"], typed["gross_amount_minor"]) == (10_000, 1_000, 11_000)
    kinds = {(finding.po_number, finding.kind) for finding in ledger_findings(s["sub"], s["erp"])}
    assert kinds == {("PO-Q3", "LEDGER_TOTALS_INCONSISTENT"), (UNLINKED_PO, "ORPHAN_GL_ENTRY")}


@pytest.mark.parametrize(("check", "refused"), [("half_up", False), ("exact", True)])
def test_a_line_with_a_fraction_of_a_cent_goes_out_rounded_as_the_seam_signs_it(built, check: str, refused: bool) -> None:
    kit, s = built(QuickBooksKit(amount_check=check))
    command, t_sign = approved_bill(s, "PO-Q4", qty="0.5", price=1001, lines=(("SKU-1", "10", 1001),), received="0.5")
    if refused:  # 6070 under the strict reading: a definite refusal, nothing written
        assert code(lambda: s["wb"].execute(command, now_utc=t_sign)) == "ERP_REJECTED"
        assert books(s, command) == ("ABORTED", "CLEARED") and kit.server.entities["Bill"] == {}
        return
    s["wb"].execute(command, now_utc=t_sign)
    assert _only_bill(kit)["Line"][0]["Amount"] == Decimal("5.01")  # 0.5 x 10.01 = 5.005, half-up
    assert s["rec"].reconcile(now_utc=t_sign + timedelta(hours=1)) == []


# -- request ids and the answers QuickBooks gives -------------------------------------------------------


@pytest.mark.parametrize("repeated", ["replay", "fault"])
def test_a_resend_the_query_does_not_see_yet_is_settled_by_its_request_id(built, repeated: str) -> None:
    kit, s = built(QuickBooksKit(repeated_request_id=repeated))
    command, t_sign = approved_bill(s, "PO-Q5")
    kit.lose_next_response()
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(command, now_utc=t_sign)
    (landed,) = kit.server.entities["Bill"]
    kit.server.query_lag = 2  # the bill that landed shows in neither lookup made before the resend
    if repeated == "replay":
        assert s["erp"].create_document(command, fencing_token=10**6) == landed  # the first answer, again
    else:
        with pytest.raises(LedgerOutcomeUnknown, match="600"):
            s["erp"].create_document(command, fencing_token=10**6)
        assert recover(s, t_sign) == {**NOTHING, "recovered_applied": 1}
    assert kit.documents_for(command.erp_external_ref) == 1
    assert len({request.params["requestid"] for request in _bill_writes(kit)}) == 1


def test_the_same_origin_sent_again_after_a_refusal_gets_the_first_refusal_back(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-Q6")
    kit.refuse_next_write(command)
    assert code(lambda: s["wb"].execute(command, now_utc=t_sign)) == "ERP_REJECTED"
    assert code(lambda: s["wb"].execute(command, now_utc=t_sign)) == "ERP_REJECTED"  # same request id, same answer
    assert books(s, command) == ("ABORTED", "CLEARED") and kit.server.entities["Bill"] == {}


@pytest.mark.parametrize(
    ("kind", "fault", "expected"),
    [
        ("ValidationFault", "6000", "ERP_REJECTED"),
        ("AuthenticationFault", "3200", "ERP_AUTH_REJECTED"),
        ("SystemFault", "10000", None),
        ("ValidationFault", "600", None),
    ],
)
def test_a_fault_inside_a_200_is_sorted_by_what_it_says(built, kind: str, fault: str, expected: str | None) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-Q7")
    kit.server.override_next_write = (fault_response(200, kind, fault, "said inside a 200"), False)
    if expected is None:
        with pytest.raises(LedgerOutcomeUnknown):
            s["wb"].execute(command, now_utc=t_sign)
        assert books(s, command) == ("PENDING_POST", "APPLYING")
    else:
        assert code(lambda: s["wb"].execute(command, now_utc=t_sign)) == expected
        assert books(s, command) == ("ABORTED", "CLEARED")
    assert kit.server.entities["Bill"] == {}


@pytest.mark.parametrize(
    "answer",
    [
        HttpResponse(200, HTML, "<html>maintenance</html>"),
        HttpResponse(200, JSON, '{"time": "2026-11-19T09:00:00.000-08:00"}'),
        entity_response("Bill", {"Id": "1/../9"}),
    ],
    ids=["not-json", "no-bill", "unsafe-id"],
)
def test_a_2xx_that_cannot_be_read_leaves_the_outcome_unknown_until_recovery_finds_the_bill(built, answer) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-Q8")
    kit.server.override_next_write = (answer, True)  # QuickBooks wrote the bill; its answer is of no use
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(command, now_utc=t_sign)
    assert recover(s, t_sign) == {**NOTHING, "recovered_applied": 1}
    assert books(s, command) == ("POSTED", "APPLIED")


def test_a_refusal_names_quickbooks_codes_and_tid_only_as_plain_tokens(built) -> None:
    kit, s = built()
    command, _ = approved_bill(s, "PO-Q9")
    junk = {"Fault": {"Error": [{"code": "60 00; DROP"}, {"code": 7}, "x"], "type": "Validation Fault!"}}
    for answer, tail in (
        (fault_response(400, "ValidationFault", "6000", "Invalid"), "answered 400 ValidationFault 6000 intuit_tid=1-6f0e9c-fake"),
        (HttpResponse(400, {**JSON, "intuit_tid": "tid with spaces"}, dumps_exact(junk)), "answered 400 Fault"),
        (HttpResponse(400, JSON, '{"Fault": "boom"}'), "answered 400 Fault"),
        (HttpResponse(400, HTML, "<html>Bad Request</html>"), "answered 400"),
    ):
        kit.server.override_next_write = (answer, False)
        with pytest.raises(WritebackExecutionError) as refusal:
            s["erp"].create_document(command, fencing_token=1)
        assert (refusal.value.code, refusal.value.detail.endswith(tail)) == ("ERP_REJECTED", True)


def test_a_write_refused_for_its_credentials_or_throttled_past_the_documented_minute_is_definite(built) -> None:
    kit, s = built()
    first, t_first = approved_bill(s, "PO-QA")
    kit.server.reject_auth_writes = 1
    assert code(lambda: s["wb"].execute(first, now_utc=t_first)) == "ERP_AUTH_REJECTED"
    kit.server.rate_limited_writes = 1
    s["wb"].execute(first, now_utc=t_first)  # one 429, one wait of 60 s, then written
    second, t_second = approved_bill(s, "PO-QB", minutes=10)
    kit.server.rate_limited_writes = 5
    assert code(lambda: s["wb"].execute(second, now_utc=t_second)) == "ERP_RATE_LIMITED"
    assert kit.sleeps == [60.0, 60.0] and books(s, second) == ("ABORTED", "CLEARED")


# -- the natural key: vendor plus DocNumber ---------------------------------------------------------------


def test_a_doc_number_quickbooks_already_holds_is_refused_before_anything_is_sent(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-QC")
    kit.server.typed_bill(5_000, vendor="57", DocNumber="INV-PO-QC")  # another vendor's bill, same number
    assert code(lambda: s["wb"].execute(command, now_utc=t_sign)) == "DOC_NUMBER_TAKEN_IN_LEDGER"
    assert _bill_writes(kit) == [] and books(s, command) == ("ABORTED", "CLEARED")


def test_a_number_another_vendor_takes_after_a_first_attempt_is_refused_and_never_adopted(built) -> None:
    kit, s = built()
    command, _ = approved_bill(s, "PO-QD")
    kit.stall_next_write()
    with pytest.raises(LedgerOutcomeUnknown):
        s["erp"].create_document(command, fencing_token=1)  # nothing landed, the intent is written down
    kit.server.typed_bill(5_000, vendor="57", DocNumber="INV-PO-QD")
    writes = len(_bill_writes(kit))
    with pytest.raises(WritebackExecutionError) as refusal:
        s["erp"].create_document(command, fencing_token=2)
    assert refusal.value.code == "DOC_NUMBER_TAKEN_IN_LEDGER"  # another vendor's bill can be no write of this one
    assert len(_bill_writes(kit)) == writes and s["erp"].state.binding(command.erp_external_ref) is None


def test_a_lost_write_the_first_lookup_misses_is_taken_on_the_second_never_sent_twice(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-QX")
    kit.lose_next_response()
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(command, now_utc=t_sign)
    (landed,) = kit.server.entities["Bill"]
    kit.server.query_lag = 1  # the first lookup misses it; the check for a number already taken sees it
    writes = len(_bill_writes(kit))
    assert code(lambda: s["erp"].create_document(command, fencing_token=10**6)) == "ORIGIN_ALREADY_EXISTS"
    assert s["erp"].state.binding(command.erp_external_ref).external_id == landed
    assert len(_bill_writes(kit)) == writes


def test_a_write_that_may_be_this_origins_but_cannot_be_taken_is_an_unknown_outcome(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-QY")
    kit.lose_next_response()
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(command, now_utc=t_sign)
    s["erp"]._find_and_bind = lambda *_: None  # the check for a number already taken sees it; no lookup takes it
    with pytest.raises(LedgerOutcomeUnknown, match="may be its earlier write"):
        s["erp"].create_document(command, fencing_token=10**6)


@pytest.mark.parametrize(
    ("doc", "expected"),
    [("INV-" + "7" * 18, "DOC_NUMBER_TOO_LONG"), ("O'NEIL-77", "DOC_NUMBER_NOT_QUERYABLE"), ("INV\\77", "DOC_NUMBER_NOT_QUERYABLE")],
    ids=["22-characters", "quote", "backslash"],
)
def test_a_doc_number_quickbooks_would_cut_or_a_query_could_not_carry_is_never_sent(built, doc: str, expected: str) -> None:
    kit, s = built()
    command, t_sign = _bill_numbered(s, "PO-QE", doc)
    writes = len(kit.transport.writes())
    assert code(lambda: s["wb"].execute(command, now_utc=t_sign)) == expected
    assert len(kit.transport.writes()) == writes and books(s, command) == ("ABORTED", "CLEARED")


def test_a_po_number_over_21_characters_is_never_sent_and_a_key_no_query_could_carry_never_reaches_one(built) -> None:
    kit, s = built()
    assert code(lambda: s["wb"].execute(draft(s, "PO-" + "8" * 19), now_utc=T0)) == "DOC_NUMBER_TOO_LONG"
    assert kit.transport.writes() == []
    origin = "NARVI:bill-0123456789abcdef"
    s["erp"].state.record_intent(Intent(origin, BILL, natural_key_of("56", "O'X"), "PO-1"))
    with pytest.raises(LedgerReadError) as unread:
        s["erp"].find_by_origin(origin)
    assert unread.value.code == "DOC_NUMBER_NOT_QUERYABLE" and kit.transport.sent == []
    assert s["erp"].find_by_origin("NARVI:bill-feedfacecafe0000") is None and kit.transport.sent == []


def test_a_revision_that_was_never_sent_does_not_take_the_bill_from_the_write_that_was(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-QF")
    kit.lose_next_response()
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(command, now_utc=t_sign)
    key = s["erp"].state.intent(command.erp_external_ref).natural_key
    s["erp"].state.record_intent(Intent("NARVI:bill-00000000000000aa", BILL, key, "PO-QF"))  # a revision, refused
    (landed,) = kit.server.entities["Bill"]
    assert s["erp"].find_by_origin(command.erp_external_ref)["external_id"] == landed  # only one create went out


def test_a_bill_two_sent_creates_could_have_written_is_nobodys_and_never_not_there(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-QF")
    kit.lose_next_response()
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(command, now_utc=t_sign)
    key = s["erp"].state.intent(command.erp_external_ref).natural_key
    revision = "NARVI:bill-00000000000000aa"
    s["erp"].state.record_intent(Intent(revision, BILL, key, "PO-QF"))
    s["erp"].state.mark_sent(revision)  # its create went out too, and its answer is not known either
    with pytest.raises(LedgerReadError) as unread:
        s["erp"].find_by_origin(command.erp_external_ref)
    assert unread.value.code == "ORIGIN_KEY_AMBIGUOUS"  # recovery sets it aside instead of giving the bill up
    assert [document["origin_ref"] for document in s["erp"].posted_bill_documents()] == [None]  # an orphan


def test_a_second_bill_under_one_vendor_and_number_is_reported(built) -> None:
    kit, s = built(QuickBooksKit(unique_doc_numbers=False))
    _, t_sign, _ = _posted_bill(s, "PO-QG")
    create = _bill_writes(kit)[0]
    kit.server.handle(dataclasses.replace(create, params={**create.params, "requestid": "f" * 32}))  # it lands again
    findings = s["rec"].reconcile(now_utc=t_sign + timedelta(hours=1))
    assert [(finding.po_number, finding.kind) for finding in findings] == [("PO-QG", "DUPLICATE_ORIGIN")]
    assert s["sub"].is_po_locked("PO-QG")


# -- draft purchase orders ---------------------------------------------------------------------------------


def test_a_draft_is_deleted_with_the_sync_token_of_a_fresh_read(built) -> None:
    kit, s = built()
    command = draft(s, "PO-QH")
    outcome = s["wb"].execute(command, now_utc=T0)
    kit.server.edit_po("PO-QH")  # someone saved the draft in QuickBooks after the seam made it
    assert s["wb"].rollback_draft(command.idempotency_key, reason="PEDIDO_DUPLICADO", now_utc=T0) == outcome.external_id
    delete = kit.transport.writes()[-1]
    assert (delete.params["operation"], loads_exact(delete.body)) == ("delete", {"Id": outcome.external_id, "SyncToken": "1"})
    assert outcome.external_id not in kit.server.entities["PurchaseOrder"] and s["sub"].get_po_status("PO-QH") == "CANCELLED"


def test_an_edit_that_lands_between_the_read_and_the_delete_keeps_the_draft_live(built) -> None:
    kit, s = built()
    command = draft(s, "PO-QI")
    outcome = s["wb"].execute(command, now_utc=T0)
    kit.server.edit_before_next_delete = True
    refused = code(lambda: s["wb"].rollback_draft(command.idempotency_key, reason="PEDIDO_DUPLICADO", now_utc=T0))
    assert refused == "ERP_REJECTED"  # 5010: the draft changed
    assert outcome.external_id in kit.server.entities["PurchaseOrder"] and s["sub"].get_po_status("PO-QI") == "OPEN"


@pytest.mark.parametrize("gone", ["before-the-read", "400-610", "404", "200-610"])
def test_a_draft_quickbooks_no_longer_holds_is_cancelled_without_error(built, gone: str) -> None:
    kit, s = built()
    command = draft(s, "PO-QJ")
    outcome = s["wb"].execute(command, now_utc=T0)
    answers = {
        "400-610": fault_response(400, "ValidationFault", "610", "Object Not Found"),
        "404": HttpResponse(404, HTML, "<html>Not Found</html>"),
        "200-610": fault_response(200, "ValidationFault", "610", "Object Not Found"),
    }
    if gone == "before-the-read":
        del kit.server.entities["PurchaseOrder"][outcome.external_id]
    else:
        kit.server.override_next_write = (answers[gone], True)  # someone deleted it just before ours arrived
    assert s["wb"].rollback_draft(command.idempotency_key, reason="BORRADA_EN_QUICKBOOKS", now_utc=T0) == outcome.external_id
    assert s["sub"].get_po_status("PO-QJ") == "CANCELLED"


def test_a_draft_a_bill_is_linked_to_is_not_deleted(built) -> None:
    kit, s = built()
    command = draft(s, "PO-QK")
    outcome = s["wb"].execute(command, now_utc=T0)
    kit.server.loose_entry("PO-QK", 1_000)  # someone billed it in QuickBooks
    assert code(lambda: s["erp"].unlink_draft(outcome.external_id)) == "ERP_REJECTED"
    assert outcome.external_id in kit.server.entities["PurchaseOrder"]
    assert ledger_findings(s["sub"], s["erp"])[0].kind == "ORPHAN_GL_ENTRY"


@pytest.mark.parametrize(
    "answer",
    [entity_response("PurchaseOrder", {"Id": "1", "status": "Active"}), fault_response(400, "ValidationFault", "600", "Duplicate Request ID")],
    ids=["not-deleted", "request-id-seen"],
)
def test_a_delete_whose_answer_does_not_settle_it_keeps_the_po_cancelling(built, answer) -> None:
    kit, s = built()
    command = draft(s, "PO-QL")
    s["wb"].execute(command, now_utc=T0)
    kit.server.override_next_write = (answer, False)
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].rollback_draft(command.idempotency_key, reason="PEDIDO_DUPLICADO", now_utc=T0)
    assert s["sub"].get_po_status("PO-QL") == "CANCELLING"  # nothing received or billed until it is settled


def test_a_draft_whose_sync_token_cannot_be_sent_back_is_not_deleted(built) -> None:
    kit, s = built()
    command = draft(s, "PO-QM")
    outcome = s["wb"].execute(command, now_utc=T0)
    kit.server.purchase_order("PO-QM")["SyncToken"] = "1/2"
    with pytest.raises(WritebackExecutionError) as refused:  # nothing was sent: a definite "not deleted"
        s["erp"].unlink_draft(outcome.external_id)
    assert refused.value.code == "ERP_UNREADABLE" and outcome.external_id in kit.server.entities["PurchaseOrder"]


def test_a_draft_that_cannot_be_read_before_its_delete_is_refused_with_nothing_sent(built) -> None:
    kit, s = built()
    outcome = s["wb"].execute(draft(s, "PO-QW2"), now_utc=T0)
    kit.fail_next_read()
    writes = len(kit.transport.writes())
    with pytest.raises(WritebackExecutionError) as refused:
        s["erp"].unlink_draft(outcome.external_id)
    assert refused.value.code == "ERP_UNREADABLE" and len(kit.transport.writes()) == writes


# -- reading back ------------------------------------------------------------------------------------------


def test_a_draft_reads_as_a_draft_and_bills_typed_in_quickbooks_as_unlinked_orphans(built) -> None:
    kit, s = built()
    command = draft(s, "PO-QN")
    s["wb"].execute(command, now_utc=T0)
    document = s["erp"].find_by_origin(command.erp_external_ref)
    assert (document["status"], document["po_number"], document["amount_minor"]) == ("DRAFT", "PO-QN", 10_000)
    known, stranger, nameless, numberless = (
        kit.server.typed_bill(2_000, vendor="57"),
        kit.server.typed_bill(3_000, vendor="99"),
        kit.server.typed_bill(4_000),
        kit.server.typed_bill(5_000),
    )
    del kit.server.bill(nameless)["VendorRef"]
    del kit.server.bill(numberless)["DocNumber"]
    listed = {d["external_id"]: (d["po_number"], d["supplier_tax_id"], d["origin_ref"]) for d in s["erp"].posted_bill_documents()}
    assert listed == {
        known: (UNLINKED_PO, "76.222.222-2", None),
        stranger: (UNLINKED_PO, "quickbooks:vendor:99", None),
        nameless: (UNLINKED_PO, "quickbooks:vendor:None", None),
        numberless: (UNLINKED_PO, "76.111.111-1", None),
    }


def test_the_po_is_read_from_the_bill_or_its_lines_and_anything_else_is_drift(built) -> None:
    master = MasterData(vendors=dict(MASTER.vendors), items=dict(MASTER.items), purchase_orders={"PO-LEGACY": "700"})
    kit, s = built(master=master)
    command, t_sign, outcome = _posted_bill(s, "PO-QO")
    bill = kit.server.bill(outcome.external_id)
    own = bill.pop("LinkedTxn")
    bill["Line"][0]["LinkedTxn"] = own  # QuickBooks' own screens keep the link on the line
    readings = [s["erp"].find_by_origin(command.erp_external_ref)["po_number"]]
    for ids in (["700"], ["701"], [own[0]["TxnId"], "701"]):
        bill["Line"][0]["LinkedTxn"] = [{"TxnId": txn, "TxnType": "PurchaseOrder"} for txn in ids]
        readings.append(s["erp"].find_by_origin(command.erp_external_ref)["po_number"])
    both = "+".join(sorted([own[0]["TxnId"], "701"]))
    assert readings == ["PO-QO", "PO-LEGACY", "quickbooks:po:701", f"quickbooks:po:{both}"]
    kinds = {(finding.po_number, finding.kind) for finding in s["rec"].reconcile(now_utc=t_sign + timedelta(hours=1))}
    assert kinds == {("PO-QO", "LEDGER_DRIFT"), (f"quickbooks:po:{both}", "LEDGER_DRIFT")}


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({"TxnApprovalInfo": {"ApprovalStatus": "PENDING_APPROVAL"}}, "STAGED"),
        ({"TxnApprovalInfo": {"ApprovalStatus": "REQUIRES_APPROVAL"}}, "STAGED"),
        ({"TxnApprovalInfo": {"ApprovalStatus": "IN_PROGRESS"}}, "STAGED"),
        ({"TxnApprovalInfo": {"ApprovalStatus": "APPROVED"}}, "POSTED"),
        ({"TxnApprovalInfo": {"ApprovalStatus": "REJECTED"}}, "REJECTED"),
        ({"TxnApprovalInfo": "not an object"}, "POSTED"),
        ({"status": "Deleted"}, "VOIDED"),
    ],
)
def test_an_approval_workflow_and_an_entity_status_read_as_named(built, change: dict, status: str) -> None:
    kit, s = built()
    command, _, outcome = _posted_bill(s, "PO-QP")
    kit.server.bill(outcome.external_id).update(change)
    assert s["erp"].find_by_origin(command.erp_external_ref)["status"] == status


@pytest.mark.parametrize("keep_status", [True, False], ids=["status-voided", "amounts-only"])
def test_a_voided_bill_is_reported_with_or_without_its_status(built, keep_status: bool) -> None:
    kit, s = built()
    _, t_sign, outcome = _posted_bill(s, "PO-QQ")
    kit.server.void(outcome.external_id, keep_status=keep_status)
    findings = s["rec"].reconcile(now_utc=t_sign + timedelta(hours=1))
    assert [(finding.po_number, finding.kind) for finding in findings] == [("PO-QQ", "EXTERNAL_VOID_OR_EDIT")]


@pytest.mark.parametrize("where", ["in-a-200", "in-a-400"])
def test_a_bill_quickbooks_says_is_not_there_reads_as_not_there(built, where: str) -> None:
    kit, s = built()
    command, _, outcome = _posted_bill(s, "PO-QR")
    if where == "in-a-200":
        kit.server.override_next_read = fault_response(200, "ValidationFault", "610", "Object Not Found")
    else:
        del kit.server.entities["Bill"][outcome.external_id]
    assert s["erp"].find_by_origin(command.erp_external_ref) is None


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (HttpResponse(200, HTML, "<html>maintenance</html>"), "unreadable answer"),
        (HttpResponse(200, JSON, "[1, 2]"), "answered 200"),
        (fault_response(200, "ValidationFault", "6000", "said inside a 200"), "ValidationFault 6000"),
        (HttpResponse(200, JSON, '{"time": "2026-11-19T09:00:00.000-08:00"}'), "holds no Bill"),
    ],
    ids=["not-json", "not-an-object", "fault", "no-bill"],
)
def test_a_read_that_cannot_be_answered_is_a_failure_never_an_absence(built, answer, message: str) -> None:
    kit, s = built()
    command, _, _ = _posted_bill(s, "PO-QS")
    kit.server.override_next_read = answer
    with pytest.raises(LedgerReadError, match=message):
        s["erp"].find_by_origin(command.erp_external_ref)


_BREAK_THE_NEXT_READ = {
    "auth": lambda kit: setattr(kit.server, "reject_auth", 1),
    "unreachable": lambda kit: kit.transport.unreachable_next(),
    "rate_limit": lambda kit: setattr(kit.server, "rate_limited", 10),
    "auth_in_200": lambda kit: setattr(
        kit.server, "override_next_read", fault_response(200, "AuthenticationFault", "3200", "AuthenticationFailed")
    ),
    "page_unreadable": lambda kit: setattr(kit.server, "override_next_read", HttpResponse(200, JSON, '{"QueryResponse": []}')),
    "query_404": lambda kit: setattr(kit.server, "override_next_read", HttpResponse(404, HTML, "<html>Not Found</html>")),
}


@pytest.mark.parametrize(
    ("fault", "expected"),
    [
        ("auth", "ERP_AUTH_REJECTED"),
        ("unreachable", "ERP_UNREACHABLE"),
        ("rate_limit", "ERP_RATE_LIMITED"),
        ("auth_in_200", "ERP_AUTH_REJECTED"),
        ("page_unreadable", "ERP_UNREADABLE"),
        ("query_404", "ERP_UNREADABLE"),
    ],
)
def test_a_create_that_cannot_read_quickbooks_first_sends_nothing_and_says_why(built, fault: str, expected: str) -> None:
    kit, s = built()
    command, _ = approved_bill(s, "PO-QT")
    _BREAK_THE_NEXT_READ[fault](kit)
    assert code(lambda: s["erp"].create_document(command, fencing_token=1)) == expected
    assert kit.transport.writes()[-1].path.endswith("/purchaseorder") and kit.server.entities["Bill"] == {}


def test_bills_are_listed_page_by_page(built, monkeypatch) -> None:
    kit, s = built()
    for index in range(5):
        _posted_bill(s, f"PO-P{index}", minutes=10 * index)
    monkeypatch.setattr(quickbooks, "PAGE_SIZE", 2)
    kit.transport.sent.clear()
    assert len(s["erp"].posted_bill_documents()) == 5
    pages = [request.params["query"] for request in kit.transport.sent if request.path.endswith("/query")]
    assert pages == [f"select * from Bill startPosition {start} maxResults 2" for start in (1, 3, 5)]


@pytest.mark.parametrize(
    ("fault", "message"),
    [("repeat_on_next_page", "listed one document twice"), ("misreport_count", "count or position"), ("never_ends", "kept paging")],
)
def test_a_listing_that_repeats_miscounts_or_never_ends_is_refused(built, monkeypatch, fault: str, message: str) -> None:
    kit, s = built()
    for index in range(3):
        _posted_bill(s, f"PO-R{index}", minutes=10 * index)
    monkeypatch.setattr(quickbooks, "PAGE_SIZE", 1 if fault == "never_ends" else 2)
    if fault == "never_ends":
        monkeypatch.setattr(quickbooks, "MAX_PAGES", 2)
    else:
        setattr(kit.server, fault, True)
    with pytest.raises(LedgerReadError, match=message):
        s["erp"].posted_bill_documents()


@pytest.mark.parametrize(
    ("page", "message"),
    [
        ({"QueryResponse": {"Bill": [1]}}, "cannot be read"),
        ({"QueryResponse": {"Bill": [{"Id": "5"}], "maxResults": True, "startPosition": 1}}, "count or position"),
        ({"QueryResponse": {"Bill": [{"Id": "5"}], "maxResults": 1, "startPosition": 2}}, "count or position"),
    ],
)
def test_a_query_page_that_cannot_be_read_stops_the_listing(built, page: dict, message: str) -> None:
    kit, s = built()
    kit.server.override_next_read = HttpResponse(200, JSON, dumps_exact(page))
    with pytest.raises(LedgerReadError, match=message):
        s["erp"].posted_bill_documents()


@pytest.mark.parametrize(
    "damage",
    [{"TotalAmt": None}, {"TotalAmt": True}, {"Line": "not a list of lines"}, {"CurrencyRef": {}}],
    ids=["no-total", "boolean-total", "lines-not-a-list", "no-currency"],
)
def test_a_bill_whose_amounts_cannot_be_read_stops_the_listing(built, damage: dict) -> None:
    kit, s = built()
    _, _, outcome = _posted_bill(s, "PO-QU")
    kit.server.bill(outcome.external_id).update(damage)
    with pytest.raises(LedgerReadError, match="amounts unreadable"):
        s["erp"].posted_bill_documents()


def test_an_id_quickbooks_answers_that_cannot_go_into_a_path_stops_the_listing(built) -> None:
    kit, s = built()
    kit.server.typed_bill(1_000, Id="1/../9")
    with pytest.raises(LedgerReadError, match="cannot go into a path"):
        s["erp"].posted_bill_documents()


# -- master data and construction --------------------------------------------------------------------------


def test_nothing_is_written_without_master_data_or_for_a_po_quickbooks_never_saw(built) -> None:
    kit, s = built(master=MasterData(vendors={}, items=dict(MASTER.items)))
    assert code(lambda: s["wb"].execute(draft(s, "PO-QV"), now_utc=T0)) == "MASTER_DATA_UNMAPPED"
    other, t = built()
    receive(t, "PO-QW", 10)  # the PO exists in the subledger only
    staged = t["sub"].stage_three_way_match(invoice_proposal("PO-QW", "INV-QW", "10"))
    with pytest.raises(WritebackExecutionError, match="not created through this connector") as refusal:
        post_bill(t, staged, T0)
    assert refusal.value.code == "MASTER_DATA_UNMAPPED" and kit.transport.writes() == other.transport.writes() == []


def test_the_capabilities_claim_what_was_read_and_name_every_gap(built) -> None:
    kit, s = built()
    caps = s["erp"].capabilities
    assert caps == dataclasses.replace(QUICKBOOKS_CAPABILITIES, min_recovery_age_seconds=180.0)
    claimed = (caps.supports_retry_idempotency_key, caps.supports_optimistic_etag, caps.supports_native_po_link)
    assert claimed == (True, True, True) and not (caps.supports_bill_staging or caps.supports_unique_origin_key)
    gaps = set(caps.gap_codes())
    assert {"NO_NATIVE_FENCING", "NO_UNIQUE_ORIGIN_KEY", "NO_BILL_STAGING", "NOT_RUN_AGAINST_A_LIVE_LEDGER"} <= gaps
    assert not gaps & {"NO_VERSION_CHECK_ON_DELETE", "NO_NATIVE_PO_LINK", "NO_DRAFT_DELETE"}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"realm_id": "12/34"}, "realm_id"),
        ({"global_tax_calculation": "TaxInclusive"}, "global_tax_calculation"),
        ({"min_recovery_age_seconds": 120.0}, "above 120"),
        ({"min_recovery_age_seconds": True}, "min_recovery_age_seconds must be a finite number"),
        ({"landing": "staged"}, "cannot stage a bill"),
    ],
)
def test_the_connector_refuses_what_quickbooks_cannot_honour(change: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        QuickBooksKit().make_erp(":memory:", **change)
