"""Nothing is promised only on paper: the regimes, states and refusals no other suite reached.

A last sweep after the audit and the two reviews. Every refusal code the source can raise is
asserted somewhere in `tests/`; these are the ones that were named in the code and exercised nowhere.
"""

from __future__ import annotations

import dataclasses
import sqlite3
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from erp_control_seam.autonomy import AutonomyController, sign_promotion
from erp_control_seam.charter import TIER_T1, TIER_T2, GovernanceError, OperationEnvelope, SignedCharter
from erp_control_seam.crypto import KeyPair, PublicKeyRegistry
from erp_control_seam.erp_bridge import PersistentAuditLedger, WritebackExecutionError
from erp_control_seam.erp_double import SimulatedExternalERP, SimulatedTimeoutInFlight
from erp_control_seam.flexible_edge import MIN_FIELD_CONFIDENCE, FlexibleEdgeRejection, UntrustedTransducerBoundary
from erp_control_seam.governance import ApprovalQueue
from erp_control_seam.proofs import sign_human_approval, sign_reject
from erp_control_seam.site_edge import DockProfile, classify_quarantine
from erp_control_seam.sql_audit import run_control_plane_sql_audit
from erp_control_seam.subledger import OperationalSubledger, SubledgerInvariantError
from erp_control_seam.tx import open_wal
from erp_control_seam.wire import (
    LedgerOperation,
    Return124Payload,
    RiskTier,
    ScrapPayload,
    SiteEventType,
    Taint,
    ensure_utc,
    expected_payload_kind,
)

from stack import (
    CHAL_KEY,
    CLEARANCE_KEY,
    SITE_KEY,
    SUPPLIER_A,
    T0,
    Stack,
    approve,
    blind_count,
    close_stack,
    device_event,
    invoice_proposal,
    issue_challenge,
    make_catalog,
    make_charter,
    make_site,
    make_stack,
    open_po,
    receive,
    registry,
    site_receive,
    walk_to_blocked_103,
)

DRAFT = LedgerOperation.CREATE_DRAFT_PO
# B = (lam / 8 h) * p_e_total * h / n, and with these numbers p_e_total = 1 - 0.95 * 0.95 = 0.0975
QUIET = {"p_e_physical": 0.05, "p_e_agent": 0.05, "h_hours_per_exception": 0.5, "n_staff": 2.0}
CONGESTED = DockProfile(lam_per_h=3.8, docks=2, service_rate_per_h=2.0, resolution_h=1.0, retention_rate=0.1)
SCRAP_REASONS = ("DAMAGED_IN_TRANSIT", "DROPPED_IN_WAREHOUSE", "EXPIRED_LOT", "CONTAMINATION_QA")


@pytest.fixture()
def s():
    stack = make_stack(None)
    try:
        yield stack
    finally:
        close_stack(stack)


def _code(error: type[Exception], action) -> str:
    with pytest.raises(error) as exc:
        action()
    return exc.value.code


def _unattended_draft(stack: Stack, po: str):
    staged = stack["sub"].stage_draft_po_command(
        po_number=po, supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", "10", 1000)]
    )
    route, command, _ = stack["queue"].submit(staged, now_utc=T0)
    assert route == "STRAIGHT_THROUGH"
    return command


def _rearm(stack: Stack, when: datetime) -> list[LedgerOperation]:
    """A re-arm with a valid executive signature that claims calm numbers."""
    proof = sign_promotion(
        executive_keypair=stack["cfo"],
        charter=stack["charter"],
        operations=[DRAFT],
        reason_code="CALMA",
        issued_at_utc=when,
    )
    return stack["ctrl"].rearm_and_promote(
        proof=proof,
        charter=stack["charter"],
        executive_keys=stack["exec_keys"],
        b_pressure=0.1,
        gl_drift_minor=0,
        now_utc=when,
    )


def _drafts_only_charter(stack: Stack, charter_id: str, version: int) -> SignedCharter:
    """A Charter with no envelope for vendor bills."""
    cfo, buyer = stack["cfo"], stack["buyer"]
    return SignedCharter.mint(
        executive_keypair=cfo,
        charter_id=charter_id,
        version=version,
        max_loss_minor=500_000,
        min_review_seconds=5,
        signers=[cfo.principal_id, buyer.principal_id],
        envelopes=[OperationEnvelope(DRAFT, buyer.principal_id, 500_000, 5, True)],
    )


def _queue_under(stack: Stack, conn: sqlite3.Connection, charter: SignedCharter, controller, when: datetime):
    return ApprovalQueue(
        conn,
        charter=charter,
        executive_keys=stack["exec_keys"],
        approver_keys=stack["approver_keys"],
        autonomy_controller=controller,
        clearance_key=CLEARANCE_KEY,
        now_utc=when,
    )


# -- the breaker's middle regime ---------------------------------------------------------------------


def test_stress_freezes_promotion_until_the_controller_itself_reads_calm(s: Stack) -> None:
    ctrl = s["ctrl"]

    def reading(lam_per_shift: float, minute: int, **overrides: object):
        numbers = {**QUIET, **overrides}
        return ctrl.evaluate_pressure(**numbers, lam_per_shift=lam_per_shift, now_utc=T0 + timedelta(minutes=minute))

    stressed = reading(230, 1)  # B = 0.70: above the stress line, below the breaker
    assert (stressed.regime, stressed.b_pressure) == ("STRESS", 0.7008)
    assert ctrl.promotion_frozen and stressed.llm_allowed and not stressed.t1_paused
    assert ctrl.get_tier(DRAFT) == TIER_T1  # stress takes nothing away from T1: it only forbids giving more
    noisy = reading(95, 2, p_e_agent=0.20)  # B = 0.71 with an extractor that fails one time in five
    assert (noisy.regime, noisy.llm_allowed, noisy.t1_paused) == ("STRESS", False, False)

    frontier = classify_quarantine(profile=CONGESTED, buffer_positions=10, current_occupants=0)
    assert (frontier.state, frontier.break_glass_required) == ("FRONTIER_STRESS", False)
    assert reading(40, 3, quarantine=frontier).regime == "STRESS"  # a quiet shift with the docks at their limit

    # The request claims B = 0.1 and carries a valid signature; what counts is what the controller read.
    assert _code(GovernanceError, lambda: _rearm(s, T0 + timedelta(minutes=4))) == "REARM_PROMOTION_FROZEN"
    in_between = reading(180, 5)  # B = 0.55: no longer stress, not yet below the re-arm ceiling
    assert (in_between.regime, ctrl.promotion_frozen) == ("NORMAL", True)
    assert _code(GovernanceError, lambda: _rearm(s, T0 + timedelta(minutes=6))) == "REARM_PROMOTION_FROZEN"

    calm = reading(40, 7)  # B = 0.12
    assert (calm.regime, calm.llm_allowed, ctrl.promotion_frozen) == ("NORMAL", False, False)  # thawed, LLM still off
    assert _rearm(s, T0 + timedelta(minutes=8)) == [DRAFT]
    assert ctrl.llm_enabled and not ctrl.promotion_frozen
    assert [entry["action"] for entry in ctrl.degradation_log] == ["REARMED"]


def test_rearm_waits_out_the_alert_window_and_the_log_tells_the_story(s: Stack) -> None:
    ctrl = s["ctrl"]
    ctrl.record_rubber_stamp_alert(DRAFT.value, "APROBACIONES_AL_MINIMO", T0)
    assert ctrl.get_tier(DRAFT) == TIER_T2 and ctrl.promotion_frozen and not ctrl.t1_paused
    ctrl.pause_t1("PRUEBA: carril en pausa", T0)

    two_hours_later = T0 + timedelta(hours=2)
    assert ctrl.evaluate_pressure(**QUIET, lam_per_shift=40, now_utc=two_hours_later).regime == "NORMAL"
    # Calm was read and the hour of cooldown has passed, but the approvers were stamping less than a day ago.
    assert _code(GovernanceError, lambda: _rearm(s, two_hours_later)) == "REARM_RUBBER_STAMP_ALERTS"
    assert _rearm(s, T0 + timedelta(days=1, seconds=1)) == [DRAFT]
    assert (ctrl.get_tier(DRAFT), ctrl.t1_paused) == (TIER_T1, False)

    log = ctrl.degradation_log
    assert [entry["action"] for entry in log] == ["DEGRADED_TO_T2", "PAUSED_HOLD", "REARMED"]
    assert log[0]["reason"] == f"RUBBER_STAMP_SUSPECTED:{DRAFT.value}:APROBACIONES_AL_MINIMO"
    assert log[0]["affected_ops"] == [DRAFT.value] and log[1]["affected_ops"] == []
    assert [alert["rule"] for alert in ctrl.rubber_stamp_alerts()] == ["APROBACIONES_AL_MINIMO"]


# -- the untrusted edge ------------------------------------------------------------------------------


def _extracted(**overrides: object) -> dict:
    line = {
        "line_no": 1,
        "claimed_sku": "SKU-1",
        "qty_decimal": "10",
        "uom_code": "EA",
        "unit_price_minor": 1000,
        "source_span": "p1",
        "field_confidence": 0.99,
    }
    document = {
        "doc_type": "VENDOR_INVOICE",
        "claimed_supplier_tax_id": SUPPLIER_A,
        "claimed_po_number": "PO-E1",
        "claimed_doc_number": "INV-E1",
        "currency": "USD",
        "lines": [line],
    }
    return {**document, **overrides}


def test_the_edge_abstains_instead_of_guessing() -> None:
    line = _extracted()["lines"][0]
    answers = {
        b"doubtful": _extracted(abstention_flags=["TOTAL_ILEGIBLE"]),
        b"blurry": _extracted(lines=[{**line, "field_confidence": MIN_FIELD_CONFIDENCE - 0.01}]),
        b"same line twice": _extracted(lines=[line, line]),
        b"no currency": {key: value for key, value in _extracted().items() if key != "currency"},
    }
    boundary = UntrustedTransducerBoundary(lambda raw: answers.get(raw, _extracted()))
    refused = {raw: _code(FlexibleEdgeRejection, lambda raw=raw: boundary.extract(raw)) for raw in answers}
    assert refused == {
        b"doubtful": "EXTRACTOR_ABSTAINED",
        b"blurry": "LOW_CONFIDENCE_ABSTENTION",
        b"same line twice": "SCHEMA_VALIDATION_FAILED",
        b"no currency": "SCHEMA_VALIDATION_FAILED",
    }
    assert boundary.extract(b"a clean invoice").taint == Taint.UNTRUSTED_AI

    metrics = boundary.metrics()
    assert (metrics.total_attempts, metrics.accepted, metrics.rejected_or_abstained) == (5, 1, 4)
    assert metrics.agent_exception_rate == 0.8  # what the breaker reads as p_e_agent


# -- the approval queue ------------------------------------------------------------------------------


def test_a_veto_is_judged_at_its_own_time_and_only_once(s: Stack) -> None:
    queue = s["queue"]
    receive(s, "PO-V1", 100)
    staged = s["sub"].stage_three_way_match(invoice_proposal("PO-V1", "INV-V1", "40"))
    _, record_id, _ = queue.submit(staged, now_utc=T0)

    def veto(signed_at: datetime, presented_at: datetime):
        proof = sign_reject(
            approver_keypair=s["cfo"],
            record_id=record_id,
            idempotency_key=staged.idempotency_key,
            reason_code="PRECIO_DUDOSO",
            issued_at_utc=signed_at,
        )
        return lambda: queue.reject(record_id, proof=proof, now_utc=presented_at)

    assert _code(GovernanceError, veto(T0, T0 + timedelta(seconds=121))) == "REJECT_EXPIRED_OR_NOT_YET_VALID"
    assert _code(GovernanceError, veto(T0 + timedelta(minutes=5), T0)) == "REJECT_EXPIRED_OR_NOT_YET_VALID"
    assert queue.get_status(record_id) == "PENDING"
    veto(T0, T0 + timedelta(seconds=30))()
    assert queue.get_status(record_id) == "REJECTED"
    assert _code(GovernanceError, veto(T0, T0 + timedelta(seconds=40))) == "NOT_PENDING"  # a veto is final


def test_the_queue_refuses_what_no_signer_may_approve(s: Stack) -> None:
    queue, cfo = s["queue"], s["cfo"]
    receive(s, "PO-Q2", 100)
    bill = s["sub"].stage_three_way_match(invoice_proposal("PO-Q2", "INV-Q2", "40"))
    relabeled = dataclasses.replace(bill, risk_tier=RiskTier.REVERSIBLE_DRAFT)  # a bill passed off as a draft
    assert _code(GovernanceError, lambda: queue.submit(relabeled, now_utc=T0)) == "RISK_TIER_MISMATCH"

    other_plane, _ = open_wal(":memory:")
    try:
        drafts_only = _drafts_only_charter(s, "CH-SOLO-BORRADORES", 1)
        other_queue = _queue_under(s, other_plane, drafts_only, AutonomyController(other_plane), T0)
        assert _code(GovernanceError, lambda: other_queue.submit(bill, now_utc=T0)) == "NO_ENVELOPE_FOR_OPERATION"
    finally:
        other_plane.close()

    # The cap is checked again at signing time, against the queue's own row: a tampered row gains nothing.
    _, record_id, verdict = queue.submit(bill, now_utc=T0)
    assert {"RISK_IRREVERSIBLE_ALWAYS_HUMAN", "UNTRUSTED_AI_FORBIDDEN_IN_T1"} <= set(verdict.breaches)
    queue.open_for_review(record_id, cfo.principal_id, now_utc=T0)
    s["conn"].execute("UPDATE pending_items SET computed_exposure_minor = 500001 WHERE record_id = ?", (record_id,))
    signed_at = T0 + timedelta(seconds=6)
    proof = sign_human_approval(
        approver_keypair=cfo,
        staged=bill,
        charter_hash_sha256=s["charter"].charter_hash(),
        reason_code="REVISADO",
        issued_at_utc=signed_at,
    )
    over_the_cap = lambda: queue.approve_and_build_command(  # noqa: E731
        record_id, auth_proof=proof, confirmed_exposure_minor=500_001, now_utc=signed_at
    )
    assert _code(GovernanceError, over_the_cap) == "EXCEEDS_CHARTER_MAX_LOSS"


def test_an_item_whose_envelope_a_newer_charter_dropped_cannot_be_signed() -> None:
    s = make_stack(None, bill_envelope_max=10_000)
    try:
        cfo = s["cfo"]
        receive(s, "PO-U1", 100)
        bill = s["sub"].stage_three_way_match(invoice_proposal("PO-U1", "INV-U1", "40"))  # 40,000: owner only
        _, record_id, verdict = s["queue"].submit(bill, now_utc=T0)
        assert verdict.owner_only

        opened_at = T0 + timedelta(hours=1)
        newer = _drafts_only_charter(s, s["charter"].charter_id, 2)  # version 2 no longer lets anyone post bills
        upgraded = _queue_under(s, s["conn"], newer, s["ctrl"], opened_at)
        upgraded.open_for_review(record_id, cfo.principal_id, now_utc=opened_at)
        signed_at = opened_at + timedelta(seconds=6)
        proof = sign_human_approval(
            approver_keypair=cfo,
            staged=bill,
            charter_hash_sha256=newer.charter_hash(),
            reason_code="REVISADO",
            issued_at_utc=signed_at,
        )
        signing = lambda: upgraded.approve_and_build_command(  # noqa: E731
            record_id, auth_proof=proof, confirmed_exposure_minor=bill.computed_exposure_minor, now_utc=signed_at
        )
        assert _code(GovernanceError, signing) == "NO_ENVELOPE_FOR_OPERATION"
        assert upgraded.get_status(record_id) == "PENDING"
    finally:
        close_stack(s)


def test_the_unattended_lane_repeats_itself_and_respects_the_daily_cap(s: Stack) -> None:
    queue, ctrl, sub = s["queue"], s["ctrl"], s["sub"]

    def draft(po: str, units: str):
        return sub.stage_draft_po_command(po_number=po, supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", units, 1000)])

    small = draft("PO-T1", "10")
    route, command, _ = queue.submit(small, now_utc=T0)
    asked_again = queue.submit(small, now_utc=T0 + timedelta(seconds=10))
    assert route == "STRAIGHT_THROUGH" and asked_again[:2] == ("STRAIGHT_THROUGH", command)  # one clearance, not two

    ctrl.pause_t1("PRUEBA: sobrecarga", T0 + timedelta(minutes=1))
    large = [draft("PO-T2", "250"), draft("PO-T3", "250")]
    held = [queue.submit(staged, now_utc=T0 + timedelta(minutes=2 + index)) for index, staged in enumerate(large)]
    assert [route for route, _, _ in held] == ["HELD", "HELD"]

    calm_at = T0 + timedelta(hours=2)
    ctrl.evaluate_pressure(**QUIET, lam_per_shift=40, now_utc=calm_at)
    _rearm(s, calm_at)
    released = queue.release_held(now_utc=calm_at + timedelta(seconds=1))
    # 10,000 already cleared today plus 250,000 fits under the 500,000 cap; the second 250,000 does not.
    assert [route for route, _ in released] == ["STRAIGHT_THROUGH", "QUEUED"]
    route, record_id, stored = queue.submit(large[1], now_utc=calm_at + timedelta(seconds=2))
    assert (route, queue.get_status(record_id)) == ("QUEUED", "PENDING")
    assert stored.breaches == ("T1_CUMULATIVE_CAP_EXCEEDED",)


def test_a_revoked_lease_cannot_finish_anything(s: Stack) -> None:
    queue, audit = s["queue"], s["audit"]
    receive(s, "PO-L1", 100)
    staged = s["sub"].stage_three_way_match(invoice_proposal("PO-L1", "INV-L1", "40"))
    record_id, command, t_sign, _ = approve(s, staged, T0)

    reopening = lambda: queue.reopen_after_abort(record_id, lease_token=7, expired=False)  # noqa: E731
    recording = lambda: audit.record_applied(  # noqa: E731
        cmd=command, external_id="ERP-BILL-99999", fencing_token=7, now_utc=t_sign
    )
    assert _code(GovernanceError, reopening) == "LEASE_REVOKED"
    assert _code(WritebackExecutionError, recording) == "LEASE_REVOKED"
    # The compare-and-set under every clearance: it writes only over an item that is still waiting.
    nobody = lambda: queue._store_clearance("pend-000000000000", command, "APPROVAL", t_sign)  # noqa: E731
    assert _code(GovernanceError, nobody) == "CONCURRENT_RESOLUTION"
    assert (queue.get_status(record_id), audit.get(command.idempotency_key)) == ("CLEARED", None)


# -- the rigid core ----------------------------------------------------------------------------------


def test_price_tolerance_and_the_core_checks_behind_the_coordinator(s: Stack) -> None:
    sub = s["sub"]
    receive(s, "PO-P1", 100, price=1000)
    at_the_limit = sub.stage_three_way_match(invoice_proposal("PO-P1", "INV-P1", "10", price=1020))  # exactly 2 %
    assert at_the_limit.computed_exposure_minor == 10_200
    for doc, price in (("INV-P2", 1021), ("INV-P3", 979)):  # 2.1 % above and below the order
        beyond = invoice_proposal("PO-P1", doc, "10", price=price)
        assert _code(SubledgerInvariantError, lambda b=beyond: sub.stage_three_way_match(b)) == "PRICE_VARIANCE_EXCEEDED"

    # The subledger re-checks on its own what the coordinator checks before it: reserving is safe to repeat...
    _, command, t_sign, _ = approve(s, at_the_limit, T0)
    sub.reserve_bill(command, t_sign)
    sub.reserve_bill(command, t_sign)
    assert sub.bill_status(command.idempotency_key) == "PENDING_POST"
    assert len(sub.bill_documents("PENDING_POST")) == 1
    sub.abort_bill_reservation(command.idempotency_key)

    # ...a SKU that is not on the order cannot be billed, whoever built the document...
    foreign_lines = tuple(line.model_copy(update={"sku": "SKU-2"}) for line in command.lines)
    foreign = command.model_copy(update={"lines": foreign_lines})
    assert _code(SubledgerInvariantError, lambda: sub.assert_can_post_bill(foreign)) == "CRACK1_PO_SKU_MISMATCH"

    # ...and a locked order takes neither a reservation nor a new draft.
    sub.lock_po("PO-P1", "LEDGER_DRIFT:prueba", 1, t_sign)
    redraft = lambda: sub.stage_draft_po_command(  # noqa: E731
        po_number="PO-P1", supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", "1", 1000)]
    )
    assert _code(SubledgerInvariantError, lambda: sub.reserve_bill(command, t_sign)) == "PO_RECONCILIATION_LOCKED"
    assert _code(SubledgerInvariantError, redraft) == "PO_RECONCILIATION_LOCKED"

    # Staging the same draft twice is the same draft; aborting a cancellation nobody began changes nothing.
    same_draft = {"po_number": "PO-P3", "supplier_tax_id": SUPPLIER_A, "lines": [("SKU-1", "EA", "5", 1000)]}
    first, again = sub.stage_draft_po_command(**same_draft), sub.stage_draft_po_command(**same_draft)
    assert first.idempotency_key == again.idempotency_key
    sub.abort_cancel_po("PO-P3")
    assert sub.get_po_status("PO-P3") == "DRAFT"


# -- the coordinator's edges, for a draft ------------------------------------------------------------


def test_a_draft_survives_every_way_the_ledger_can_answer(s: Stack) -> None:
    wb, erp, sub, queue, audit, engine = s["wb"], s["erp"], s["sub"], s["queue"], s["audit"], s["engine"]

    def books(command) -> tuple:
        return (
            sub.get_po_status(command.po_number),
            queue.get_status(command.queue_record_id),
            audit.claim_token(command.idempotency_key),
        )

    # The ledger already holds the draft and nothing is in flight here: it is written down, a day late.
    orphaned = _unattended_draft(s, "PO-K1")
    held_id = erp.create_document(orphaned, fencing_token=1)
    settled = wb.execute(orphaned, now_utc=T0 + timedelta(days=1))
    assert (settled.applied, settled.idempotent_skip, settled.external_id) == (False, True, held_id)
    assert books(orphaned) == ("OPEN", "APPLIED", None) and erp.count_documents() == 1

    # The ledger refuses for certain: everything step A took is given back and the clearance can be retried.
    refused = _unattended_draft(s, "PO-K2")
    erp.fence_origin(refused.erp_external_ref, 10**9)
    assert _code(WritebackExecutionError, lambda: wb.execute(refused, now_utc=T0)) == "STALE_FENCING_TOKEN"
    assert books(refused) == ("DRAFT", "CLEARED", None)

    # The worker stalls past the stale limit; recovery takes the item, then the worker wakes up and writes.
    stalled = _unattended_draft(s, "PO-K3")
    real_write = engine.write_to_erp

    def write_after_a_long_stall(command, token: int) -> str:
        stats = wb.recover_stale_applying(erp.find_by_origin, now_utc=T0 + timedelta(minutes=5))
        assert stats == {"recovered_applied": 0, "reopened_pending": 1, "expired": 0}
        return real_write(command, token)  # with the token recovery has already revoked

    def ledger_claims_a_document_it_cannot_show(command, token: int) -> str:
        raise WritebackExecutionError("ORIGIN_ALREADY_EXISTS", "simulated: the ledger says it has it")

    engine.write_to_erp = write_after_a_long_stall
    try:
        assert _code(WritebackExecutionError, lambda: wb.execute(stalled, now_utc=T0)) == "STALE_FENCING_TOKEN"
        assert books(stalled) == ("DRAFT", "PENDING", None)  # exactly as recovery left it: the late worker undid nothing

        ghost = _unattended_draft(s, "PO-K4")
        engine.write_to_erp = ledger_claims_a_document_it_cannot_show
        assert _code(WritebackExecutionError, lambda: wb.execute(ghost, now_utc=T0)) == "ORIGIN_ALREADY_EXISTS"
        assert books(ghost) == ("DRAFT", "CLEARED", None)
    finally:
        engine.write_to_erp = real_write
    assert erp.count_documents() == 1


def test_a_write_cut_short_on_an_order_locked_meanwhile_expires(s: Stack) -> None:
    wb, erp, sub, queue = s["wb"], s["erp"], s["sub"], s["queue"]
    receive(s, "PO-X1", 100)
    staged = sub.stage_three_way_match(invoice_proposal("PO-X1", "INV-X1", "40"))
    record_id, command, t_sign, _ = approve(s, staged, T0)
    erp.stall_before_commit_once = True
    with pytest.raises(SimulatedTimeoutInFlight):
        wb.execute(command, now_utc=t_sign)
    assert (queue.get_status(record_id), sub.bill_status(command.idempotency_key)) == ("APPLYING", "PENDING_POST")

    sub.lock_po("PO-X1", "LEDGER_DRIFT:prueba", 1, t_sign)  # reconciliation finds a difference in the meantime
    stats = wb.recover_stale_applying(erp.find_by_origin, now_utc=t_sign + timedelta(minutes=5))
    assert stats == {"recovered_applied": 0, "reopened_pending": 0, "expired": 1}
    assert (queue.get_status(record_id), sub.bill_status(command.idempotency_key)) == ("EXPIRED", "ABORTED")
    again = lambda: queue.submit(staged, now_utc=t_sign + timedelta(minutes=6))  # noqa: E731
    assert _code(GovernanceError, again) == "ITEM_EXPIRED" and erp.count_documents() == 0


# -- the site ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("reason", SCRAP_REASONS)
def test_every_scrap_reason_reaches_the_ledger(s: Stack, reason: str) -> None:
    site, sub = s["site"], s["sub"]
    open_po(s, "PO-S1", (("SKU-1", "100", 1000),))
    issue_challenge(s, "CH-S1", "DEL-S1", "PO-S1", "100")
    walk_to_blocked_103(site, delivery_id="DEL-S1", po_number="PO-S1", t_start=T0, prefix="S1")
    scrap = ScrapPayload(
        sku="SKU-1",
        uom_code="EA",
        units_decimal="4",
        scale_measured_grams=2_000,
        operator_badge_id="OP-07",
        reason_code=reason,
        photo_sha256="c" * 64,
    )
    when = T0 + timedelta(minutes=10)
    site.ingest_event(device_event("S1-SCR", "DEL-S1", "PO-S1", SiteEventType.SCRAP, when, scrap), now_utc=when)
    assert site.get_delivery_state("DEL-S1")["state"] == "SCRAP_RECORDED"
    verdict = site.drain_outbox(sub, now_utc=when + timedelta(minutes=1))[-1]
    assert (verdict.outcome, verdict.reject_code) == ("APPLIED", None)
    assert sub.line_balances("PO-S1", "SKU-1")["555_net"] == Decimal("4")


def test_the_site_names_each_quarantine_state_before_the_server_answers(s: Stack) -> None:
    site, sub = s["site"], s["sub"]
    open_po(s, "PO-S2", (("SKU-1", "100", 1000),))
    challenge = issue_challenge(s, "CH-S2", "DEL-S2", "PO-S2", "100")
    walk_to_blocked_103(site, delivery_id="DEL-S2", po_number="PO-S2", t_start=T0, prefix="S2")

    def send(event_id: str, event_type: SiteEventType, minute: int, payload) -> str:
        when = T0 + timedelta(minutes=minute)
        site.ingest_event(device_event(event_id, "DEL-S2", "PO-S2", event_type, when, payload), now_utc=when)
        return site.get_delivery_state("DEL-S2")["state"]

    assert site.get_delivery_state("DEL-S2")["state"] == "BLOCKED_103"
    back_to_the_carrier = Return124Payload(
        sku="SKU-1", uom_code="EA", rejected_decimal="20", inspector_badge_id="QA-01", carrier_ack_sha256="b" * 64
    )
    assert send("S2-RET", SiteEventType.RETURN_124, 10, back_to_the_carrier) == "RETURN_124_ISSUED"
    counted = blind_count(challenge, [("SKU-1", "80")])
    assert send("S2-CNT", SiteEventType.BLIND_COUNT, 11, counted) == "BLIND_COUNTED"  # counted; not yet released
    assert site.quarantine_occupancy() == 1

    released = site.drain_outbox(sub, now_utc=T0 + timedelta(minutes=12))[-1]
    assert released.delivery_state == "READY_FOR_SERVER_105"  # 80 counted + 20 returned = 100 expected
    assert site.get_delivery_state("DEL-S2")["state"] == "READY_FOR_SERVER_105" and site.quarantine_occupancy() == 0

    kinds = [expected_payload_kind(kind) for kind in (SiteEventType.GATE_ARRIVED, SiteEventType.DEPART, SiteEventType.SCRAP)]
    assert kinds == ["YARD_TELEMETRY", "YARD_TELEMETRY", "SCRAP"]
    with pytest.raises(ValidationError):
        ScrapPayload(
            sku="SKU-1",
            uom_code="EA",
            units_decimal="1",
            scale_measured_grams=500,
            operator_badge_id="OP-07",
            reason_code="SE_PERDIO",
            photo_sha256="c" * 64,
        )

    # A blocked receipt announced before the truck arrived is topped up by the count, never booked twice.
    open_po(s, "PO-S3", (("SKU-1", "100", 1000),))
    sub.record_movement(
        event_id="ASN-S3-103",
        po_number="PO-S3",
        delivery_id="DEL-S3",
        sku="SKU-1",
        uom_code="EA",
        movement_code="103",
        qty_decimal="100",
        ts_utc=T0,
    )
    assert site_receive(s, "PO-S3", "DEL-S3", "100", start=T0 + timedelta(hours=1)).delivery_state == (
        "READY_FOR_SERVER_105"
    )
    balances = sub.line_balances("PO-S3", "SKU-1")
    assert (balances["103_net"], balances["105_net"]) == (Decimal("100"), Decimal("100"))


# -- small promises ----------------------------------------------------------------------------------


def test_small_promises_hold(s: Stack) -> None:
    assert ensure_utc(datetime(2026, 11, 18, 14, 0, 0)) == T0  # a time with no zone is read as UTC
    with pytest.raises(ValueError, match="principal_id"):
        PublicKeyRegistry().register("   ", KeyPair.generate("alguien@empresa.cl").public_key)

    # A schema that fails on a borrowed connection is the caller's problem: the connection stays open.
    with pytest.raises(sqlite3.OperationalError):
        open_wal(s["conn"], "THIS IS NOT SQL;")
    assert s["conn"].execute("SELECT 1").fetchone() == (1,)

    lent, _ = open_wal(":memory:")
    try:  # a component closes the connection it opened, never one it was lent
        SimulatedExternalERP(lent).close()
        make_site(lent, supervisor_keys=PublicKeyRegistry()).close()
        assert lent.execute("SELECT 1").fetchone() == (1,)
    finally:
        lent.close()

    site_conn = s["site"].connection
    site_conn.execute("DELETE FROM site_identity")  # a site database whose owner was erased
    with pytest.raises(ValueError, match="no site has claimed"):
        run_control_plane_sql_audit(s["conn"], site_conn, "2026-11-01")


def test_each_component_can_own_its_database_and_lets_go_of_it(tmp_path: Path) -> None:
    cfo, buyer = KeyPair.generate("cfo@empresa.cl"), KeyPair.generate("buyer@empresa.cl")
    controller = AutonomyController(tmp_path / "autonomy.sqlite3")
    audit = PersistentAuditLedger(tmp_path / "audit.sqlite3")
    queue = ApprovalQueue(
        tmp_path / "queue.sqlite3",
        charter=make_charter(cfo, buyer),
        executive_keys=registry(cfo),
        approver_keys=registry(cfo, buyer),
        autonomy_controller=controller,
        clearance_key=CLEARANCE_KEY,
        now_utc=T0,
    )
    subledger = OperationalSubledger(
        tmp_path / "subledger.sqlite3", catalog=make_catalog(), site_gateway_key=SITE_KEY, challenge_secret=CHAL_KEY
    )
    assert controller.get_tier(DRAFT) == TIER_T1 and audit.count_entries() == 0
    for component in (queue, audit, controller, subledger):
        component.close()
    for database in sorted(tmp_path.glob("*.sqlite3")):
        database.unlink()  # on Windows this fails while any handle to the file is still open
    assert list(tmp_path.glob("*.sqlite3")) == []
