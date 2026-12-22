"""The contract every external ledger is held to, run against each kit in `connector_kits.KITS`.

The same assertions, for the ERP double and for every connector behind its fake ERP server:
one document per origin, a lost response recovered onto that one document, a late retry that
writes nothing new, a write cut in flight either fenced out or reported by reconciliation, a
definite refusal that gives the reservation back, an unknown outcome that keeps the item in flight,
a failed read never taken for an empty ledger, ledger edits caught document by document, and a
draft rolled back twice. Where a ledger lacks a guarantee, the test asserts what its capabilities
declare instead, and that reconciliation sees what slips through.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from erp_control_seam.adapters.live.base import UNLINKED_PO
from erp_control_seam.adapters.port import ConnectorCapabilities, ExternalLedgerPort, LedgerOutcomeUnknown
from erp_control_seam.ledger_parity import ledger_findings

from connector_kits import KITS, LedgerKit
from ledger_flows import NOTHING, approved_bill, books, code, draft, open_po, recover
from stack import T0, Stack, close_stack, make_stack


@pytest.fixture(params=sorted(KITS))
def kit(request: pytest.FixtureRequest) -> LedgerKit:
    return KITS[request.param]()


@pytest.fixture()
def s(kit: LedgerKit):
    stack = make_stack(None, erp_factory=kit.make_erp)
    try:
        yield stack
    finally:
        close_stack(stack)


def test_the_ledger_is_the_port_and_names_its_gaps(s: Stack) -> None:
    erp = s["erp"]
    assert isinstance(erp, ExternalLedgerPort) and isinstance(erp.capabilities, ConnectorCapabilities)
    caps, codes = erp.capabilities, set(erp.capabilities.gap_codes())
    assert caps.supports_native_fencing or "NO_NATIVE_FENCING" in codes
    assert caps.supports_unique_origin_key or "NO_UNIQUE_ORIGIN_KEY" in codes
    assert caps.verification == "production" or "NOT_RUN_AGAINST_A_LIVE_LEDGER" in codes or caps.known_gaps


def test_one_origin_holds_one_document(kit: LedgerKit, s: Stack) -> None:
    command, t_sign = approved_bill(s, "PO-K1")
    outcome = s["wb"].execute(command, now_utc=t_sign)
    assert code(lambda: s["erp"].create_document(command, fencing_token=10**6)) == "ORIGIN_ALREADY_EXISTS"
    assert kit.documents_for(command.erp_external_ref) == 1
    assert s["erp"].find_by_origin(command.erp_external_ref)["external_id"] == outcome.external_id


def test_a_lost_response_is_recovered_onto_the_one_document(kit: LedgerKit, s: Stack) -> None:
    command, t_sign = approved_bill(s, "PO-K2")
    kit.lose_next_response()
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(command, now_utc=t_sign)
    assert books(s, command) == ("PENDING_POST", "APPLYING")
    assert recover(s, t_sign) == {**NOTHING, "recovered_applied": 1}
    assert kit.documents_for(command.erp_external_ref) == 1
    assert books(s, command) == ("POSTED", "APPLIED")
    assert s["rec"].reconcile(now_utc=t_sign + timedelta(hours=1)) == []


def test_a_late_retry_after_a_lost_response_writes_nothing_new(kit: LedgerKit, s: Stack) -> None:
    command, t_sign = approved_bill(s, "PO-K3")
    kit.lose_next_response()
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(command, now_utc=t_sign)
    retried = s["wb"].execute(command, now_utc=t_sign + timedelta(seconds=5))
    assert (retried.applied, retried.idempotent_skip) == (False, True)
    assert retried.external_id == s["erp"].find_by_origin(command.erp_external_ref)["external_id"]
    assert kit.documents_for(command.erp_external_ref) == 1
    assert books(s, command) == ("POSTED", "APPLIED")


def test_a_write_cut_in_flight_is_fenced_out_or_reported(kit: LedgerKit, s: Stack) -> None:
    command, t_sign = approved_bill(s, "PO-K4")
    kit.stall_next_write()
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(command, now_utc=t_sign)
    assert recover(s, t_sign) == {**NOTHING, "reopened_pending": 1}
    assert kit.documents_for(command.erp_external_ref) == 0
    later = t_sign + timedelta(hours=1)
    if s["erp"].capabilities.supports_native_fencing:
        assert code(kit.land_stalled_write) == "STALE_FENCING_TOKEN"
        assert kit.documents_for(command.erp_external_ref) == 0
        assert s["rec"].reconcile(now_utc=later) == []
        return
    kit.land_stalled_write()  # no fencing in this ledger: the write that left lands after recovery gave it up
    assert kit.documents_for(command.erp_external_ref) == 1
    findings = s["rec"].reconcile(now_utc=later)
    assert [(finding.po_number, finding.kind) for finding in findings] == [("PO-K4", "ORPHAN_GL_ENTRY")]
    assert s["sub"].is_po_locked("PO-K4")


def test_a_definite_refusal_gives_everything_back(kit: LedgerKit, s: Stack) -> None:
    command, t_sign = approved_bill(s, "PO-K5")
    kit.refuse_next_write(command)
    assert code(lambda: s["wb"].execute(command, now_utc=t_sign)) != "ORIGIN_ALREADY_EXISTS"
    assert books(s, command) == ("ABORTED", "CLEARED")
    assert s["audit"].claim_token(command.idempotency_key) is None
    assert kit.documents_for(command.erp_external_ref) == 0


def test_an_unknown_outcome_keeps_the_item_in_flight(kit: LedgerKit, s: Stack) -> None:
    command, t_sign = approved_bill(s, "PO-K6")
    kit.stall_next_write()
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(command, now_utc=t_sign)
    assert books(s, command) == ("PENDING_POST", "APPLYING")
    assert s["audit"].claim_token(command.idempotency_key) is not None


def test_a_failed_read_is_never_taken_for_an_empty_ledger(kit: LedgerKit, s: Stack) -> None:
    command, t_sign = approved_bill(s, "PO-K7")
    kit.lose_next_response()
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(command, now_utc=t_sign)
    kit.fail_next_read()
    assert recover(s, t_sign) == {**NOTHING, "deferred": 1}
    assert books(s, command) == ("PENDING_POST", "APPLYING")  # nothing given back on a read that failed
    assert recover(s, t_sign + timedelta(minutes=1)) == {**NOTHING, "recovered_applied": 1}
    assert kit.documents_for(command.erp_external_ref) == 1
    assert books(s, command) == ("POSTED", "APPLIED")


def test_ledger_edits_are_reported_document_by_document(kit: LedgerKit, s: Stack) -> None:
    outcomes = {}
    for index, po in enumerate(("PO-KA", "PO-KB", "PO-KC", "PO-KD")):
        command, t_sign = approved_bill(s, po, minutes=10 * index)
        outcomes[po] = (s["wb"].execute(command, now_utc=t_sign), command)
    open_po(s, "PO-KE", T0 + timedelta(minutes=50))
    voided, edited, moved = (outcomes[po][0].external_id for po in ("PO-KA", "PO-KB", "PO-KC"))
    amount = outcomes["PO-KB"][1].computed_exposure_minor
    linked = s["erp"].capabilities.supports_native_po_link

    kit.void(voided)
    kit.edit_amount(edited, amount + 500)
    if linked:
        kit.move_to_po(moved, "PO-KD")
    loose = kit.loose_entry("PO-KE", 4_500)

    orphan_po = "PO-KE" if linked else UNLINKED_PO
    expected = {"PO-KA": {"EXTERNAL_VOID_OR_EDIT"}, "PO-KB": {"EXTERNAL_VOID_OR_EDIT"}, orphan_po: {"ORPHAN_GL_ENTRY"}}
    if linked:
        expected |= {"PO-KC": {"LEDGER_DRIFT"}, "PO-KD": {"LEDGER_DRIFT"}}
    kinds: dict[str, set[str]] = {}
    for finding in s["rec"].reconcile(now_utc=T0 + timedelta(hours=2)):
        kinds.setdefault(finding.po_number, set()).add(finding.kind)
    assert kinds == expected
    assert all(s["sub"].is_po_locked(po) for po in expected if po != UNLINKED_PO)

    kit.repost(voided)  # the ledger is put back: every difference is gone
    kit.edit_amount(edited, amount)
    if linked:
        kit.move_to_po(moved, "PO-KC")
    kit.void(loose)
    assert ledger_findings(s["sub"], s["erp"]) == []


def test_a_draft_rolled_back_twice_stays_cancelled(s: Stack) -> None:
    command = draft(s, "PO-KR")
    outcome = s["wb"].execute(command, now_utc=T0)
    first = s["wb"].rollback_draft(command.idempotency_key, reason="PEDIDO_DUPLICADO", now_utc=T0)
    assert s["erp"].find_by_origin(command.erp_external_ref)["status"] == "CANCELLED"
    second = s["wb"].rollback_draft(command.idempotency_key, reason="PEDIDO_DUPLICADO", now_utc=T0)
    assert first == second == outcome.external_id
    assert s["sub"].get_po_status("PO-KR") == "CANCELLED"
