"""What is NetSuite's own: the bill made from its PO, staging, tax, rounding, 429, refusals, paging, duplicates.

Everything runs against tests/fakes/netsuite.py through an injected transport: no network, no credentials.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import ROUND_HALF_EVEN, Decimal

import pytest

from erp_control_seam.adapters.live.base import LANDING_DIRECT, MasterData
from erp_control_seam.adapters.live.netsuite import SUITEQL
from erp_control_seam.adapters.live.origin import encode_origin
from erp_control_seam.adapters.port import LedgerOutcomeUnknown, LedgerReadError, ParityPolicy, WritebackExecutionError
from erp_control_seam.ledger_parity import ledger_findings

from fakes.netsuite import MASTER, NetSuiteKit
from ledger_flows import approved_bill, books, code, draft
from stack import T0, close_stack, invoice_proposal, make_stack, post_bill, receive


@pytest.fixture()
def built():
    """Build a stack over a fake NetSuite; every stack built is closed at the end."""
    stacks = []

    def build(kit: NetSuiteKit | None = None, **options: object):
        kit = kit or NetSuiteKit()
        stack = make_stack(None, erp_factory=lambda db: kit.make_erp(db, **options))
        stacks.append(stack)
        return kit, stack

    yield build
    for stack in stacks:
        close_stack(stack)


def _only_bill(kit: NetSuiteKit) -> dict:
    (bill,) = kit.server.records["vendorBill"].values()
    return bill


def test_the_bill_is_made_from_its_po_and_lands_pending_approval(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-N1")
    outcome = s["wb"].execute(command, now_utc=t_sign)
    bill = _only_bill(kit)
    po_id = s["erp"].state.erp_po_id_of("PO-N1")
    assert (bill["id"], bill["externalId"], bill["tranId"]) == (
        outcome.external_id,
        encode_origin(command.erp_external_ref),
        "INV-PO-N1",
    )
    assert bill["createdFrom"] == {"id": po_id} and bill["approvalStatus"] == {"id": "1"}
    (document,) = s["erp"].posted_bill_documents()
    assert (document["status"], document["po_number"], document["amount_minor"]) == ("STAGED", "PO-N1", 10_000)
    assert s["rec"].reconcile(now_utc=t_sign + timedelta(hours=1)) == []  # a staged bill counts as written


def test_a_bill_that_posts_when_asked_to_stage_is_flagged(built) -> None:
    kit, s = built(NetSuiteKit(honours_approval_status=False))
    command, t_sign = approved_bill(s, "PO-N2")
    outcome = s["wb"].execute(command, now_utc=t_sign)
    assert s["erp"].state.alerts() == [
        ("BILL_POSTED_NOT_STAGED", outcome.external_id, "asked to stage it; the ledger posted it")
    ]
    assert s["erp"].find_by_origin(command.erp_external_ref)["status"] == "POSTED"


def test_a_direct_bill_freezes_its_tax_and_an_edit_of_it_locks_the_po(built) -> None:
    kit, s = built(NetSuiteKit(tax_rate=Decimal("0.10")), landing=LANDING_DIRECT)
    command, t_sign = approved_bill(s, "PO-N3")
    outcome = s["wb"].execute(command, now_utc=t_sign)
    document = s["erp"].find_by_origin(command.erp_external_ref)
    assert (document["status"], document["amount_minor"], document["tax_amount_minor"]) == ("POSTED", 10_000, 1_000)
    assert (document["gross_amount_minor"], document["tax_baseline_minor"]) == (11_000, 1_000)
    assert s["rec"].reconcile(now_utc=t_sign + timedelta(hours=1)) == []

    kit.server.edit_tax(outcome.external_id, 900)  # someone changes the tax in NetSuite after it posted
    findings = s["rec"].reconcile(now_utc=t_sign + timedelta(hours=2))
    assert [(f.kind, f.subledger_minor, f.external_gl_minor, f.blocking) for f in findings] == [
        ("EXTERNAL_TAX_EDIT", 1_000, 900, True)
    ]
    assert s["sub"].is_po_locked("PO-N3")


@pytest.mark.parametrize(
    ("tolerance", "kind", "locked"),
    [(0, "EXTERNAL_VOID_OR_EDIT", True), (1, "ROUNDING_TOLERATED", False)],
    ids=["exact", "one-cent-allowed"],
)
def test_a_cent_of_rounding_is_reported_and_allowed_only_within_the_tolerance(
    built, tolerance: int, kind: str, locked: bool
) -> None:
    kit, s = built(NetSuiteKit(rounding=ROUND_HALF_EVEN), parity=ParityPolicy(net_tolerance_minor=tolerance))
    command, t_sign = approved_bill(s, "PO-N4", qty="0.5", price=1001, lines=(("SKU-1", "10", 1001),), received="0.5")
    s["wb"].execute(command, now_utc=t_sign)  # 0.5 x 10.01 = 5.005: half-up 5.01 here, half-even 5.00 in NetSuite
    findings = s["rec"].reconcile(now_utc=t_sign + timedelta(hours=1))
    assert [(f.kind, f.subledger_minor, f.external_gl_minor, f.delta_minor) for f in findings] == [(kind, 501, 500, 1)]
    assert s["sub"].is_po_locked("PO-N4") is locked


def test_a_429_is_waited_out_as_long_as_it_says_or_doubling_when_it_says_nothing(built) -> None:
    kit, s = built()
    first, t_first = approved_bill(s, "PO-N5")
    kit.server.rate_limited = 2  # what NetSuite documents: 429, no Retry-After
    s["wb"].execute(first, now_utc=t_first)
    kit.server.rate_limited, kit.server.retry_after = 1, "7"
    second, t_second = approved_bill(s, "PO-N6", minutes=10)
    s["wb"].execute(second, now_utc=t_second)
    assert kit.sleeps == [1.0, 2.0, 7.0]


def test_a_429_that_does_not_end_gives_the_reservation_back(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-N7")
    kit.server.rate_limited_writes = 10
    assert code(lambda: s["wb"].execute(command, now_utc=t_sign)) == "ERP_RATE_LIMITED"
    assert books(s, command) == ("ABORTED", "CLEARED") and kit.sleeps == [1.0, 2.0, 4.0]
    assert kit.server.records["vendorBill"] == {}


def _break_the_next_read(kit: NetSuiteKit, fault: str) -> None:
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
def test_a_create_that_cannot_read_the_ledger_first_sends_nothing_and_says_why(built, fault: str, expected: str) -> None:
    kit, s = built()
    command, _ = approved_bill(s, "PO-N8")
    _break_the_next_read(kit, fault)
    assert code(lambda: s["erp"].create_document(command, fencing_token=1)) == expected
    assert kit.transport.writes()[-1].path.endswith("/purchaseOrder")  # the draft PO's create is the last write
    assert kit.server.records["vendorBill"] == {}


@pytest.mark.parametrize("fault", ["auth", "unreachable", "rate_limit"])
def test_a_ledger_that_cannot_be_read_stops_the_seam_before_it_takes_anything(built, fault: str) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-N8")
    _break_the_next_read(kit, fault)
    with pytest.raises(LedgerReadError):
        s["wb"].execute(command, now_utc=t_sign)
    assert books(s, command) == (None, "CLEARED")
    assert s["audit"].claim_token(command.idempotency_key) is None


def test_a_write_that_never_left_gives_the_reservation_back(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-NF")
    kit.transport.unreachable_next_write()
    assert code(lambda: s["wb"].execute(command, now_utc=t_sign)) == "ERP_UNREACHABLE"
    assert books(s, command) == ("ABORTED", "CLEARED")
    assert kit.server.records["vendorBill"] == {}


def test_a_server_error_on_the_write_leaves_the_outcome_unknown(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-N9")
    kit.server.server_errors = 1
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(command, now_utc=t_sign)
    assert books(s, command) == ("PENDING_POST", "APPLYING")


def test_nothing_is_written_without_master_data(built) -> None:
    kit, s = built(master=MasterData(vendors={}, items=dict(MASTER.items), currencies=dict(MASTER.currencies)))
    assert code(lambda: s["wb"].execute(draft(s, "PO-NA"), now_utc=T0)) == "MASTER_DATA_UNMAPPED"
    assert kit.transport.writes() == []


def test_a_bill_for_a_po_netsuite_never_saw_is_not_written(built) -> None:
    kit, s = built()
    receive(s, "PO-NB", 10)  # the PO exists in the subledger only
    staged = s["sub"].stage_three_way_match(invoice_proposal("PO-NB", "INV-NB", "10"))
    with pytest.raises(WritebackExecutionError, match="not created through this connector") as refusal:
        post_bill(s, staged, T0)
    assert refusal.value.code == "MASTER_DATA_UNMAPPED"
    assert kit.transport.writes() == []


def test_suiteql_is_read_page_by_page(built) -> None:
    kit, s = built(NetSuiteKit(page_size=2))
    for index in range(5):
        command, t_sign = approved_bill(s, f"PO-P{index}", minutes=10 * index)
        s["wb"].execute(command, now_utc=t_sign)
    kit.transport.sent.clear()
    assert len(s["erp"].posted_bill_documents()) == 5
    assert sum(1 for request in kit.transport.sent if request.path == SUITEQL) == 3


def test_a_second_bill_under_one_external_id_is_reported(built) -> None:
    kit, s = built(NetSuiteKit(unique_external_ids=False))
    command, t_sign = approved_bill(s, "PO-NC")
    s["wb"].execute(command, now_utc=t_sign)
    create = next(r for r in kit.transport.writes() if r.path.endswith("!transform/vendorBill"))
    kit.server.handle(create)  # the same write lands a second time
    findings = s["rec"].reconcile(now_utc=t_sign + timedelta(hours=1))
    assert [(f.po_number, f.kind) for f in findings] == [("PO-NC", "DUPLICATE_ORIGIN")]
    assert s["sub"].is_po_locked("PO-NC")


def test_a_draft_someone_already_deleted_in_netsuite_is_cancelled_without_error(built) -> None:
    kit, s = built()
    command = draft(s, "PO-ND")
    outcome = s["wb"].execute(command, now_utc=T0)
    del kit.server.records["purchaseOrder"][outcome.external_id]
    assert s["wb"].rollback_draft(command.idempotency_key, reason="BORRADA_EN_NETSUITE", now_utc=T0) == (
        outcome.external_id
    )
    assert s["sub"].get_po_status("PO-ND") == "CANCELLED"


def test_a_draft_with_a_bill_is_not_deleted(built) -> None:
    kit, s = built()
    command = draft(s, "PO-NE")
    outcome = s["wb"].execute(command, now_utc=T0)
    kit.server.loose_entry("PO-NE", 1_000)  # someone billed it in NetSuite: the draft has a dependent
    assert code(lambda: s["erp"].unlink_draft(outcome.external_id)) == "ERP_REJECTED"
    assert outcome.external_id in kit.server.records["purchaseOrder"]
    assert ledger_findings(s["sub"], s["erp"])[0].kind == "ORPHAN_GL_ENTRY"
