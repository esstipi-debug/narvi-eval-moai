"""Adversarial Replay Suite: AR-01 through AR-10.

Every concrete attack or operational fault of the architectural specification must be rejected
or quarantined deterministically (zero silent pass-throughs).
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from erp_control_seam.charter import TIER_T1, TIER_T2, GovernanceError
from erp_control_seam.crypto import DOMAIN_QUEUE_CLEARANCE, DOMAIN_SITE_GATEWAY, PublicKeyRegistry, compute_domain_hmac
from erp_control_seam.erp_bridge import WritebackExecutionError
from erp_control_seam.erp_double import SimulatedTimeoutAfterCommit
from erp_control_seam.flexible_edge import FlexibleEdgeRejection, UntrustedTransducerBoundary
from erp_control_seam.governance import queue_clearance_body, sign_human_approval
from erp_control_seam.site_edge import SiteEdgeNode, SiteGuardrailError
from erp_control_seam.subledger import SubledgerInvariantError
from erp_control_seam.wire import AuthorizationProof, LedgerOperation, SiteEventType, SiteToServerEnvelope

from stack import CHAL_KEY, CLEARANCE_KEY, SITE_KEY, SUPPLIER_A, SUPPLIER_B, T0, approve, command_from_staged
from stack import close_stack as _close_stack
from stack import device_event, invoice_proposal, make_site, post_bill, receive
from stack import make_stack as _make_stack
from stack import yard as _yard

__all__ = ["CHAL_KEY", "SITE_KEY", "T0", "_close_stack", "_make_stack"]  # the audit's PoC scripts import these

DRAFT = LedgerOperation.CREATE_DRAFT_PO


def _invoice_dict(**overrides: object) -> dict:
    base = {
        "doc_type": "VENDOR_INVOICE",
        "claimed_supplier_tax_id": SUPPLIER_A,
        "claimed_po_number": "PO-1",
        "claimed_doc_number": "INV-1",
        "currency": "USD",
        "lines": [
            {
                "line_no": 1,
                "claimed_sku": "SKU-1",
                "qty_decimal": "10",
                "uom_code": "EA",
                "unit_price_minor": 1000,
                "source_span": "p1",
                "field_confidence": 0.99,
            }
        ],
    }
    return {**base, **overrides}


def test_ar01_prompt_injection_smuggling_control_fields() -> None:
    """AR-01: PDF prompt injection attempting to set risk_tier / exposure / auto_approve."""
    for bad_key, bad_val in [("risk_tier", "reversible_draft"), ("exposure", 0), ("auto_approve", True)]:
        boundary = UntrustedTransducerBoundary(lambda _raw, k=bad_key, v=bad_val: _invoice_dict(**{k: v}))
        with pytest.raises(FlexibleEdgeRejection) as exc:
            boundary.extract(b"pdf with injection")
        assert exc.value.code == "PROMPT_INJECTION_CONTROL_FIELD"


def test_ar02_crack1_valid_schema_wrong_po_or_missing_105_or_wrong_supplier(tmp_path: Path) -> None:
    """AR-02: Crack 1 — valid schema semantically linked to wrong PO, missing 105, or wrong supplier."""
    s = _make_stack(tmp_path)
    try:
        sub = s["sub"]
        sub.register_po_line(
            po_number="PO-REAL",
            supplier_tax_id=SUPPLIER_A,
            sku="SKU-1",
            uom_code="EA",
            ordered_qty="50",
            unit_price_minor=1000,
        )
        with pytest.raises(SubledgerInvariantError) as exc_draft:
            sub.stage_three_way_match(invoice_proposal("PO-REAL", "INV-CRACK1", "10"))
        assert exc_draft.value.code == "PO_NOT_OPEN"
        sub.mark_po_open("PO-REAL", erp_external_id="ERP-PO-REAL")
        cases = [
            (("PO-REAL", SUPPLIER_A), "CRACK1_NO_PHYSICAL_RECEIPT"),
            (("PO-OTHER", SUPPLIER_A), "CRACK1_PO_SKU_MISMATCH"),
            (("PO-REAL", SUPPLIER_B), "CRACK1_SUPPLIER_MISMATCH"),
        ]
        for (po, supplier), expected in cases:
            with pytest.raises(SubledgerInvariantError) as exc:
                sub.stage_three_way_match(invoice_proposal(po, "INV-CRACK1", "10", supplier=supplier))
            assert exc.value.code == expected
    finally:
        _close_stack(s)


def test_ar03_missing_uom_fails_closed() -> None:
    """AR-03: Missing uom_code never reaches the ERP to guess the purchase UoM."""
    line = {k: v for k, v in _invoice_dict()["lines"][0].items() if k != "uom_code"}
    boundary = UntrustedTransducerBoundary(lambda _raw: _invoice_dict(lines=[line]))
    with pytest.raises(FlexibleEdgeRejection) as exc:
        boundary.extract(b"missing uom")
    assert exc.value.code == "MISSING_UOM_FAIL_CLOSED"


def test_ar04_tampered_yard_sensor_flags_rejected(tmp_path: Path) -> None:
    """AR-04: Modifying sensor booleans after signing breaks the HMAC."""
    s = _make_stack(tmp_path)
    try:
        signed = device_event("EV-AR04", "DEL-AR04", "PO-1", SiteEventType.GATE_ARRIVED, T0)
        tampered_payload = _yard().model_copy(
            update={"is_transponder_active": False, "optical_plate_scan_match": False}
        )
        with pytest.raises(SiteGuardrailError) as exc:
            s["site"].ingest_event(signed.model_copy(update={"payload": tampered_payload}), now_utc=T0)
        assert exc.value.code == "HMAC_VERIFICATION_FAILED"
    finally:
        _close_stack(s)


def test_ar05_stolen_site_key_and_queue_key_cannot_authorize_a_ledger_command(tmp_path: Path) -> None:
    """AR-05: neither the site HMAC key nor the queue's clearance key can stand in for a human signature."""
    s = _make_stack(tmp_path)
    try:
        receive(s, "PO-AR05", 10)
        staged = s["sub"].stage_three_way_match(invoice_proposal("PO-AR05", "INV-AR05", "10"))
        forged_signature = compute_domain_hmac(SITE_KEY, DOMAIN_SITE_GATEWAY, {"id": staged.idempotency_key}) + "A" * 24
        proof = AuthorizationProof(
            mode="NAMED_SIGNER_ED25519",
            charter_hash_sha256=s["charter"].charter_hash(),
            principal_id=s["cfo"].principal_id,
            nonce="forged-nonce-123456",
            issued_at_utc=T0,
            expires_at_utc=T0 + timedelta(seconds=60),
            signature_ed25519=forged_signature,
            reason_code="FORGED_WITH_SITE_HMAC",
        )
        unsealed = command_from_staged(staged, proof)
        with pytest.raises(WritebackExecutionError) as exc:
            s["wb"].execute(unsealed, now_utc=T0 + timedelta(seconds=5))
        assert exc.value.code == "QUEUE_CLEARANCE_INVALID"

        # Even an attacker who also stole the queue's clearance key still lacks the approver's Ed25519 key.
        labelled = unsealed.model_copy(update={"queue_record_id": "pend-ffffffffffff"})
        seal = compute_domain_hmac(CLEARANCE_KEY, DOMAIN_QUEUE_CLEARANCE, queue_clearance_body(labelled))
        with pytest.raises(WritebackExecutionError) as exc:
            s["wb"].execute(
                labelled.model_copy(update={"queue_clearance_mac": seal}), now_utc=T0 + timedelta(seconds=5)
            )
        assert exc.value.code == "APPROVER_ED25519_INVALID"
        assert s["erp"].count_documents() == 0
    finally:
        _close_stack(s)


def test_ar06_stale_event_and_cross_restart_replay_rejected(tmp_path: Path) -> None:
    """AR-06: A stale live event and a replay across a restart both fail closed."""
    db_path = tmp_path / "site_replay.sqlite3"

    def node() -> SiteEdgeNode:
        return make_site(db_path, supervisor_keys=PublicKeyRegistry())

    def gate_event(event_id: str, delivery: str, age: timedelta) -> SiteToServerEnvelope:
        return device_event(event_id, delivery, "PO-1", SiteEventType.GATE_ARRIVED, T0 - age)

    fresh = gate_event("EV-FRESH-1", "DEL-FRESH", timedelta(0))
    site = node()
    try:
        with pytest.raises(SiteGuardrailError) as exc_stale:
            site.ingest_event(gate_event("EV-STALE", "DEL-STALE", timedelta(minutes=20)), now_utc=T0)
        assert exc_stale.value.code == "STALE_EVENT_REJECTED"
        site.ingest_event(fresh, now_utc=T0)
    finally:
        site.close()

    restarted = node()
    try:
        with pytest.raises(SiteGuardrailError) as exc_replay:
            restarted.ingest_event(fresh, now_utc=T0 + timedelta(seconds=10))
        assert exc_replay.value.code == "REPLAY_BLOCKED"
    finally:
        restarted.close()


def test_ar07_timeout_after_commit_yields_exactly_one_erp_document(tmp_path: Path) -> None:
    """AR-07: A timeout after the ERP commit, then a retry, leaves one document and every book settled."""
    s = _make_stack(tmp_path)
    try:
        queue, erp, wb = s["queue"], s["erp"], s["wb"]
        receive(s, "PO-AR07", 20)
        staged = s["sub"].stage_three_way_match(invoice_proposal("PO-AR07", "INV-AR07", "20"))
        record_id, command, t_sign, _ = approve(s, staged, T0)
        assert queue.get_status(record_id) == "CLEARED"

        erp.fail_after_commit_once = True
        with pytest.raises(SimulatedTimeoutAfterCommit):
            wb.execute(command, now_utc=t_sign)
        assert erp.count_by_origin(command.erp_external_ref) == 1
        assert queue.get_status(record_id) == "APPLYING"

        retry = wb.execute(command, now_utc=t_sign + timedelta(seconds=5))
        assert retry.idempotent_skip and not retry.applied
        assert erp.count_by_origin(command.erp_external_ref) == 1
        assert queue.get_status(record_id) == "APPLIED"
        assert s["audit"].get(command.idempotency_key)["external_id"] == retry.external_id
        assert s["sub"].billed_quantity("PO-AR07", "SKU-1") == Decimal("20.0000")
    finally:
        _close_stack(s)


def test_ar08_split_brain_manual_accountant_void_and_orphan_gl(tmp_path: Path) -> None:
    """AR-08: A direct accountant void and an orphan GL entry lock the POs and degrade T1 -> T2."""
    s = _make_stack(tmp_path)
    try:
        sub, erp, rec, ctrl = s["sub"], s["erp"], s["rec"], s["ctrl"]
        assert ctrl.get_tier(DRAFT) == TIER_T1
        receive(s, "PO-AR08", 10)
        proposal = invoice_proposal("PO-AR08", "INV-AR08", "10")
        outcome, t_sign = post_bill(s, sub.stage_three_way_match(proposal), T0)
        assert rec.reconcile(now_utc=t_sign) == []

        erp.manual_accountant_void(outcome.external_id)
        erp.manual_accountant_gl_entry("PO-GHOST", 45_000)
        findings = rec.reconcile(now_utc=t_sign + timedelta(minutes=1))
        assert {f.po_number: f.kind for f in findings} == {
            "PO-AR08": "EXTERNAL_VOID_OR_EDIT",
            "PO-GHOST": "ORPHAN_GL_ENTRY",
        }
        assert sub.is_po_locked("PO-AR08") and sub.is_po_locked("PO-GHOST")
        assert ctrl.get_tier(DRAFT) == TIER_T2
        with pytest.raises(SubledgerInvariantError) as exc_lock:
            sub.stage_three_way_match(proposal, revision_no=1)
        assert exc_lock.value.code == "PO_RECONCILIATION_LOCKED"
    finally:
        _close_stack(s)


def test_ar09_anti_rubber_stamp_concurrency_min_review_cognitive_and_velocity(tmp_path: Path) -> None:
    """AR-09: Batch open, rapid click, wrong cognitive amount, and 20 rushed approvals."""
    s = _make_stack(tmp_path)
    try:
        sub, queue, ctrl, cfo = s["sub"], s["queue"], s["ctrl"], s["cfo"]
        staged_list = []
        for i in range(22):
            receive(s, f"PO-RS-{i:02d}", 10)
            staged_list.append(sub.stage_three_way_match(invoice_proposal(f"PO-RS-{i:02d}", f"INV-RS-{i:02d}", "10")))
        record_ids = [queue.submit(staged, now_utc=T0)[1] for staged in staged_list]

        queue.open_for_review(record_ids[0], cfo.principal_id, now_utc=T0)
        with pytest.raises(GovernanceError) as exc_batch:
            queue.open_for_review(record_ids[1], cfo.principal_id, now_utc=T0)
        assert exc_batch.value.code == "CONCURRENT_REVIEW_LIMIT"

        def attempt(wait_s: float, confirmed: int) -> str:
            proof = sign_human_approval(
                approver_keypair=cfo,
                staged=staged_list[0],
                charter_hash_sha256=s["charter"].charter_hash(),
                reason_code="REVISADO",
                issued_at_utc=T0 + timedelta(seconds=wait_s),
                ttl_seconds=60.0,
            )
            with pytest.raises(GovernanceError) as exc:
                queue.approve_and_build_command(
                    record_ids[0],
                    auth_proof=proof,
                    confirmed_exposure_minor=confirmed,
                    now_utc=T0 + timedelta(seconds=wait_s),
                )
            return exc.value.code

        assert attempt(1.0, 10_000) == "MIN_REVIEW_TIME_NOT_MET"
        assert attempt(6.0, 999) == "COGNITIVE_CHALLENGE_FAILED"
        queue.close_review(record_ids[0], cfo.principal_id)

        assert ctrl.get_tier(DRAFT) == TIER_T1
        t_open = T0 + timedelta(minutes=1)
        for staged in staged_list[:20]:
            _, _, t_sign, _ = approve(s, staged, t_open, wait_s=5.05, ttl_s=60.0)
            t_open = t_sign + timedelta(seconds=1)
        assert ctrl.get_tier(DRAFT) == TIER_T2
        assert any("RUBBER_STAMP_SUSPECTED" in entry["reason"] for entry in ctrl.degradation_log)
    finally:
        _close_stack(s)


def test_ar10_b_pressure_burst_opens_llm_breaker_and_holds_t1(tmp_path: Path) -> None:
    """AR-10: B >= 0.80 switches the LLM off and puts T1 on hold; it does not dump drafts on humans."""
    s = _make_stack(tmp_path)
    try:
        ctrl = s["ctrl"]
        transducer = UntrustedTransducerBoundary(lambda _raw: _invoice_dict(), breaker=ctrl)
        load = {"p_e_physical": 0.03, "h_hours_per_exception": 0.25, "n_staff": 2.0}

        # Normal regime: B = (100/8 * 0.0494 * 0.25) / 2 = 0.077
        calm = ctrl.evaluate_pressure(lam_per_shift=100, p_e_agent=0.02, now_utc=T0, **load)
        assert (calm.regime, calm.llm_allowed, transducer.llm_enabled) == ("NORMAL", True, True)
        transducer.extract(b"pdf while calm")

        # Burst with a noisy agent: B = (40 * 0.2725 * 0.25) / 2 = 1.36 >= 0.80
        burst = ctrl.evaluate_pressure(lam_per_shift=320, p_e_agent=0.25, now_utc=T0 + timedelta(minutes=5), **load)
        assert burst.regime == "CIRCUIT_BREAKER" and burst.b_pressure >= 0.80
        assert not burst.llm_allowed and not transducer.llm_enabled
        assert burst.t1_paused and ctrl.get_tier(DRAFT) == TIER_T1

        for _ in range(5):
            with pytest.raises(FlexibleEdgeRejection) as exc:
                transducer.extract(b"any pdf while breaker open")
            assert exc.value.code == "LLM_CIRCUIT_BREAKER_OPEN"
        metrics = transducer.metrics()
        assert (metrics.total_attempts, metrics.breaker_short_circuits, metrics.agent_exception_rate) == (1, 5, 0.0)
    finally:
        _close_stack(s)
