"""What is Business Central's own: one deep insert read back, the natural key, the post step, If-Match, paging.

Everything runs against tests/fakes/business_central.py through an injected transport: no network, no
credentials.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import ROUND_HALF_EVEN, Decimal

import pytest

from erp_control_seam.adapters.live import business_central as bc
from erp_control_seam.adapters.live.base import BILL, DRAFT_PO, LANDING_DIRECT, UNLINKED_PO, MasterData
from erp_control_seam.adapters.live.business_central import BUSINESS_CENTRAL_CAPABILITIES, BusinessCentralConnector
from erp_control_seam.adapters.live.jsonwire import loads_exact
from erp_control_seam.adapters.live.transport import HttpResponse
from erp_control_seam.adapters.port import LedgerOutcomeUnknown, LedgerReadError, ParityPolicy, WritebackExecutionError

from fakes.business_central import (
    COMPANY,
    ENVIRONMENT,
    ITEM_1,
    MASTER,
    USD,
    VENDOR_A,
    VENDOR_B,
    ZERO,
    BusinessCentralKit,
)
from ledger_flows import NOTHING, approved_bill, books, code, draft, open_po, recover
from stack import T0, approve, close_stack, invoice_proposal, make_stack

COMPANY_PATH = f"/v2.0/{ENVIRONMENT}/api/v2.0/companies({COMPANY})"
OTHER_ORIGIN = "NARVI:bill-00000000000000ff"


@pytest.fixture()
def built():
    """Build a stack over a fake Business Central; every stack built is closed at the end."""
    stacks = []

    def build(kit: BusinessCentralKit | None = None, **options: object):
        kit = kit or BusinessCentralKit()
        stack = make_stack(None, erp_factory=lambda db: kit.make_erp(db, **options))
        stacks.append(stack)
        return kit, stack

    yield build
    for stack in stacks:
        close_stack(stack)


def _alerts(s) -> list[tuple[str, str]]:
    return [alert[:2] for alert in s["erp"].state.alerts()]


def _two_line_bill(s, po: str):
    """A bill for `po` in two lines of SKU-1 (5 and 5 at 10.00) against a PO opened in the ledger with one line of 10."""
    open_po(s, po, T0)
    staged = s["sub"].stage_three_way_match(invoice_proposal(po, f"INV-{po}", "5", extra_lines=(("SKU-1", "5", 1000),)))
    _, command, t_sign, _ = approve(s, staged, T0)
    return command, t_sign


def _answer_pages(monkeypatch, kit: BusinessCentralKit, *bodies: str) -> None:
    """The next collection reads answer these bodies, in order."""
    answers = list(bodies)
    monkeypatch.setattr(kit.server, "_page_of", lambda request, rows: HttpResponse(200, {}, answers.pop(0)))


# -- the write ---------------------------------------------------------------------------------------------


def test_a_bill_is_one_deep_insert_with_its_lines_and_lands_as_a_draft(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-B1")
    outcome = s["wb"].execute(command, now_utc=t_sign)
    create = next(r for r in kit.transport.writes() if r.path == f"{COMPANY_PATH}/purchaseInvoices")
    assert loads_exact(create.body) == {
        "vendorInvoiceNumber": "INV-PO-B1",
        "vendorId": VENDOR_A,
        "currencyId": USD,
        "purchaseInvoiceLines": [
            {"lineType": "Item", "itemId": ITEM_1, "quantity": Decimal("10"), "unitCost": Decimal("10.00")}
        ],
    }
    assert (kit.server.invoice(outcome.external_id)["status"], kit.server.invoice(outcome.external_id)["orderId"]) == (
        "Draft",
        ZERO,  # nobody can tie it to the PO through the API
    )
    (document,) = s["erp"].posted_bill_documents()
    assert (document["status"], document["po_number"], document["amount_minor"], document["supplier_tax_id"]) == (
        "STAGED",
        "PO-B1",
        10_000,
        "76.111.111-1",
    )
    assert s["erp"].state.erp_po_id_of("PO-B1") == kit.server.order("PO-B1")["id"]  # the draft PO carries the number
    assert s["rec"].reconcile(now_utc=t_sign + timedelta(hours=1)) == []
    assert s["erp"].state.alerts() == []


def test_a_direct_bill_is_posted_and_its_tax_frozen(built) -> None:
    kit, s = built(BusinessCentralKit(tax_rate=Decimal("0.10")), landing=LANDING_DIRECT)
    command, t_sign = approved_bill(s, "PO-B2")
    outcome = s["wb"].execute(command, now_utc=t_sign)
    post = next(r for r in kit.transport.writes() if r.path.endswith("/Microsoft.NAV.post"))
    assert post.path == f"{COMPANY_PATH}/purchaseInvoices({outcome.external_id})/Microsoft.NAV.post"
    document = s["erp"].find_by_origin(command.erp_external_ref)
    assert (document["status"], document["amount_minor"], document["tax_amount_minor"]) == ("POSTED", 10_000, 1_000)
    assert (document["gross_amount_minor"], document["tax_baseline_minor"]) == (11_000, 1_000)
    assert s["rec"].reconcile(now_utc=t_sign + timedelta(hours=1)) == []

    kit.server.edit_tax(outcome.external_id, 900)  # someone changes the tax in Business Central after it posted
    findings = s["rec"].reconcile(now_utc=t_sign + timedelta(hours=2))
    assert [(f.kind, f.subledger_minor, f.external_gl_minor) for f in findings] == [("EXTERNAL_TAX_EDIT", 1_000, 900)]
    assert s["sub"].is_po_locked("PO-B2")


@pytest.mark.parametrize(("status", "alert"), [(400, "BILL_LEFT_STAGED"), (503, "BILL_POST_UNCONFIRMED")])
def test_a_post_that_does_not_go_through_leaves_the_bill_staged_with_an_alert(built, status: int, alert: str) -> None:
    kit, s = built(landing=LANDING_DIRECT)
    command, t_sign = approved_bill(s, "PO-B3")
    kit.server.next_post_status = status
    outcome = s["wb"].execute(command, now_utc=t_sign)
    assert _alerts(s) == [(alert, outcome.external_id)]
    assert books(s, command) == ("POSTED", "APPLIED")  # the bill is in the ledger, so it was written: staged
    assert s["erp"].find_by_origin(command.erp_external_ref)["status"] == "STAGED"


def test_a_document_business_central_does_not_hold_as_signed_is_deleted_and_refused(built) -> None:
    kit, s = built(BusinessCentralKit(nested_line_limit=1))  # a BC that would keep only the first nested line
    command, t_sign = _two_line_bill(s, "PO-B4")
    with pytest.raises(WritebackExecutionError, match="was deleted: nothing stays") as refusal:
        s["wb"].execute(command, now_utc=t_sign)
    assert refusal.value.code == "ERP_TOTALS_DIFFER"
    assert "holds 5000 USD" in refusal.value.detail and "signed 10000 USD" in refusal.value.detail
    assert books(s, command) == ("ABORTED", "CLEARED")
    assert kit.documents_for(command.erp_external_ref) == 0
    delete = kit.transport.writes()[-1]
    assert (delete.method, delete.headers["If-Match"].startswith('W/"')) == ("DELETE", True)


def test_a_difference_that_cannot_be_deleted_stays_in_flight_and_is_reported(built) -> None:
    kit, s = built(BusinessCentralKit(nested_line_limit=1))
    command, t_sign = _two_line_bill(s, "PO-B5")
    kit.server.concurrent_edit_before_delete = True  # the delete meets an edit: BC refuses it
    with pytest.raises(LedgerOutcomeUnknown, match="could not be deleted"):
        s["wb"].execute(command, now_utc=t_sign)
    assert [alert[0] for alert in s["erp"].state.alerts()] == ["CREATE_NOT_UNDONE"]
    assert books(s, command) == ("PENDING_POST", "APPLYING")
    assert recover(s, t_sign) == {**NOTHING, "recovered_applied": 1}  # found under its key, as it is
    findings = s["rec"].reconcile(now_utc=t_sign + timedelta(hours=1))
    assert [(f.po_number, f.kind, f.external_gl_minor) for f in findings] == [("PO-B5", "EXTERNAL_VOID_OR_EDIT", 5_000)]
    assert s["sub"].is_po_locked("PO-B5")


@pytest.mark.parametrize(("tolerance", "refused"), [(0, True), (1, False)], ids=["exact", "one-cent-allowed"])
def test_a_cent_of_rounding_is_refused_at_creation_unless_the_parity_policy_allows_it(
    built, tolerance: int, refused: bool
) -> None:
    kit, s = built(BusinessCentralKit(rounding=ROUND_HALF_EVEN), parity=ParityPolicy(net_tolerance_minor=tolerance))
    command, t_sign = approved_bill(s, "PO-B6", qty="0.5", price=1001, lines=(("SKU-1", "10", 1001),), received="0.5")
    if refused:  # 0.5 x 10.01 = 5.005: half-up 5.01 here, half-even 5.00 in Business Central
        assert code(lambda: s["wb"].execute(command, now_utc=t_sign)) == "ERP_TOTALS_DIFFER"
        return
    s["wb"].execute(command, now_utc=t_sign)
    findings = s["rec"].reconcile(now_utc=t_sign + timedelta(hours=1))
    assert [(f.kind, f.subledger_minor, f.external_gl_minor, f.blocking) for f in findings] == [
        ("ROUNDING_TOLERATED", 501, 500, False)
    ]


def test_a_new_document_that_cannot_be_read_back_is_neither_checked_nor_posted(built) -> None:
    kit, s = built(landing=LANDING_DIRECT)
    command, t_sign = approved_bill(s, "PO-B7")
    kit.transport.fail_the_read_after_the_next_write()
    outcome = s["wb"].execute(command, now_utc=t_sign)
    assert _alerts(s) == [("CREATE_NOT_VERIFIED", outcome.external_id), ("BILL_LEFT_STAGED", outcome.external_id)]
    assert not any(r.path.endswith("/Microsoft.NAV.post") for r in kit.transport.writes())
    assert s["erp"].find_by_origin(command.erp_external_ref)["status"] == "STAGED"


def test_a_created_answer_without_a_readable_id_is_an_unknown_outcome_settled_by_its_key(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-B8")
    kit.server.create_answer = "{}"
    with pytest.raises(LedgerOutcomeUnknown, match="its id could not be read"):
        s["wb"].execute(command, now_utc=t_sign)
    assert books(s, command) == ("PENDING_POST", "APPLYING")  # never a refusal: the write happened
    assert recover(s, t_sign) == {**NOTHING, "recovered_applied": 1}
    assert kit.documents_for(command.erp_external_ref) == 1


def test_a_created_id_business_central_then_cannot_show_is_flagged(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-B9")
    ghost = "0fffffff-0000-4000-8000-000000000fff"
    kit.server.create_answer = f'{{"id": "{ghost}"}}'
    outcome = s["wb"].execute(command, now_utc=t_sign)
    assert outcome.external_id == ghost
    assert _alerts(s) == [("CREATE_NOT_VERIFIED", ghost), ("READ_BACK_FAILED", ghost)]


def test_a_bill_without_a_vendor_invoice_number_is_refused_before_anything_is_sent(built) -> None:
    kit, s = built()
    command, _ = approved_bill(s, "PO-BA")
    sent = len(kit.transport.sent)
    blank = command.model_copy(update={"doc_number": "  "})
    assert code(lambda: s["erp"].create_document(blank, fencing_token=1)) == "NATURAL_KEY_MISSING"
    assert len(kit.transport.sent) == sent


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        (None, "Application_FieldValidationException"),
        ("Bad Request", "answered 400"),
        ('{"error": {"code": "not a token"}}', "answered 400"),
        ("[]", "answered 400"),
    ],
    ids=["bc-error", "plain-text", "odd-code", "not-an-object"],
)
def test_a_refusal_carries_business_centrals_code_only_when_it_is_a_plain_token(
    built, body: str | None, detail: str
) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-BB")
    kit.server.refuse_next_write, kit.server.refuse_next_write_with = body is None, body
    with pytest.raises(WritebackExecutionError) as refusal:
        s["wb"].execute(command, now_utc=t_sign)
    assert (refusal.value.code, refusal.value.detail.endswith(detail)) == ("ERP_REJECTED", True)
    assert books(s, command) == ("ABORTED", "CLEARED")


def test_without_a_currency_map_business_central_takes_the_iso_code(built) -> None:
    kit, s = built(master=MasterData(vendors=dict(MASTER.vendors), items=dict(MASTER.items)))
    command, t_sign = approved_bill(s, "PO-BC")
    s["wb"].execute(command, now_utc=t_sign)
    body = loads_exact(kit.transport.writes()[-1].body)
    assert (body["currencyCode"], "currencyId" in body) == ("USD", False)
    assert s["erp"].find_by_origin(command.erp_external_ref)["currency"] == "USD"


def test_the_tenant_goes_into_the_path_when_it_is_given(built) -> None:
    kit, s = built(BusinessCentralKit(tenant="cronus.com"))
    command, t_sign = approved_bill(s, "PO-BD")
    s["wb"].execute(command, now_utc=t_sign)
    path = f"/v2.0/cronus.com/{ENVIRONMENT}/api/v2.0/companies({COMPANY})/purchaseInvoices"
    assert kit.transport.writes()[-1].path == path


def test_a_429_is_waited_out_as_long_as_business_central_says(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-BE")
    kit.server.rate_limited_writes, kit.server.retry_after = 2, "5"
    s["wb"].execute(command, now_utc=t_sign)
    assert kit.sleeps == [5.0, 5.0]


# -- the natural key ---------------------------------------------------------------------------------------


def test_a_draft_po_carries_the_seam_number_and_is_found_after_a_lost_answer(built) -> None:
    kit, s = built()
    command = draft(s, "PO-BF")
    kit.lose_next_response()
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(command, now_utc=T0)
    assert recover(s, T0) == {**NOTHING, "recovered_applied": 1}
    order = kit.server.order("PO-BF")
    assert kit.documents_for(command.erp_external_ref) == 1
    assert (s["erp"].state.erp_po_id_of("PO-BF"), s["sub"].get_po_status("PO-BF")) == (order["id"], "OPEN")
    filters = [r.params["$filter"] for r in kit.transport.sent if "$filter" in r.params]
    assert filters[-1] == "number eq 'PO-BF'"


def test_a_vendor_invoice_number_with_a_quote_is_escaped_and_found_again(built) -> None:
    kit, s = built()
    open_po(s, "PO-BG", T0)
    staged = s["sub"].stage_three_way_match(invoice_proposal("PO-BG", "o'neil-7", "10"))
    _, command, t_sign, _ = approve(s, staged, T0)
    kit.lose_next_response()
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(command, now_utc=t_sign)
    assert recover(s, t_sign) == {**NOTHING, "recovered_applied": 1}
    filters = [r.params["$filter"] for r in kit.transport.sent if "$filter" in r.params]
    assert filters[-1] == "vendorInvoiceNumber eq 'O''NEIL-7'"  # sent and looked up as BC keeps it, quote doubled
    assert kit.documents_for(command.erp_external_ref) == 1


def test_a_live_bill_under_the_vendor_and_number_refuses_the_create_another_vendors_does_not(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-BH")
    kit.server.typed_invoice(VENDOR_B, "INV-PO-BH", 10_000)  # another vendor's invoice under the same number
    held_elsewhere = kit.server.typed_invoice(VENDOR_A, "INV-PO-BH", 10_000)
    s["erp"].state.bind(OTHER_ORIGIN, held_elsewhere, BILL, "CREATED")
    with pytest.raises(WritebackExecutionError) as refusal:
        s["wb"].execute(command, now_utc=t_sign)
    assert refusal.value.code == "DOC_NUMBER_TAKEN_IN_LEDGER"
    assert kit.server.count(BILL, f"{VENDOR_A.lower()}|INV-PO-BH") == 1  # nothing written next to it
    assert ("DOC_NUMBER_TAKEN_IN_LEDGER", held_elsewhere) in _alerts(s)


def test_a_cancelled_bill_does_not_hold_its_number(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-BZ")
    cancelled = kit.server.typed_invoice(VENDOR_A, command.doc_number, 10_000)
    key, origin = s["erp"]._natural_key(command), command.erp_external_ref
    assert s["erp"]._live_documents_under_key(origin, BILL, key) == [(cancelled, True)]  # live: it holds the number
    kit.server.void(cancelled)  # posted, then cancelled in Business Central
    assert s["erp"]._live_documents_under_key(origin, BILL, key) == []
    outcome = s["wb"].execute(command, now_utc=t_sign)
    assert outcome.applied and outcome.external_id != cancelled


def test_a_po_number_series_without_manual_numbers_refuses_the_draft(built) -> None:
    kit, s = built(BusinessCentralKit(manual_po_numbers=False))
    with pytest.raises(WritebackExecutionError, match="Application_DialogException") as refusal:
        s["wb"].execute(draft(s, "PO-BI"), now_utc=T0)
    assert refusal.value.code == "ERP_REJECTED"
    assert (kit.server.sets["purchaseOrders"], s["sub"].get_po_status("PO-BI")) == ({}, "DRAFT")


def test_a_po_number_business_central_does_not_keep_is_flagged(built) -> None:
    kit, s = built(BusinessCentralKit(keeps_po_numbers=False))
    outcome = s["wb"].execute(draft(s, "PO-BJ"), now_utc=T0)
    assert _alerts(s) == [("NATURAL_KEY_NOT_KEPT", outcome.external_id)]
    assert s["erp"].state.erp_po_id_of("PO-BJ") == outcome.external_id  # still bound and linked


def test_a_bill_typed_under_the_seams_invoice_number_is_a_duplicate_of_its_origin(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-BK")
    s["wb"].execute(command, now_utc=t_sign)
    kit.server.typed_invoice(VENDOR_A, "inv-po-bk", 10_000)  # typed by hand under the same vendor invoice number
    findings = s["rec"].reconcile(now_utc=t_sign + timedelta(hours=1))
    assert [(f.po_number, f.kind) for f in findings] == [("PO-BK", "DUPLICATE_ORIGIN")]
    assert s["sub"].is_po_locked("PO-BK")


def test_a_bill_business_central_made_from_an_order_reports_that_order(built) -> None:
    legacy = "0c000000-0000-4000-8000-00000000beef"
    master = MasterData(**{name: dict(getattr(MASTER, name)) for name in ("vendors", "items", "currencies")},
                        purchase_orders={"PO-LEGACY": legacy})  # fmt: skip
    kit, s = built(master=master)
    open_po(s, "PO-BL", T0)
    from_ours = kit.server.bill_from_order("PO-BL", 2_000)
    from_legacy = kit.server.typed_invoice(VENDOR_A, "L-1", 1_000, order={"id": legacy, "number": "105001"})
    from_unknown = kit.server.typed_invoice(VENDOR_A, "U-1", 1_000, order={"id": ITEM_1, "number": "104001"})
    typed_bare = kit.server.typed_invoice(VENDOR_A, "", 1_000)
    listed = {document["external_id"]: document["po_number"] for document in s["erp"].posted_bill_documents()}
    assert listed == {
        from_ours: "PO-BL",
        from_legacy: "PO-LEGACY",
        from_unknown: "business_central:po:104001",
        typed_bare: UNLINKED_PO,
    }


# -- statuses and amounts -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "expected"),
    [("In Review", "STAGED"), ("In_x0020_Review", "STAGED"), (" ", "STAGED"), ("_x0020_", "STAGED"),
     ("Paid", "POSTED"), ("Corrective", "POSTED"), ("Canceled", "VOIDED")],
)  # fmt: skip
def test_every_documented_status_reads_as_staged_posted_or_voided(built, status: str, expected: str) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-BM")
    outcome = s["wb"].execute(command, now_utc=t_sign)
    kit.server.invoice(outcome.external_id)["status"] = status
    assert s["erp"].find_by_origin(command.erp_external_ref)["status"] == expected


@pytest.mark.parametrize("status", ["Posted", "", None, ["Open"]])
def test_a_status_business_central_does_not_document_stops_the_read(built, status: object) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-BN")
    outcome = s["wb"].execute(command, now_utc=t_sign)
    kit.server.invoice(outcome.external_id)["status"] = status
    with pytest.raises(LedgerReadError, match="not one Business Central documents"):
        s["erp"].posted_bill_documents()


@pytest.mark.parametrize(
    ("field", "value"), [("totalTaxAmount", None), ("totalAmountIncludingTax", "11.00"), ("currencyCode", 7)]
)
def test_a_bill_whose_amounts_cannot_be_read_stops_the_listing(built, field: str, value: object) -> None:
    kit, s = built(master=MasterData(vendors=dict(MASTER.vendors), items=dict(MASTER.items)))
    command, t_sign = approved_bill(s, "PO-BO")
    outcome = s["wb"].execute(command, now_utc=t_sign)
    kit.server.invoice(outcome.external_id)[field] = value
    with pytest.raises(LedgerReadError, match="amounts unreadable"):
        s["erp"].posted_bill_documents()


@pytest.mark.parametrize(("bad_id", "match"), [("1/../9", "cannot go into a path"), ("1-2-3", "not a Business Central id")])
def test_an_id_that_is_not_a_business_central_guid_is_refused(built, bad_id: str, match: str) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-BP")
    outcome = s["wb"].execute(command, now_utc=t_sign)
    kit.server.sets["purchaseInvoices"][outcome.external_id]["id"] = bad_id
    with pytest.raises(LedgerReadError, match=match) as unsafe:
        s["erp"].posted_bill_documents()
    assert unsafe.value.code == "ERP_ID_UNSAFE"


def test_an_answer_about_another_document_is_a_failed_read(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-BQ")
    outcome = s["wb"].execute(command, now_utc=t_sign)
    kit.server.invoice(outcome.external_id)["id"] = VENDOR_B
    with pytest.raises(LedgerReadError, match="something other than"):
        s["erp"].find_by_origin(command.erp_external_ref)


# -- deleting a draft ---------------------------------------------------------------------------------------


def test_a_draft_is_deleted_with_the_etag_of_a_fresh_read(built) -> None:
    kit, s = built()
    command = draft(s, "PO-BR")
    outcome = s["wb"].execute(command, now_utc=T0)
    kit.server.touch("purchaseOrders", outcome.external_id)  # edited in BC after it was written: still a draft
    s["wb"].rollback_draft(command.idempotency_key, reason="PEDIDO_DUPLICADO", now_utc=T0)
    read, delete = kit.transport.sent[-2:]
    assert (read.method, read.headers["Data-Access-Intent"], delete.method) == ("GET", "ReadWrite", "DELETE")
    assert delete.headers == {"If-Match": 'W/"JzQ0O2Jw=="'}  # the ETag of version 2, read just before
    assert (kit.server.sets["purchaseOrders"], s["sub"].get_po_status("PO-BR")) == ({}, "CANCELLED")


def test_a_draft_edited_between_the_read_and_the_delete_is_not_deleted(built) -> None:
    kit, s = built()
    command = draft(s, "PO-BS")
    outcome = s["wb"].execute(command, now_utc=T0)
    kit.server.concurrent_edit_before_delete = True
    with pytest.raises(WritebackExecutionError, match="Request_EntityChanged") as refusal:
        s["wb"].rollback_draft(command.idempotency_key, reason="PEDIDO_DUPLICADO", now_utc=T0)
    assert refusal.value.code == "ERP_REJECTED"
    assert outcome.external_id in kit.server.sets["purchaseOrders"]
    assert s["sub"].get_po_status("PO-BS") == "OPEN"  # the refusal was definite: the PO is live again


@pytest.mark.parametrize("status", ["Open", "In Review"])
def test_a_draft_business_central_no_longer_calls_a_draft_is_not_deleted(built, status: str) -> None:
    kit, s = built()
    outcome = s["wb"].execute(draft(s, "PO-BT"), now_utc=T0)
    kit.server.sets["purchaseOrders"][outcome.external_id]["status"] = status  # released, or sent for approval
    assert code(lambda: s["erp"].unlink_draft(outcome.external_id)) == "NOT_A_DRAFT_IN_ERP"
    assert outcome.external_id in kit.server.sets["purchaseOrders"]


def test_a_draft_someone_already_deleted_in_business_central_is_cancelled_without_error(built) -> None:
    kit, s = built()
    command = draft(s, "PO-BU")
    outcome = s["wb"].execute(command, now_utc=T0)
    del kit.server.sets["purchaseOrders"][outcome.external_id]
    assert s["wb"].rollback_draft(command.idempotency_key, reason="BORRADA_EN_BC", now_utc=T0) == outcome.external_id
    assert s["sub"].get_po_status("PO-BU") == "CANCELLED"


@pytest.mark.parametrize(
    ("fault", "expected"),
    [("unreadable", "ERP_UNREADABLE"), ("garbled", "ERP_UNREADABLE"), ("auth", "ERP_AUTH_REJECTED"),
     ("no_etag", "ERP_ETAG_MISSING")],
)  # fmt: skip
def test_a_draft_that_cannot_be_read_first_is_not_deleted(built, fault: str, expected: str) -> None:
    kit, s = built()
    outcome = s["wb"].execute(draft(s, "PO-BV"), now_utc=T0)
    if fault == "unreadable":
        kit.fail_next_read()
    elif fault == "garbled":
        kit.server.garble_next_read = True
    elif fault == "auth":
        kit.server.reject_auth = 1
    else:
        kit.server.omit_etag = True
    assert code(lambda: s["erp"].unlink_draft(outcome.external_id)) == expected
    assert not any(r.method == "DELETE" for r in kit.transport.sent)


def test_a_binding_that_is_not_a_business_central_id_never_goes_into_a_url(built) -> None:
    kit, s = built()
    command = draft(s, "PO-BW")
    s["erp"].state.bind(command.erp_external_ref, "not_a_guid", DRAFT_PO, "CREATED")
    sent = len(kit.transport.sent)
    assert code(lambda: s["erp"].unlink_draft("not_a_guid")) == "ERP_ID_UNSAFE"
    assert len(kit.transport.sent) == sent


# -- paging ---------------------------------------------------------------------------------------------------


def test_the_invoice_list_is_read_page_by_page(built) -> None:
    kit, s = built(BusinessCentralKit(page_size=2))
    for index in range(5):
        command, t_sign = approved_bill(s, f"PO-P{index}", minutes=10 * index)
        s["wb"].execute(command, now_utc=t_sign)
    kit.transport.sent.clear()
    assert len(s["erp"].posted_bill_documents()) == 5
    pages = [r for r in kit.transport.sent if r.path == f"{COMPANY_PATH}/purchaseInvoices"]
    assert [r.params.get("$skiptoken") for r in pages] == [None, "2", "4"]
    assert {r.headers["Prefer"] for r in pages} == {"odata.maxpagesize=1000"}


@pytest.mark.parametrize(("fault", "match"), [("elsewhere", "points away"), ("repeat", "twice")])
def test_a_listing_that_is_not_one_snapshot_of_one_collection_is_refused(built, fault: str, match: str) -> None:
    kit, s = built(BusinessCentralKit(page_size=1))
    for index in range(2):
        command, t_sign = approved_bill(s, f"PO-Q{index}", minutes=10 * index)
        s["wb"].execute(command, now_utc=t_sign)
    if fault == "elsewhere":
        kit.server.next_link_path = f"{COMPANY_PATH}/vendors"
    else:
        kit.server.repeat_on_next_page = True
    with pytest.raises(LedgerReadError, match=match):
        s["erp"].posted_bill_documents()


@pytest.mark.parametrize(
    ("link_path", "followed"),
    [
        (f"/v2.0/0a0a0a0a-0000-4000-8000-000000000000/{ENVIRONMENT}/api/v2.0/companies({COMPANY.upper()})"
         "/purchaseInvoices", True),
        (f"/v2.0/sandbox/api/v2.0/companies({COMPANY})/purchaseInvoices", False),
    ],
    ids=["tenant-written-in", "another-environment"],
)  # fmt: skip
def test_a_next_link_is_followed_on_the_connectors_own_path(built, link_path: str, followed: bool) -> None:
    kit, s = built(BusinessCentralKit(page_size=1))
    for index in range(2):
        command, t_sign = approved_bill(s, f"PO-S{index}", minutes=10 * index)
        s["wb"].execute(command, now_utc=t_sign)
    kit.server.next_link_path = link_path
    kit.transport.sent.clear()
    if not followed:
        with pytest.raises(LedgerReadError, match="points away"):
            s["erp"].posted_bill_documents()
        return
    assert len(s["erp"].posted_bill_documents()) == 2
    assert [r.path for r in kit.transport.sent] == [f"{COMPANY_PATH}/purchaseInvoices"] * 2


def test_a_listing_that_never_ends_is_refused(built, monkeypatch) -> None:
    kit, s = built(BusinessCentralKit(page_size=1))
    for index in range(3):
        command, t_sign = approved_bill(s, f"PO-R{index}", minutes=10 * index)
        s["wb"].execute(command, now_utc=t_sign)
    monkeypatch.setattr(bc, "MAX_PAGES", 2)
    with pytest.raises(LedgerReadError, match="kept paging past 2 pages"):
        s["erp"].posted_bill_documents()


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ('{"value": {}}', "a page that cannot be read"),
        ('{"value": [7]}', "a page that cannot be read"),
        ('{"value": [], "@odata.nextLink": 7}', "is not a link"),
        ('{"value": [], "@odata.nextLink": "https://[::1/x"}', "cannot be read"),
        (f'{{"value": [], "@odata.nextLink": "https://h{COMPANY_PATH}/purchaseInvoices"}}', "points away"),
        (f'{{"value": [], "@odata.nextLink": "https://h{COMPANY_PATH}/purchaseInvoices?a=1&a=2"}}', "points away"),
        (f'{{"value": [], "@odata.nextLink": "https://h{COMPANY_PATH}/purchaseInvoices?token"}}', "points away"),
    ],
    ids=["value-not-a-list", "row-not-an-object", "link-not-text", "link-unreadable", "no-query", "repeated-name",
         "name-without-value"],
)  # fmt: skip
def test_a_page_that_cannot_be_read_is_a_failed_read(built, monkeypatch, body: str, match: str) -> None:
    kit, s = built()
    _answer_pages(monkeypatch, kit, body)
    with pytest.raises(LedgerReadError, match=match):
        s["erp"].posted_bill_documents()


def test_a_next_link_keeps_a_plus_sign_as_it_was_sent(built, monkeypatch) -> None:
    kit, s = built()
    link = f"https://h{COMPANY_PATH}/purchaseInvoices?$skiptoken=a+b%2Bc"
    _answer_pages(monkeypatch, kit, f'{{"value": [], "@odata.nextLink": "{link}"}}', '{"value": []}')
    assert s["erp"].posted_bill_documents() == []
    assert kit.transport.sent[-1].params == {"$skiptoken": "a+b+c"}


def test_a_collection_that_is_not_there_is_a_failed_read_never_an_empty_ledger(built) -> None:
    kit, s = built(company_id="c0a1b2c3-0000-4000-8000-0000000000ff")  # a company this tenant does not have
    with pytest.raises(LedgerReadError, match="a page that cannot be read"):
        s["erp"].posted_bill_documents()


# -- construction -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bad", "match"),
    [({"company_id": "CRONUS"}, "company's GUID"), ({"environment": "prod/../x"}, "plain names"),
     ({"tenant": "a b"}, "plain names"), ({"min_recovery_age_seconds": 600}, "above 600")],
)  # fmt: skip
def test_the_connector_refuses_what_it_cannot_put_in_a_path_or_wait_out(bad: dict, match: str) -> None:
    kit = BusinessCentralKit()
    options = {"transport": kit.transport, "state": ":memory:", "master": MASTER, "company_id": COMPANY,
               "environment": ENVIRONMENT, "min_recovery_age_seconds": 601}  # fmt: skip
    with pytest.raises(ValueError, match=match):
        BusinessCentralConnector(**{**options, **bad})


def test_the_capabilities_claim_only_what_the_documentation_says() -> None:
    caps = BUSINESS_CENTRAL_CAPABILITIES
    assert (caps.supports_optimistic_etag, caps.supports_draft_delete, caps.supports_bill_staging) == (True, True, True)
    assert (caps.supports_native_fencing, caps.supports_unique_origin_key) == (False, False)
    assert (caps.supports_retry_idempotency_key, caps.supports_native_po_link) == (False, False)
    assert {"PO_NUMBER_NEEDS_MANUAL_NOS", "SEVERAL_LINES_IN_ONE_DEEP_INSERT", "RECOVERY_AGE_ABOVE_THE_ABORT"} <= set(
        caps.gap_codes()
    )
    assert caps.min_recovery_age_seconds > bc.REQUEST_ABORT_SECONDS
