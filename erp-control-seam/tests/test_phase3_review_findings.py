"""What the two independent reviews of the three Wave-1 connectors found (commit 6cbbc81), each pinned by a test.

Code review: a bill an accountant had typed was written a second time (Xero) or adopted as the seam's own
(Business Central); a create whose answer was lost could read as "not there" once a refused revision
shared its key (QuickBooks). One rule now holds for every ledger without an origin key: a document under
the natural key is taken for this connector's write only after a create of that origin went out
unrefused, and before the first send a live one is refused (DOC_NUMBER_TAKEN_IN_LEDGER).

Security review: a narrow JSON export that blows up into a wide table; listings and answers with no
bound; what the ERP says stored in alerts without a limit; a PO number that is a path segment; a
continuation link that changes the query; a delete trusted to an id the ERP answered; a weak salt.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from erp_control_seam.adapters.level0.canonical import open_canonical
from erp_control_seam.adapters.level0.contract import Level0Error, Level0Options, Level0Sources
from erp_control_seam.adapters.level0.netsuite import NetSuiteSavedSearchNormalizer
from erp_control_seam.adapters.level0.p2p_assertions import run_p2p_assertions
from erp_control_seam.adapters.level0.parsing import MAX_COLUMNS, read_source
from erp_control_seam.adapters.level0.xero import XeroBillExportNormalizer
from erp_control_seam.adapters.live.base import BILL
from erp_control_seam.adapters.live.business_central import BusinessCentralConnector
from erp_control_seam.adapters.live.jsonwire import dumps_exact
from erp_control_seam.adapters.live.state import ConnectorState
from erp_control_seam.adapters.live.transport import HttpRequest, HttpResponse, TransportError
from erp_control_seam.adapters.port import LedgerOutcomeUnknown, LedgerReadError, WritebackExecutionError

from fakes.business_central import COMPANY, ENVIRONMENT, HOST, MASTER, VENDOR_B, BusinessCentralKit
from fakes.quickbooks import QuickBooksKit
from fakes.xero import CONTACT_A, CONTACT_B, XeroKit
from ledger_flows import approved_bill, code, draft
from stack import T0, close_stack, make_stack

NETSUITE = Path(__file__).parent / "fixtures" / "level0" / "netsuite"


@pytest.fixture()
def conn():
    connection = open_canonical(":memory:")
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture()
def stacks():
    built = []

    def build(kit):
        stack = make_stack(None, erp_factory=kit.make_erp)
        built.append(stack)
        return stack

    yield build
    for stack in built:
        close_stack(stack)


def _level0_code(action) -> str:
    with pytest.raises(Level0Error) as refusal:
        action()
    return refusal.value.code


# -- Level 0 -------------------------------------------------------------------------------------------------


def test_an_export_wider_than_any_ledger_export_is_refused_before_its_rows_are_built(tmp_path: Path) -> None:
    wide_csv = tmp_path / "wide.csv"
    wide_csv.write_text(",".join(f"c{n}" for n in range(MAX_COLUMNS + 1)) + "\n", encoding="utf-8")
    assert _level0_code(lambda: read_source(wide_csv)) == "SOURCE_TOO_WIDE"
    narrow_but_many_keys = tmp_path / "keys.json"  # each record one key: the union is the table's width
    narrow_but_many_keys.write_text(json.dumps([{f"k{n}": 1} for n in range(MAX_COLUMNS + 1)]), encoding="utf-8")
    assert _level0_code(lambda: read_source(narrow_but_many_keys)) == "SOURCE_TOO_WIDE"


def test_an_export_without_a_column_an_assertion_needs_makes_it_not_evaluable(conn: sqlite3.Connection) -> None:
    overrides = {
        "receipt_lines": {"po_key": "Not In This Export"},
        "adjustment_lines": {"reason": "Not In This Export"},
    }
    sources = Level0Sources(
        po_lines=NETSUITE / "po_lines.csv", receipt_lines=NETSUITE / "receipt_lines.csv",
        bill_lines=NETSUITE / "bill_lines.csv", adjustment_lines=NETSUITE / "adjustment_lines.csv",
    )  # fmt: skip
    NetSuiteSavedSearchNormalizer(Level0Options(date_format="MDY", column_overrides=overrides)).normalize(sources, conn)
    results = run_p2p_assertions(conn, in_scope_from="2026-11-01")
    reasons = {name: (result.status, result.reason) for name, result in results.items() if result.status != "VIOLATIONS"}
    assert reasons == {
        "P2P_2_BILLED_OVER_RECEIVED": ("NOT_EVALUABLE", "NO_COLUMN:receipt_lines.po_key"),
        "P2P_4_SPLIT_ORDERS": ("NOT_EVALUABLE", "NO_APPROVAL_THRESHOLD"),  # none given here
        "P2P_5_RECEIPT_WITHOUT_BACKING": ("NOT_EVALUABLE", "NO_COLUMN:receipt_lines.po_key"),
        "P2P_6_ADJUSTMENT_WITHOUT_BACKING": ("NOT_EVALUABLE", "NO_COLUMN:adjustment_lines.reason"),
        "P2P_7_PRICE_OVER_AGREEMENT": ("NOT_EVALUABLE", "NO_SOURCE:agreed_prices"),
        "P2P_8_OFF_CONTRACT_PURCHASE": ("NOT_EVALUABLE", "NO_SOURCE:agreed_prices"),
        "P2P_9_APPROVAL_LATENCY": ("NOT_EVALUABLE", "NO_SOURCE:approval_steps"),
    }


def test_what_a_rejection_repeats_of_the_file_can_never_run_as_a_formula(conn: sqlite3.Connection, tmp_path: Path) -> None:
    bills = tmp_path / "bills.csv"
    bills.write_text(
        "Internal ID,Date,Reference No.,Name: Internal ID,Amount,Currency\n=HYPERLINK(1),not a date,INV-1,501,1.00,USD\n",
        encoding="utf-8",
    )
    NetSuiteSavedSearchNormalizer(Level0Options(date_format="MDY")).normalize(Level0Sources(bill_lines=bills), conn)
    assert conn.execute("SELECT document_key, code FROM l0_rejections").fetchall() == [
        ("'=HYPERLINK(1)", "DATE_UNREADABLE")
    ]


def test_a_salt_of_one_byte_repeated_is_no_secret(conn: sqlite3.Connection) -> None:
    weak = lambda: Level0Options(date_format="DMY", vendor_column_holds="name", vendor_salt=b"0" * 16)  # noqa: E731
    assert _level0_code(weak) == "ANONYMIZATION_SALT_REQUIRED"
    unknown = lambda: Level0Options(date_format="DMY", person_column_holds="initials")  # noqa: E731
    assert _level0_code(unknown) == "VENDOR_KEYING_UNKNOWN"


def test_a_separator_inside_a_cell_cannot_merge_two_xero_bills(conn: sqlite3.Connection, tmp_path: Path) -> None:
    header = "ContactName,InvoiceNumber,InvoiceDate,LineAmount,Currency,Status"
    bills = tmp_path / "bills.csv"
    bills.write_text(
        f"{header}\nAcme,INV-1|19/11/2026,19/11/2026,10.00,AUD,Awaiting Payment\n"
        "Acme,INV-1,19/11/2026,10.00,AUD,19/11/2026|Awaiting Payment\n",
        encoding="utf-8",
    )
    options = Level0Options(date_format="DMY", vendor_column_holds="name", vendor_salt=b"xero-review-salt-0123")
    XeroBillExportNormalizer(options).normalize(Level0Sources(bill_lines=bills), conn)
    assert conn.execute("SELECT COUNT(DISTINCT bill_key) FROM l0_bill_lines").fetchone() == (2,)


# -- the notebook and what it keeps ------------------------------------------------------------------------------


def test_an_alert_keeps_one_short_line_of_what_the_erp_said() -> None:
    state = ConnectorState(":memory:", connector="review")
    try:
        state.raise_alert("SOMETHING", "r" * 500, "first line\nsecond line" + "x" * 1_000)
        ((alert, reference, detail),) = state.alerts()
    finally:
        state.close()
    assert alert == "SOMETHING" and len(reference) == 80 and len(detail) == 300
    assert "\n" not in detail and detail.startswith("first line second line")


def test_a_definite_refusal_takes_back_the_sent_mark_and_an_unknown_outcome_keeps_it(stacks) -> None:
    kit = XeroKit()
    s = stacks(kit)
    refused, t_sign = approved_bill(s, "PO-R1")
    kit.refuse_next_write(refused)
    assert code(lambda: s["wb"].execute(refused, now_utc=t_sign)) == "ERP_REJECTED"
    assert s["erp"].state.intent(refused.erp_external_ref).sent is False  # it can own no document
    lost, t_lost = approved_bill(s, "PO-R2")
    kit.stall_next_write()
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(lost, now_utc=t_lost)
    assert s["erp"].state.intent(lost.erp_external_ref).sent is True  # it may still land


# -- the connectors ----------------------------------------------------------------------------------------------


def test_a_po_number_of_dots_alone_is_refused_before_anything_is_sent(stacks) -> None:
    kit = XeroKit()
    s = stacks(kit)  # the seam's own contract already refuses "." and ".." (three characters at least)
    assert code(lambda: s["wb"].execute(draft(s, "..."), now_utc=T0)) == "PO_NUMBER_NOT_A_PATH"
    assert kit.transport.sent == []


@pytest.mark.parametrize("make_kit", [BusinessCentralKit, XeroKit, QuickBooksKit], ids=["bc", "xero", "qbo"])
def test_a_listing_longer_than_a_listing_may_hold_is_refused(stacks, monkeypatch, make_kit) -> None:
    kit = make_kit()
    s = stacks(kit)
    module = type(s["erp"]).__module__
    monkeypatch.setattr(f"{module}.MAX_LISTED_DOCUMENTS", 1)
    for n in range(2):
        if isinstance(kit, BusinessCentralKit):
            kit.server.typed_invoice(VENDOR_B, f"HAND-{n}", 1_000)
        elif isinstance(kit, XeroKit):
            kit.server.hand_entry(CONTACT_B, f"HAND-{n}", 1_000)
        else:
            kit.server.typed_bill(1_000, DocNumber=f"HAND-{n}")
    with pytest.raises(LedgerReadError, match="scope the listing"):
        s["erp"].posted_bill_documents()


class _OnePage:
    """An ERP that answers one page whose continuation link drops the filter it was asked."""

    def __init__(self) -> None:
        self.sent: list[HttpRequest] = []

    def send(self, request: HttpRequest) -> HttpResponse:
        self.sent.append(request)
        link = f"{HOST}/v2.0/{ENVIRONMENT}/api/v2.0/companies({COMPANY})/purchaseInvoices?$skiptoken=1"
        return HttpResponse(200, {"Content-Type": "application/json"}, dumps_exact({"value": [], "@odata.nextLink": link}))


def test_a_continuation_link_that_changes_the_query_stops_the_read() -> None:
    erp = BusinessCentralConnector(transport=_OnePage(), state=":memory:", master=MASTER, company_id=COMPANY,
                                   environment=ENVIRONMENT, min_recovery_age_seconds=900)  # fmt: skip
    try:
        with pytest.raises(LedgerReadError, match="changed the query"):
            erp._collection(BILL, {"$filter": "vendorInvoiceNumber eq 'INV-1'"})
    finally:
        erp.close()


def test_business_central_deletes_only_a_document_that_carries_what_it_just_sent(stacks) -> None:
    kit = BusinessCentralKit()
    s = stacks(kit)
    command, t_sign = approved_bill(s, "PO-R3")
    someone_elses = kit.server.typed_invoice(VENDOR_B, "OTHER-1", 5_000)
    kit.server.invoice(someone_elses)["status"] = "Draft"  # a draft another user is preparing
    kit.server.create_answer = dumps_exact({"id": someone_elses})  # the create answers with that draft's id
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(command, now_utc=t_sign)
    assert someone_elses in kit.server.sets["purchaseInvoices"]  # not deleted on the word of an answer
    assert ("CREATE_NOT_UNDONE", someone_elses) in [(alert, ref) for alert, ref, _ in s["erp"].state.alerts()]


def test_the_httpx_transport_refuses_redirects_and_cuts_an_answer_off_at_its_limit() -> None:
    httpx = pytest.importorskip("httpx")
    from erp_control_seam.adapters.live.httpx_transport import HttpxTransport

    def handler(request):
        return httpx.Response(200, content=b"x" * 100)

    redirecting = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://erp.invalid", follow_redirects=True)
    with redirecting, pytest.raises(ValueError, match="redirects"):
        HttpxTransport(redirecting)
    with httpx.Client(transport=httpx.MockTransport(handler), base_url="https://erp.invalid") as client:
        assert HttpxTransport(client, max_response_bytes=100).send(HttpRequest("GET", "/a")).body == "x" * 100
        with pytest.raises(TransportError) as cut:
            HttpxTransport(client, max_response_bytes=99).send(HttpRequest("GET", "/a"))
    assert cut.value.request_sent is True


def test_a_number_taken_between_the_check_and_the_send_is_refused_and_leaves_no_sent_mark(stacks) -> None:
    kit = QuickBooksKit()
    s = stacks(kit)
    command, t_sign = approved_bill(s, "PO-R5")
    twin = kit.server.typed_bill(1_000, vendor="57", DocNumber=command.doc_number)  # typed a moment ago
    kit.server.query_lag = 2  # both lookups before the send miss it; QuickBooks itself refuses the number (6140)
    assert code(lambda: s["wb"].execute(command, now_utc=t_sign)) == "DOC_NUMBER_TAKEN_IN_LEDGER"
    assert s["erp"].state.intent(command.erp_external_ref).sent is False  # the refused create owns nothing
    assert list(kit.server.entities["Bill"]) == [twin]


def test_a_connector_given_a_notebook_leaves_it_open_when_it_closes(stacks) -> None:
    kit = XeroKit()
    notebook = ConnectorState(":memory:", connector="xero")
    try:
        kit.make_erp(notebook).close()
        notebook.raise_alert("STILL_OPEN", "here", "the connector did not close what it did not open")
        assert [alert for alert, _, _ in notebook.alerts()] == ["STILL_OPEN"]
    finally:
        notebook.close()


def test_without_a_bill_export_the_duplicate_check_is_not_evaluable(conn: sqlite3.Connection) -> None:
    NetSuiteSavedSearchNormalizer(Level0Options(date_format="MDY")).normalize(
        Level0Sources(po_lines=NETSUITE / "po_lines.csv"), conn
    )
    duplicates = run_p2p_assertions(conn, in_scope_from="2026-11-01")["P2P_1_DUPLICATE_VENDOR_INVOICE"]
    assert (duplicates.status, duplicates.reason) == ("NOT_EVALUABLE", "NO_SOURCE:bill_lines")


def test_a_bill_someone_typed_never_stands_in_for_a_write_that_did_not_land(stacks) -> None:
    kit = XeroKit()
    s = stacks(kit)
    command, t_sign = approved_bill(s, "PO-R6")
    kit.stall_next_write()  # the create goes out and never lands
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(command, now_utc=t_sign)
    twin = kit.server.hand_entry(CONTACT_A, command.doc_number, 10_000)  # an accountant's bill, not this app's
    listed = {document["external_id"]: document["origin_ref"] for document in s["erp"].posted_bill_documents()}
    assert listed[twin] is None  # an orphan for reconciliation, never the seam's own bill
    assert s["erp"].state.binding(command.erp_external_ref) is None


# -- the review of the fix (2fd0713) ------------------------------------------------------------------------------


def test_a_retry_after_an_unknown_create_still_refuses_a_bill_someone_typed(stacks) -> None:
    kit = XeroKit()
    s = stacks(kit)
    command, t_sign = approved_bill(s, "PO-R8")
    kit.stall_next_write()  # the create goes out and never lands: sent, outcome unknown
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(command, now_utc=t_sign)
    twin = kit.server.hand_entry(CONTACT_A, command.doc_number, 10_000)  # Xero shows it is not this app's
    puts = sum(1 for r in kit.transport.sent if r.method == "PUT" and r.path.endswith("/Invoices"))
    assert code(lambda: s["erp"].create_document(command, fencing_token=10**6)) == "DOC_NUMBER_TAKEN_IN_LEDGER"
    assert sum(1 for r in kit.transport.sent if r.method == "PUT" and r.path.endswith("/Invoices")) == puts
    assert [bill["InvoiceID"] for bill in kit.server.bills()] == [twin]


@pytest.mark.parametrize("make_kit", [BusinessCentralKit, XeroKit], ids=["bc", "xero"])
def test_a_retry_refuses_a_key_another_origin_holds_now(stacks, make_kit) -> None:
    kit = make_kit()
    s = stacks(kit)
    first, t_sign = approved_bill(s, "PO-R9")
    kit.stall_next_write()  # the first create goes out and never lands
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(first, now_utc=t_sign)
    revision = first.model_copy(update={"erp_external_ref": "NARVI:bill-00000000000000cc"})  # same vendor and number
    held = s["erp"].create_document(revision, fencing_token=1)
    assert code(lambda: s["erp"].create_document(first, fencing_token=10**6)) == "DOC_NUMBER_TAKEN_IN_LEDGER"
    assert s["erp"].state.binding_of(held).origin_ref == revision.erp_external_ref


def test_a_draft_number_xero_holds_is_refused_before_the_put(stacks) -> None:
    kit = XeroKit()
    s = stacks(kit)
    kit.server.hand_po(CONTACT_B, "PO-R4", 1_000)  # another supplier's PO under the seam's number
    with pytest.raises(WritebackExecutionError) as refusal:
        s["wb"].execute(draft(s, "PO-R4"), now_utc=T0)
    assert refusal.value.code == "DOC_NUMBER_TAKEN_IN_LEDGER"
    assert not any(request.method == "PUT" for request in kit.transport.sent)
