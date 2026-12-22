"""What keeps a ledger without fencing from turning a late write into a silent double payment.

Found by the design review before any connector was written (2026-11-19):

- reconciliation reads ONE listing of the ledger, so every comparison sees the same moment, and a
  second document for one origin is reported on its own (`DUPLICATE_ORIGIN`);
- a bill the ledger holds that this side had not reserved is recorded as the ledger holds it, and
  if recording it breaks a limit the PO is locked and autonomy taken away until a signed unlock;
- recovery sets aside an item it cannot read and goes on with the others, and refuses to run
  before the age the ledger declares.

They are exercised here against the ERP double, wrapped where a fault cannot happen in the double.
"""

from __future__ import annotations

import dataclasses
from datetime import timedelta

import pytest

from erp_control_seam.adapters.port import ConnectorCapabilities, LedgerReadError, WritebackExecutionError
from erp_control_seam.charter import TIER_T1, TIER_T2
from erp_control_seam.erp_double import SIMULATED_CAPABILITIES, SimulatedExternalERP, SimulatedTimeoutAfterCommit
from erp_control_seam.ledger_parity import ledger_findings
from erp_control_seam.proofs import sign_unlock
from erp_control_seam.reconciler import BidirectionalReconciler
from erp_control_seam.wire import LedgerOperation

from stack import T0, Stack, approve, close_stack, invoice_proposal, make_stack, post_bill, receive

DRAFT = LedgerOperation.CREATE_DRAFT_PO
NOTHING = {"recovered_applied": 0, "reopened_pending": 0, "expired": 0}


@pytest.fixture()
def s():
    stack = make_stack(None)
    try:
        yield stack
    finally:
        close_stack(stack)


def _code(action) -> str:
    with pytest.raises(WritebackExecutionError) as refusal:
        action()
    return refusal.value.code


class _ListsTheFirstBillTwice:
    """A ledger that lists its first bill twice, under two ids: what a write that landed twice looks like."""

    def __init__(self, erp: SimulatedExternalERP) -> None:
        self._erp = erp
        self.capabilities = erp.capabilities

    def find_by_origin(self, origin_ref: str):
        return self._erp.find_by_origin(origin_ref)

    def posted_bill_documents(self):
        listing = self._erp.posted_bill_documents()
        return [*listing, {**listing[0], "external_id": f"{listing[0]['external_id']}-BIS"}] if listing else listing


class _RepeatsARow(_ListsTheFirstBillTwice):
    """A ledger whose paged listing returns the same row twice: one document, not two."""

    def posted_bill_documents(self):
        listing = self._erp.posted_bill_documents()
        return [*listing, dict(listing[0])]


class _ListingOnly(_ListsTheFirstBillTwice):
    """A ledger that answers the listing and refuses any lookup by origin."""

    def find_by_origin(self, origin_ref: str):
        raise AssertionError(f"reconciliation looked up {origin_ref} instead of reading its one listing")

    def posted_bill_documents(self):
        return self._erp.posted_bill_documents()


class _ListsWhatWasVoided(_ListsTheFirstBillTwice):
    """A ledger whose listing also returns the bills that were voided, with their voided status."""

    def __init__(self, erp: SimulatedExternalERP, voided_origin: str) -> None:
        super().__init__(erp)
        self._voided_origin = voided_origin

    def posted_bill_documents(self):
        return [*self._erp.posted_bill_documents(), self._erp.find_by_origin(self._voided_origin)]


class _TotalsThatDoNotAddUp(_ListsTheFirstBillTwice):
    """A ledger that reports tax for its bills, with a gross that is not net plus tax."""

    def posted_bill_documents(self):
        return [{**doc, "tax_amount_minor": 1_000, "gross_amount_minor": doc["amount_minor"] + 999}
                for doc in self._erp.posted_bill_documents()]  # fmt: skip


class _SlowLedger(SimulatedExternalERP):
    """The double, declaring that a write may still land up to ten minutes after it was sent."""

    capabilities = dataclasses.replace(SIMULATED_CAPABILITIES, connector="slow", min_recovery_age_seconds=600.0)


def _posted(s: Stack, po: str, doc: str, minutes: int = 0):
    receive(s, po, 10)
    staged = s["sub"].stage_three_way_match(invoice_proposal(po, doc, "10"))
    outcome, _ = post_bill(s, staged, T0 + timedelta(minutes=minutes))
    return outcome


# -- one listing, one document per origin --------------------------------------------------------------------


def test_a_second_document_for_one_origin_is_reported_and_locks_the_po(s: Stack) -> None:
    outcome = _posted(s, "PO-S1", "INV-S1")
    twice = _ListsTheFirstBillTwice(s["erp"])
    findings = ledger_findings(s["sub"], twice)
    assert [(f.po_number, f.kind, f.reference, f.delta_minor) for f in findings] == [
        ("PO-S1", "DUPLICATE_ORIGIN", f"{outcome.external_id}-BIS", -10_000)
    ]
    BidirectionalReconciler(subledger=s["sub"], erp=twice, controller=s["ctrl"]).reconcile(now_utc=T0 + timedelta(hours=1))
    assert s["sub"].is_po_locked("PO-S1") and s["ctrl"].get_tier(DRAFT) == TIER_T2


def test_a_gross_that_is_not_net_plus_tax_is_reported(s: Stack) -> None:
    _posted(s, "PO-SA", "INV-SA")
    findings = ledger_findings(s["sub"], _TotalsThatDoNotAddUp(s["erp"]))
    assert [(f.kind, f.subledger_minor, f.external_gl_minor, f.delta_minor, f.blocking) for f in findings] == [
        ("LEDGER_TOTALS_INCONSISTENT", 11_000, 10_999, 1, True)
    ]


def test_a_row_listed_twice_is_one_document(s: Stack) -> None:
    _posted(s, "PO-S9", "INV-S9")
    assert ledger_findings(s["sub"], _RepeatsARow(s["erp"])) == []


def test_reconciliation_reads_one_listing_and_never_looks_up_by_origin(s: Stack) -> None:
    outcome = _posted(s, "PO-S2", "INV-S2")
    listing_only = _ListingOnly(s["erp"])
    assert ledger_findings(s["sub"], listing_only) == []
    s["erp"].manual_accountant_void(outcome.external_id)
    assert [f.kind for f in ledger_findings(s["sub"], listing_only)] == ["EXTERNAL_VOID_OR_EDIT"]


def test_a_listed_document_that_is_not_live_counts_as_gone(s: Stack) -> None:
    outcome = _posted(s, "PO-S7", "INV-S7")
    (bill,) = s["sub"].bill_documents("POSTED")
    reference = bill["erp_external_ref"]
    s["erp"].manual_accountant_void(outcome.external_id)
    findings = ledger_findings(s["sub"], _ListsWhatWasVoided(s["erp"], reference))
    assert [(f.kind, f.reference, f.delta_minor) for f in findings] == [("EXTERNAL_VOID_OR_EDIT", reference, 10_000)]


# -- a bill the ledger holds that this side had not reserved ---------------------------------------------------


@pytest.mark.parametrize(
    ("second_doc", "second_revision", "reason"),
    [
        ("INV-S3B", 0, "ADOPTED_BEYOND_LIMITS:TOCTOU_OVERBILLING_REJECTED"),
        ("INV-S3A", 1, "ADOPTED_BEYOND_LIMITS:DUPLICATE_INVOICE_NUMBER,TOCTOU_OVERBILLING_REJECTED"),
    ],
    ids=["same-units-billed-twice", "same-invoice-number-too"],
)
def test_a_bill_beyond_the_limits_is_recorded_and_locks_the_po(
    s: Stack, second_doc: str, second_revision: int, reason: str
) -> None:
    receive(s, "PO-S3", 10)
    late_staged = s["sub"].stage_three_way_match(invoice_proposal("PO-S3", "INV-S3A", "10"))
    _, late, _, _ = approve(s, late_staged, T0)
    held_id = s["erp"].create_document(late, fencing_token=1)  # it reached the ledger, this side never reserved it
    other = s["sub"].stage_three_way_match(invoice_proposal("PO-S3", second_doc, "10"), revision_no=second_revision)
    post_bill(s, other, T0 + timedelta(minutes=10))  # the same ten units, billed again

    adopted = s["wb"].execute(late, now_utc=T0 + timedelta(minutes=20))
    assert (adopted.applied, adopted.idempotent_skip, adopted.external_id) == (False, True, held_id)
    assert s["sub"].bill_status(late.idempotency_key) == "POSTED"  # the excess is recorded, not hidden
    assert s["sub"].is_po_locked("PO-S3") and s["sub"].lock_history("PO-S3")[-1]["reason"] == reason
    assert s["ctrl"].get_tier(DRAFT) == TIER_T2
    assert ledger_findings(s["sub"], s["erp"]) == []  # both books hold both bills: only the lock says it

    when = T0 + timedelta(minutes=30)
    proof = sign_unlock(approver_keypair=s["cfo"], po_number="PO-S3", reason_code="EXCESO_REVISADO", issued_at_utc=when)
    s["sub"].unlock_po(
        "PO-S3", auth_proof=proof, verifier_keys=s["approver_keys"], charter=s["charter"], erp=s["erp"], now_utc=when
    )
    assert not s["sub"].is_po_locked("PO-S3")


def test_a_bill_on_a_po_that_can_no_longer_carry_one_locks_it(s: Stack) -> None:
    receive(s, "PO-S8", 10)
    _, late, _, _ = approve(s, s["sub"].stage_three_way_match(invoice_proposal("PO-S8", "INV-S8", "10")), T0)
    s["erp"].create_document(late, fencing_token=1)
    s["conn"].execute("UPDATE purchase_order_headers SET status = 'CANCELLED' WHERE po_number = 'PO-S8'")
    s["wb"].execute(late, now_utc=T0 + timedelta(minutes=5))
    assert s["sub"].bill_status(late.idempotency_key) == "POSTED"
    assert s["sub"].lock_history("PO-S8")[-1]["reason"] == "ADOPTED_BEYOND_LIMITS:PO_NOT_BILLABLE"


def test_a_bill_within_the_limits_is_recorded_and_locks_nothing(s: Stack) -> None:
    receive(s, "PO-S4", 20)
    late_staged = s["sub"].stage_three_way_match(invoice_proposal("PO-S4", "INV-S4A", "10"))
    _, late, _, _ = approve(s, late_staged, T0)
    s["erp"].create_document(late, fencing_token=1)
    post_bill(s, s["sub"].stage_three_way_match(invoice_proposal("PO-S4", "INV-S4B", "10")), T0 + timedelta(minutes=10))
    s["wb"].execute(late, now_utc=T0 + timedelta(minutes=20))
    assert s["sub"].bill_status(late.idempotency_key) == "POSTED"
    assert not s["sub"].is_po_locked("PO-S4") and s["ctrl"].get_tier(DRAFT) == TIER_T1


# -- recovery ----------------------------------------------------------------------------------------------------


def test_recovery_sets_aside_what_it_cannot_read_and_goes_on(s: Stack) -> None:
    erp, commands = s["erp"], []
    for minutes, po in ((0, "PO-S5"), (1, "PO-S6")):
        receive(s, po, 10)
        _, command, t_sign, _ = approve(
            s, s["sub"].stage_three_way_match(invoice_proposal(po, f"INV-{po}", "10")), T0 + timedelta(minutes=minutes)
        )
        erp.fail_after_commit_once = True
        with pytest.raises(SimulatedTimeoutAfterCommit):
            s["wb"].execute(command, now_utc=t_sign)
        commands.append(command)
    unreadable, fired = commands[0].erp_external_ref, []

    def flaky(origin_ref: str):
        if origin_ref == unreadable and not fired:
            fired.append(origin_ref)
            raise LedgerReadError(f"ledger unreachable while reading {origin_ref}")
        return erp.find_by_origin(origin_ref)

    later = T0 + timedelta(minutes=5)
    assert s["wb"].recover_stale_applying(flaky, now_utc=later) == {**NOTHING, "recovered_applied": 1, "deferred": 1}
    assert s["queue"].get_status(commands[0].queue_record_id) == "APPLYING"
    assert s["queue"].get_status(commands[1].queue_record_id) == "APPLIED"
    assert s["wb"].recover_stale_applying(erp.find_by_origin, now_utc=later) == {**NOTHING, "recovered_applied": 1}
    assert s["queue"].get_status(commands[0].queue_record_id) == "APPLIED"


def test_recovery_refuses_to_run_before_the_ledger_can_no_longer_land_a_write() -> None:
    slow = make_stack(None, erp_factory=_SlowLedger)
    try:
        wb, erp = slow["wb"], slow["erp"]
        assert _code(lambda: wb.recover_stale_applying(erp.find_by_origin, now_utc=T0)) == "RECOVERY_BEFORE_LEDGER_TIMEOUT"
        assert wb.recover_stale_applying(erp.find_by_origin, now_utc=T0, stale_after_seconds=600.0) == NOTHING
    finally:
        close_stack(slow)


# -- what a ledger may declare ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"supports_native_fencing": False, "min_recovery_age_seconds": 60.0}, "NO_NATIVE_FENCING"),
        ({"supports_native_po_link": False}, "NO_NATIVE_PO_LINK"),
        ({"supports_bill_staging": True}, "contradicts"),
        ({"supports_draft_delete": False}, "NO_DRAFT_DELETE"),
        ({"supports_optimistic_etag": True}, "contradicts a guarantee: \\['NO_VERSION_CHECK_ON_DELETE'\\]"),
        ({"known_gaps": ("sin código ni dos puntos",)}, "CODE: text"),
        ({"known_gaps": (*SIMULATED_CAPABILITIES.known_gaps, SIMULATED_CAPABILITIES.known_gaps[0])}, "repeats"),
        ({"verification": "trust-me"}, "verification"),
        ({"min_recovery_age_seconds": float("nan")}, "min_recovery_age_seconds"),
        ({"min_recovery_age_seconds": -1.0}, "min_recovery_age_seconds"),
        ({"min_recovery_age_seconds": True}, "min_recovery_age_seconds"),
        ({"tax_and_rounding_model": " "}, "named"),
        ({"supports_retry_idempotency_key": "False"}, "True or False"),
        ({"processing_ceiling_seconds": 0.0}, "processing_ceiling_seconds must be a finite number above 0"),
        ({"processing_ceiling_seconds": float("inf")}, "processing_ceiling_seconds"),
        ({"processing_ceiling_seconds": True}, "processing_ceiling_seconds"),
        ({"min_recovery_age_seconds": 600.0, "processing_ceiling_seconds": 600.0}, "must be above 600 s"),
        (
            {
                "supports_native_fencing": False,
                "known_gaps": (*SIMULATED_CAPABILITIES.known_gaps, "NO_NATIVE_FENCING: a write that left may land late"),
            },
            "above 0 without native fencing",
        ),
    ],
)
def test_a_ledger_cannot_claim_by_silence_what_it_does_not_do(change: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        dataclasses.replace(SIMULATED_CAPABILITIES, **change)
    assert isinstance(SIMULATED_CAPABILITIES, ConnectorCapabilities)
