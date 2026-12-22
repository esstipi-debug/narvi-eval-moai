"""Permanent Phase P0 regression & hardening tests for erp-control-seam ([1A], [1B])."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from erp_control_seam.charter import GovernanceError, OperationEnvelope, SignedCharter
from erp_control_seam.governance import sign_human_approval, sign_reject
from erp_control_seam.sql_audit import run_control_plane_sql_audit
from erp_control_seam.wire import LedgerOperation, Taint
from stack import (
    SUPPLIER_A,
    SUPPLIER_B,
    T0,
    close_stack,
    make_charter,
    make_stack,
    registry,
)


def _code(exc_type: type[Exception], fn) -> str:
    with pytest.raises(exc_type) as err:
        fn()
    return err.value.code


# ---------------------------------------------------------------------------
# [1A] Split-Envelope Bypass in T1 Rolling Window
# ---------------------------------------------------------------------------


def test_1a_split_envelope_t1_escalates_to_owner_only() -> None:
    s = make_stack(None, max_loss_minor=50_000, draft_envelope_max=5_000, bill_envelope_max=5_000)
    try:
        sub, queue, wb, buyer, cfo, charter = (
            s["sub"],
            s["queue"],
            s["wb"],
            s["buyer"],
            s["cfo"],
            s["charter"],
        )
        po1 = sub.stage_draft_po_command(
            po_number="PO-SPLIT-1",
            supplier_tax_id=SUPPLIER_A,
            lines=[("SKU-1", "EA", "4.5", 1_000)],
        )
        route1, cmd1, verdict1 = queue.submit(po1, now_utc=T0)
        assert route1 == "STRAIGHT_THROUGH"
        assert verdict1.owner_only is False
        res1 = wb.execute(cmd1, now_utc=T0)
        assert res1.applied is True

        # Second $4,500 PO 30s later: 4,500 + 4,500 = 9,000 > draft_envelope_max (5,000),
        # even though 9,000 < charter.max_loss_minor (50,000).
        po2 = sub.stage_draft_po_command(
            po_number="PO-SPLIT-2",
            supplier_tax_id=SUPPLIER_A,
            lines=[("SKU-1", "EA", "4.5", 1_000)],
        )
        t2 = T0 + timedelta(seconds=30)
        route2, rec2_id, verdict2 = queue.submit(po2, now_utc=t2)
        assert route2 == "QUEUED"
        assert verdict2.owner_only is True
        assert "T1_ENVELOPE_CUMULATIVE_CAP_EXCEEDED" in verdict2.breaches

        # Buyer (non-owner of CREATE_DRAFT_PO envelope? Wait: buyer IS owner of CREATE_DRAFT_PO in make_charter!
        # Test explicit charter where cfo owns CREATE_DRAFT_PO and buyer is another signer.)
    finally:
        close_stack(s)


def test_1a_split_envelope_requires_envelope_owner_when_escalated() -> None:
    s = make_stack(None)
    try:
        cfo, buyer = s["cfo"], s["buyer"]
        charter = SignedCharter.mint(
            executive_keypair=cfo,
            charter_id="CH-OWN",
            version=1,
            max_loss_minor=50_000,
            min_review_seconds=5,
            signers=[cfo.principal_id, buyer.principal_id],
            envelopes=[
                OperationEnvelope(LedgerOperation.CREATE_DRAFT_PO, cfo.principal_id, 5_000, 5, True),
                OperationEnvelope(LedgerOperation.POST_VENDOR_BILL, cfo.principal_id, 5_000, 5, False),
            ],
        )
    finally:
        close_stack(s)

    from erp_control_seam.autonomy import AutonomyController
    from erp_control_seam.coordinator import ControlPlaneCoordinator
    from erp_control_seam.erp_bridge import IdempotentWritebackEngine, PersistentAuditLedger
    from erp_control_seam.erp_double import SimulatedExternalERP
    from erp_control_seam.governance import ApprovalQueue
    from erp_control_seam.subledger import OperationalSubledger
    from erp_control_seam.tx import open_wal
    from stack import CHAL_KEY, CLEARANCE_KEY, SITE_KEY, make_catalog

    conn, _ = open_wal(":memory:")
    ctrl = AutonomyController(conn)
    exec_keys = registry(cfo)
    approver_keys = registry(cfo, buyer)
    sub = OperationalSubledger(conn, catalog=make_catalog(), site_gateway_key=SITE_KEY, challenge_secret=CHAL_KEY)
    queue = ApprovalQueue(
        conn,
        charter=charter,
        executive_keys=exec_keys,
        approver_keys=approver_keys,
        autonomy_controller=ctrl,
        clearance_key=CLEARANCE_KEY,
        now_utc=T0,
    )
    audit = PersistentAuditLedger(conn)
    erp = SimulatedExternalERP(":memory:")
    engine = IdempotentWritebackEngine(
        audit_ledger=audit,
        erp=erp,
        charter=charter,
        executive_keys=exec_keys,
        approver_keys=approver_keys,
        clearance_key=CLEARANCE_KEY,
        exposure_valuer=sub.expected_exposure_minor,
    )
    wb = ControlPlaneCoordinator(subledger=sub, queue=queue, audit=audit, erp=erp, engine=engine, controller=ctrl)
    try:
        po1 = sub.stage_draft_po_command(
            po_number="PO-OWN-1", supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", "4.5", 1_000)]
        )
        route1, cmd1, _ = queue.submit(po1, now_utc=T0)
        assert route1 == "STRAIGHT_THROUGH"
        assert wb.execute(cmd1, now_utc=T0).applied is True

        po2 = sub.stage_draft_po_command(
            po_number="PO-OWN-2", supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", "4.5", 1_000)]
        )
        route2, rec2_id, verdict2 = queue.submit(po2, now_utc=T0 + timedelta(seconds=30))
        assert route2 == "QUEUED"
        assert verdict2.owner_only is True
        assert "T1_ENVELOPE_CUMULATIVE_CAP_EXCEEDED" in verdict2.breaches

        t_open = T0 + timedelta(seconds=31)
        t_sign = t_open + timedelta(seconds=6)
        queue.open_for_review(rec2_id, buyer.principal_id, now_utc=t_open)
        buyer_proof = sign_human_approval(
            approver_keypair=buyer,
            staged=po2,
            charter_hash_sha256=charter.charter_hash(),
            reason_code="TRY_NON_OWNER",
            issued_at_utc=t_sign,
        )
        assert (
            _code(
                GovernanceError,
                lambda: queue.approve_and_build_command(
                    rec2_id,
                    auth_proof=buyer_proof,
                    confirmed_exposure_minor=po2.computed_exposure_minor,
                    now_utc=t_sign,
                ),
            )
            == "APPROVER_INSUFFICIENT_AUTHORITY"
        )
        queue.close_review(rec2_id, buyer.principal_id)

        queue.open_for_review(rec2_id, cfo.principal_id, now_utc=t_sign)
        t_cfo = t_sign + timedelta(seconds=6)
        cfo_proof = sign_human_approval(
            approver_keypair=cfo,
            staged=po2,
            charter_hash_sha256=charter.charter_hash(),
            reason_code="OWNER_APPROVED",
            issued_at_utc=t_cfo,
        )
        cmd2 = queue.approve_and_build_command(
            rec2_id,
            auth_proof=cfo_proof,
            confirmed_exposure_minor=po2.computed_exposure_minor,
            now_utc=t_cfo,
        )
        assert wb.execute(cmd2, now_utc=t_cfo).applied is True
    finally:
        for obj in (sub, queue, audit, erp, ctrl):
            obj.close()
        conn.close()


def test_1a_rolling_window_persists_across_sqlite_restart(tmp_path: Path) -> None:
    s1 = make_stack(tmp_path, max_loss_minor=50_000, draft_envelope_max=5_000, bill_envelope_max=5_000)
    try:
        po1 = s1["sub"].stage_draft_po_command(
            po_number="PO-RST-1", supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", "4.5", 1_000)]
        )
        route1, cmd1, _ = s1["queue"].submit(po1, now_utc=T0)
        assert route1 == "STRAIGHT_THROUGH"
        assert s1["wb"].execute(cmd1, now_utc=T0).applied is True
    finally:
        close_stack(s1)

    s2 = make_stack(tmp_path, reuse=s1)
    try:
        po2 = s2["sub"].stage_draft_po_command(
            po_number="PO-RST-2", supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", "4.5", 1_000)]
        )
        route2, _, verdict2 = s2["queue"].submit(po2, now_utc=T0 + timedelta(hours=12))
        assert route2 == "QUEUED"
        assert verdict2.owner_only is True
        assert "T1_ENVELOPE_CUMULATIVE_CAP_EXCEEDED" in verdict2.breaches
    finally:
        close_stack(s2)


def test_1a_rolling_window_expires_after_24h() -> None:
    s = make_stack(None, max_loss_minor=50_000, draft_envelope_max=5_000, bill_envelope_max=5_000)
    try:
        po1 = s["sub"].stage_draft_po_command(
            po_number="PO-EXP-1", supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", "4.5", 1_000)]
        )
        route1, cmd1, _ = s["queue"].submit(po1, now_utc=T0)
        assert route1 == "STRAIGHT_THROUGH"
        assert s["wb"].execute(cmd1, now_utc=T0).applied is True

        po2 = s["sub"].stage_draft_po_command(
            po_number="PO-EXP-2", supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", "4.5", 1_000)]
        )
        route2, cmd2, verdict2 = s["queue"].submit(po2, now_utc=T0 + timedelta(hours=24, seconds=1))
        assert route2 == "STRAIGHT_THROUGH"
        assert verdict2.owner_only is False
        assert s["wb"].execute(cmd2, now_utc=T0 + timedelta(hours=24, seconds=1)).applied is True
    finally:
        close_stack(s)


def test_1a_rollback_and_replay_does_not_reset_window() -> None:
    s = make_stack(None, max_loss_minor=50_000, draft_envelope_max=5_000, bill_envelope_max=5_000)
    try:
        po1 = s["sub"].stage_draft_po_command(
            po_number="PO-RB-1", supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", "4.5", 1_000)]
        )
        route1, cmd1, _ = s["queue"].submit(po1, now_utc=T0)
        assert route1 == "STRAIGHT_THROUGH"
        assert s["wb"].execute(cmd1, now_utc=T0).applied is True

        # Rolling back PO-RB-1 must NOT reset its 24h T1 exposure consumption.
        s["wb"].rollback_draft(cmd1.idempotency_key, reason="TEST_RB", now_utc=T0 + timedelta(seconds=10))

        po2 = s["sub"].stage_draft_po_command(
            po_number="PO-RB-2", supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", "4.5", 1_000)]
        )
        route2, _, verdict2 = s["queue"].submit(po2, now_utc=T0 + timedelta(seconds=60))
        assert route2 == "QUEUED"
        assert verdict2.owner_only is True
        assert "T1_ENVELOPE_CUMULATIVE_CAP_EXCEEDED" in verdict2.breaches
    finally:
        close_stack(s)


def test_1a_rejected_and_expired_queued_items_do_not_consume_t1_window() -> None:
    s = make_stack(None, max_loss_minor=50_000, draft_envelope_max=5_000, bill_envelope_max=5_000)
    try:
        # 1) Queued item rejected by reviewer -> never cleared T1 -> does not consume T1 envelope window.
        po_q1 = s["sub"].stage_draft_po_command(
            po_number="PO-REJ-1",
            supplier_tax_id=SUPPLIER_A,
            lines=[("SKU-1", "EA", "4.5", 1_000)],
            source_taint=Taint.UNTRUSTED_AI,
        )
        route_q1, rec_q1, _ = s["queue"].submit(po_q1, now_utc=T0)
        assert route_q1 == "QUEUED"
        rej_proof = sign_reject(
            approver_keypair=s["cfo"],
            record_id=rec_q1,
            idempotency_key=po_q1.idempotency_key,
            reason_code="NO_NEEDED",
            issued_at_utc=T0 + timedelta(seconds=5),
        )
        s["queue"].reject(rec_q1, proof=rej_proof, now_utc=T0 + timedelta(seconds=5))

        # 2) Pending/applying item that becomes EXPIRED on a closed PO without T1 clearance does not consume T1 window.
        po_q2 = s["sub"].stage_draft_po_command(
            po_number="PO-EXPPEND-2",
            supplier_tax_id=SUPPLIER_A,
            lines=[("SKU-1", "EA", "6", 1_000)],
        )
        route_q2, rec_q2, _ = s["queue"].submit(po_q2, now_utc=T0 + timedelta(seconds=10))
        assert route_q2 == "QUEUED"
        t_open = T0 + timedelta(seconds=11)
        t_sign = t_open + timedelta(seconds=6)
        s["queue"].open_for_review(rec_q2, s["buyer"].principal_id, now_utc=t_open)
        proof_q2 = sign_human_approval(
            approver_keypair=s["buyer"],
            staged=po_q2,
            charter_hash_sha256=s["charter"].charter_hash(),
            reason_code="WILL_EXPIRE",
            issued_at_utc=t_sign,
        )
        cmd_q2 = s["queue"].approve_and_build_command(
            rec_q2,
            auth_proof=proof_q2,
            confirmed_exposure_minor=po_q2.computed_exposure_minor,
            now_utc=t_sign,
        )
        # Simulate crash in APPLYING + PO no longer draft -> recover_stale_applying marks item EXPIRED
        s["erp"].stall_before_commit_once = True
        with pytest.raises(Exception):
            s["wb"].execute(cmd_q2, now_utc=t_sign)
        s["conn"].execute("UPDATE purchase_order_headers SET status = 'CLOSED' WHERE po_number = 'PO-EXPPEND-2'")
        res_rec = s["wb"].recover_stale_applying(s["erp"].find_by_origin, now_utc=t_sign + timedelta(seconds=65))
        assert res_rec["expired"] == 1
        assert s["queue"].get_status(rec_q2) == "EXPIRED"

        # Next legitimate T1 order must still clear STRAIGHT_THROUGH.
        po_ok = s["sub"].stage_draft_po_command(
            po_number="PO-OK-1",
            supplier_tax_id=SUPPLIER_A,
            lines=[("SKU-1", "EA", "4.5", 1_000)],
        )
        route_ok, cmd_ok, verdict_ok = s["queue"].submit(po_ok, now_utc=t_sign + timedelta(seconds=70))
        assert route_ok == "STRAIGHT_THROUGH"
        assert verdict_ok.owner_only is False
        assert s["wb"].execute(cmd_ok, now_utc=t_sign + timedelta(seconds=70)).applied is True
    finally:
        close_stack(s)


def test_1a_currency_and_supplier_isolation() -> None:
    s = make_stack(None, max_loss_minor=50_000, draft_envelope_max=5_000, bill_envelope_max=5_000)
    try:
        # 1) $4,500 USD to SUPPLIER_A
        po_a_usd = s["sub"].stage_draft_po_command(
            po_number="PO-ISO-A-USD",
            supplier_tax_id=SUPPLIER_A,
            lines=[("SKU-1", "EA", "4.5", 1_000)],
            currency="USD",
        )
        r1, cmd1, _ = s["queue"].submit(po_a_usd, now_utc=T0)
        assert r1 == "STRAIGHT_THROUGH"
        assert s["wb"].execute(cmd1, now_utc=T0).applied is True

        # 2) $4,500 USD to SUPPLIER_B must NOT collide with SUPPLIER_A's envelope window
        po_b_usd = s["sub"].stage_draft_po_command(
            po_number="PO-ISO-B-USD",
            supplier_tax_id=SUPPLIER_B,
            lines=[("SKU-1", "EA", "4.5", 1_000)],
            currency="USD",
        )
        r2, cmd2, v2 = s["queue"].submit(po_b_usd, now_utc=T0 + timedelta(seconds=10))
        assert r2 == "STRAIGHT_THROUGH"
        assert v2.owner_only is False
        assert s["wb"].execute(cmd2, now_utc=T0 + timedelta(seconds=10)).applied is True

        # 3) $4,500 CLP to SUPPLIER_A must NOT mix with USD for SUPPLIER_A
        po_a_clp = s["sub"].stage_draft_po_command(
            po_number="PO-ISO-A-CLP",
            supplier_tax_id=SUPPLIER_A,
            lines=[("SKU-1", "EA", "4.5", 1_000)],
            currency="CLP",
        )
        r3, cmd3, v3 = s["queue"].submit(po_a_clp, now_utc=T0 + timedelta(seconds=20))
        assert r3 == "STRAIGHT_THROUGH"
        assert v3.owner_only is False
        assert s["wb"].execute(cmd3, now_utc=T0 + timedelta(seconds=20)).applied is True
    finally:
        close_stack(s)


# ---------------------------------------------------------------------------
# [1B] SoD in T2 for Taint.UNTRUSTED_AI with cryptographic binding
# ---------------------------------------------------------------------------


def test_1b_untrusted_ai_self_approval_forbidden_without_override() -> None:
    s = make_stack(None, max_loss_minor=50_000, draft_envelope_max=5_000, bill_envelope_max=5_000)
    try:
        sub, queue, buyer, charter = s["sub"], s["queue"], s["buyer"], s["charter"]
        staged = sub.stage_draft_po_command(
            po_number="PO-AI-SELF",
            supplier_tax_id=SUPPLIER_A,
            lines=[("SKU-1", "EA", "4", 1_000)],
            source_taint=Taint.UNTRUSTED_AI,
            initiator_id=buyer.principal_id,
        )
        route, rec_id, _ = queue.submit(staged, now_utc=T0)
        assert route == "QUEUED"
        t_open = T0 + timedelta(seconds=1)
        t_sign = t_open + timedelta(seconds=6)
        queue.open_for_review(rec_id, buyer.principal_id, now_utc=t_open)
        proof = sign_human_approval(
            approver_keypair=buyer,
            staged=staged,
            charter_hash_sha256=charter.charter_hash(),
            reason_code="SELF_TRY",
            issued_at_utc=t_sign,
        )
        assert (
            _code(
                GovernanceError,
                lambda: queue.approve_and_build_command(
                    rec_id,
                    auth_proof=proof,
                    confirmed_exposure_minor=staged.computed_exposure_minor,
                    now_utc=t_sign,
                ),
            )
            == "SOD_SELF_APPROVAL_FORBIDDEN"
        )
    finally:
        close_stack(s)


def test_1b_untrusted_ai_missing_initiator_fails_closed() -> None:
    s = make_stack(None, max_loss_minor=50_000, draft_envelope_max=5_000, bill_envelope_max=5_000)
    try:
        sub, queue, cfo, charter = s["sub"], s["queue"], s["cfo"], s["charter"]
        staged = sub.stage_draft_po_command(
            po_number="PO-AI-NOINIT",
            supplier_tax_id=SUPPLIER_A,
            lines=[("SKU-1", "EA", "4", 1_000)],
            source_taint=Taint.UNTRUSTED_AI,
            initiator_id=None,
        )
        route, rec_id, _ = queue.submit(staged, now_utc=T0)
        assert route == "QUEUED"
        t_open = T0 + timedelta(seconds=1)
        t_sign = t_open + timedelta(seconds=6)
        queue.open_for_review(rec_id, cfo.principal_id, now_utc=t_open)
        proof = sign_human_approval(
            approver_keypair=cfo,
            staged=staged,
            charter_hash_sha256=charter.charter_hash(),
            reason_code="NO_INIT_TRY",
            issued_at_utc=t_sign,
        )
        assert (
            _code(
                GovernanceError,
                lambda: queue.approve_and_build_command(
                    rec_id,
                    auth_proof=proof,
                    confirmed_exposure_minor=staged.computed_exposure_minor,
                    now_utc=t_sign,
                ),
            )
            == "SOD_INITIATOR_REQUIRED"
        )
    finally:
        close_stack(s)


def test_1b_untrusted_ai_distinct_approver_succeeds() -> None:
    s = make_stack(None, max_loss_minor=50_000, draft_envelope_max=5_000, bill_envelope_max=5_000)
    try:
        sub, queue, wb, buyer, cfo, charter = (
            s["sub"],
            s["queue"],
            s["wb"],
            s["buyer"],
            s["cfo"],
            s["charter"],
        )
        staged = sub.stage_draft_po_command(
            po_number="PO-AI-DISTINCT",
            supplier_tax_id=SUPPLIER_A,
            lines=[("SKU-1", "EA", "4", 1_000)],
            source_taint=Taint.UNTRUSTED_AI,
            initiator_id=buyer.principal_id,
        )
        route, rec_id, _ = queue.submit(staged, now_utc=T0)
        assert route == "QUEUED"
        t_open = T0 + timedelta(seconds=1)
        t_sign = t_open + timedelta(seconds=6)
        queue.open_for_review(rec_id, cfo.principal_id, now_utc=t_open)
        proof = sign_human_approval(
            approver_keypair=cfo,
            staged=staged,
            charter_hash_sha256=charter.charter_hash(),
            reason_code="INDEPENDENT_REVIEW",
            issued_at_utc=t_sign,
        )
        cmd = queue.approve_and_build_command(
            rec_id,
            auth_proof=proof,
            confirmed_exposure_minor=staged.computed_exposure_minor,
            now_utc=t_sign,
        )
        assert wb.execute(cmd, now_utc=t_sign).applied is True
        entry = s["audit"].get(cmd.idempotency_key)
        assert entry["initiator_id"] == buyer.principal_id
        assert entry["sod_override_reason"] is None
    finally:
        close_stack(s)


def test_1b_untrusted_ai_owner_override_cryptographically_bound() -> None:
    s = make_stack(None, max_loss_minor=50_000, draft_envelope_max=5_000, bill_envelope_max=5_000)
    try:
        sub, queue, wb, buyer, charter = s["sub"], s["queue"], s["wb"], s["buyer"], s["charter"]
        # In make_charter, buyer is the owner of CREATE_DRAFT_PO.
        staged = sub.stage_draft_po_command(
            po_number="PO-AI-OVR",
            supplier_tax_id=SUPPLIER_A,
            lines=[("SKU-1", "EA", "4", 1_000)],
            source_taint=Taint.UNTRUSTED_AI,
            initiator_id=buyer.principal_id,
        )
        route, rec_id, _ = queue.submit(staged, now_utc=T0)
        assert route == "QUEUED"
        t_open = T0 + timedelta(seconds=1)
        t_sign = t_open + timedelta(seconds=6)
        queue.open_for_review(rec_id, buyer.principal_id, now_utc=t_open)
        proof = sign_human_approval(
            approver_keypair=buyer,
            staged=staged,
            charter_hash_sha256=charter.charter_hash(),
            reason_code="SOLO_OWNER_SIGN",
            issued_at_utc=t_sign,
            sod_override_reason="SOLO_OWNER_PRE_REVENUE",
        )
        cmd = queue.approve_and_build_command(
            rec_id,
            auth_proof=proof,
            confirmed_exposure_minor=staged.computed_exposure_minor,
            now_utc=t_sign,
        )
        assert wb.execute(cmd, now_utc=t_sign).applied is True
        entry = s["audit"].get(cmd.idempotency_key)
        assert entry["initiator_id"] == buyer.principal_id
        assert entry["sod_override_reason"] == "SOLO_OWNER_PRE_REVENUE"

        # Clean control-plane SQL audit passes with 0 violations on valid owner-override record.
        unproven = {
            k: v for k, v in run_control_plane_sql_audit(s["conn"], s["site"].connection, "2026-01-01").items() if v
        }
        assert not unproven, f"unexpected SQL audit violations: {unproven}"
    finally:
        close_stack(s)


def test_1b_untrusted_ai_non_owner_override_refused() -> None:
    s = make_stack(None, max_loss_minor=50_000, draft_envelope_max=5_000, bill_envelope_max=5_000)
    try:
        sub, queue, cfo, buyer, charter = s["sub"], s["queue"], s["cfo"], s["buyer"], s["charter"]
        # In make_charter, CREATE_DRAFT_PO is owned by buyer, NOT cfo.
        # If cfo tries to self-approve with an override on an envelope they do not own -> refused.
        staged = sub.stage_draft_po_command(
            po_number="PO-AI-NONOWN",
            supplier_tax_id=SUPPLIER_A,
            lines=[("SKU-1", "EA", "4", 1_000)],
            source_taint=Taint.UNTRUSTED_AI,
            initiator_id=cfo.principal_id,
        )
        route, rec_id, _ = queue.submit(staged, now_utc=T0)
        assert route == "QUEUED"
        t_open = T0 + timedelta(seconds=1)
        t_sign = t_open + timedelta(seconds=6)
        queue.open_for_review(rec_id, cfo.principal_id, now_utc=t_open)
        proof = sign_human_approval(
            approver_keypair=cfo,
            staged=staged,
            charter_hash_sha256=charter.charter_hash(),
            reason_code="NON_OWNER_OVR",
            issued_at_utc=t_sign,
            sod_override_reason="ILLEGAL_NON_OWNER_OVERRIDE",
        )
        assert (
            _code(
                GovernanceError,
                lambda: queue.approve_and_build_command(
                    rec_id,
                    auth_proof=proof,
                    confirmed_exposure_minor=staged.computed_exposure_minor,
                    now_utc=t_sign,
                ),
            )
            == "SOD_OVERRIDE_OWNER_ONLY"
        )
    finally:
        close_stack(s)


def test_1b_charter_policy_flag_bound_in_hash_and_signature() -> None:
    s = make_stack(None)
    try:
        cfo, buyer = s["cfo"], s["buyer"]
        exec_keys = registry(cfo)
        ch_sod = SignedCharter.mint(
            executive_keypair=cfo,
            charter_id="CH-SOD",
            version=1,
            max_loss_minor=50_000,
            min_review_seconds=5,
            signers=[cfo.principal_id, buyer.principal_id],
            envelopes=[OperationEnvelope(LedgerOperation.CREATE_DRAFT_PO, buyer.principal_id, 5_000, 5, True)],
            require_sod_for_untrusted_ai=True,
        )
        ch_no_sod = SignedCharter.mint(
            executive_keypair=cfo,
            charter_id="CH-SOD",
            version=1,
            max_loss_minor=50_000,
            min_review_seconds=5,
            signers=[cfo.principal_id, buyer.principal_id],
            envelopes=[OperationEnvelope(LedgerOperation.CREATE_DRAFT_PO, buyer.principal_id, 5_000, 5, True)],
            require_sod_for_untrusted_ai=False,
        )
        assert ch_sod.charter_hash() != ch_no_sod.charter_hash()
        assert ch_sod.verify(exec_keys) is True
        tampered = SignedCharter(
            charter_id=ch_sod.charter_id,
            signed_by=ch_sod.signed_by,
            version=ch_sod.version,
            max_loss_minor=ch_sod.max_loss_minor,
            min_review_seconds=ch_sod.min_review_seconds,
            signers=ch_sod.signers,
            envelopes=ch_sod.envelopes,
            signature_ed25519=ch_sod.signature_ed25519,
            require_sod_for_untrusted_ai=False,
        )
        assert tampered.verify(exec_keys) is False
    finally:
        close_stack(s)


def test_1b_trusted_core_and_verified_doc_have_zero_friction() -> None:
    s = make_stack(None, max_loss_minor=50_000, draft_envelope_max=5_000, bill_envelope_max=5_000)
    try:
        sub, queue, wb, buyer, charter = s["sub"], s["queue"], s["wb"], s["buyer"], s["charter"]
        # Even when routed T2 (e.g. > envelope), VERIFIED_DOC self-approval with same initiator succeeds (envelope owner = buyer).
        staged = sub.stage_draft_po_command(
            po_number="PO-VDOC-SELF",
            supplier_tax_id=SUPPLIER_A,
            lines=[("SKU-1", "EA", "10", 1_000)],
            source_taint=Taint.VERIFIED_DOC,
            initiator_id=buyer.principal_id,
        )
        route, rec_id, _ = queue.submit(staged, now_utc=T0)
        assert route == "QUEUED"
        t_open = T0 + timedelta(seconds=1)
        t_sign = t_open + timedelta(seconds=6)
        queue.open_for_review(rec_id, buyer.principal_id, now_utc=t_open)
        proof = sign_human_approval(
            approver_keypair=buyer,
            staged=staged,
            charter_hash_sha256=charter.charter_hash(),
            reason_code="VERIFIED_DOC_OK",
            issued_at_utc=t_sign,
        )
        cmd = queue.approve_and_build_command(
            rec_id,
            auth_proof=proof,
            confirmed_exposure_minor=staged.computed_exposure_minor,
            now_utc=t_sign,
        )
        assert wb.execute(cmd, now_utc=t_sign).applied is True

        # And TRUSTED_CORE with initiator_id == buyer passes T1 straight through without friction.
        staged_tc = sub.stage_draft_po_command(
            po_number="PO-TC-OK",
            supplier_tax_id=SUPPLIER_A,
            lines=[("SKU-1", "EA", "2", 1_000)],
            source_taint=Taint.TRUSTED_CORE,
            initiator_id=buyer.principal_id,
        )
        r_tc, cmd_tc, _ = queue.submit(staged_tc, now_utc=T0 + timedelta(seconds=20))
        assert r_tc == "STRAIGHT_THROUGH"
        assert wb.execute(cmd_tc, now_utc=T0 + timedelta(seconds=20)).applied is True
    finally:
        close_stack(s)
