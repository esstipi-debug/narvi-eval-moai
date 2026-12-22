"""Second lines of defense and input validation: the refusals no ordinary flow reaches.

Each layer is tested on its own, by handing it what the layer before it would have stopped: a
command sealed by a compromised queue, a proof signed outside the rules, an order or a movement
that does not fit the catalog.
"""

from __future__ import annotations

import dataclasses
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from erp_control_seam import demo
from erp_control_seam.autonomy import exception_pressure, sign_promotion
from erp_control_seam.charter import GovernanceError, OperationEnvelope, SignedCharter
from erp_control_seam.coordinator import ControlPlaneCoordinator
from erp_control_seam.crypto import (
    DOMAIN_APPROVAL,
    DOMAIN_QUEUE_CLEARANCE,
    KeyPair,
    canonical_hash,
    compute_domain_hmac,
)
from erp_control_seam.erp_bridge import PersistentAuditLedger, WritebackExecutionError
from erp_control_seam.erp_double import SimulatedTimeoutInFlight
from erp_control_seam.flexible_edge import FlexibleEdgeRejection, UntrustedTransducerBoundary
from erp_control_seam.proofs import (
    build_approval_signing_payload,
    queue_clearance_body,
    sign_human_approval,
    sign_unlock,
)
from erp_control_seam.subledger import SubledgerInvariantError
from erp_control_seam.tx import open_wal, sqlite_savepoint
from erp_control_seam.wire import (
    AuthorizationProof,
    LedgerOperation,
    RiskTier,
    SignedLedgerCommand,
    SiteEventType,
    SiteToServerEnvelope,
    normalize_decimal_str,
)

from stack import (
    CLEARANCE_KEY,
    SITE_KEY,
    SUPPLIER_A,
    SUPPLIER_B,
    T0,
    Stack,
    approve,
    close_stack,
    command_from_staged,
    device_event,
    invoice_proposal,
    make_stack,
    receive,
    yard,
)

DRAFT, BILL = LedgerOperation.CREATE_DRAFT_PO, LedgerOperation.POST_VENDOR_BILL


@pytest.fixture()
def s(tmp_path: Path):
    stack = make_stack(tmp_path, bill_envelope_max=5_000, draft_envelope_max=5_000)
    try:
        yield stack
    finally:
        close_stack(stack)


def _code(error: type[Exception], action) -> str:
    with pytest.raises(error) as exc:
        action()
    return exc.value.code


def _resealed(command: SignedLedgerCommand) -> SignedLedgerCommand:
    """What a compromised queue (or a thief of its key) can do: seal anything."""
    seal = compute_domain_hmac(CLEARANCE_KEY, DOMAIN_QUEUE_CLEARANCE, queue_clearance_body(command))
    return command.model_copy(update={"queue_clearance_mac": seal})


def _rehashed(command: SignedLedgerCommand, **changes: object) -> SignedLedgerCommand:
    altered = command.model_copy(update=changes)
    return altered.model_copy(update={"content_hash_sha256": canonical_hash(altered.canonical_content_body())})


def _approved_bill(stack: Stack, po: str, doc: str, minutes: int = 0):
    """A 10,000 bill (above the 5,000 envelope) approved by its owner, the CFO."""
    receive(stack, po, 10)
    staged = stack["sub"].stage_three_way_match(invoice_proposal(po, doc, "10"))
    _, command, t_sign, _ = approve(stack, staged, T0 + timedelta(minutes=minutes))
    return staged, command, t_sign


def test_engine_refuses_what_a_compromised_queue_could_seal(s: Stack) -> None:
    wb, cfo, buyer, charter, engine = s["wb"], s["cfo"], s["buyer"], s["charter"], s["engine"]
    staged, command, t_sign = _approved_bill(s, "PO-D1", "INV-D1")
    auth = command.authorization

    def with_auth(**changes: object) -> SignedLedgerCommand:
        return _resealed(command.model_copy(update={"authorization": auth.model_copy(update=changes)}))

    window = {"issued_at_utc": t_sign, "expires_at_utc": t_sign + timedelta(seconds=600)}
    slow_body = build_approval_signing_payload(
        idempotency_key=staged.idempotency_key,
        erp_external_ref=staged.erp_external_ref,
        content_hash_sha256=staged.content_hash_sha256,
        charter_hash_sha256=charter.charter_hash(),
        mode="NAMED_SIGNER_ED25519",
        principal_id=cfo.principal_id,
        nonce="ten-minute-nonce-0001",
        reason_code="SIN_APURO",
        initiator_id=staged.initiator_id,
        **window,
    )
    ten_minutes = with_auth(
        nonce="ten-minute-nonce-0001",
        reason_code="SIN_APURO",
        signature_ed25519=cfo.sign(DOMAIN_APPROVAL, slow_body),
        **window,
    )

    draft = s["sub"].stage_draft_po_command(
        po_number="PO-D2", supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", "10", 1000)]
    )
    route, record_id, _ = s["queue"].submit(draft, now_utc=T0)
    assert route == "QUEUED"  # 10,000 is above the draft envelope: the queue itself would never clear it unattended
    standing = AuthorizationProof(
        mode="STANDING_CHARTER",
        charter_hash_sha256=charter.charter_hash(),
        principal_id=charter.standing_principal_id,
        nonce="t1-forged-00000001",
        issued_at_utc=t_sign,
        expires_at_utc=t_sign + timedelta(seconds=60),
        signature_ed25519=None,
        reason_code="T1_STANDING_CHARTER_IN_BAND",
    )
    unattended = command_from_staged(draft, standing).model_copy(update={"queue_record_id": record_id})
    impersonated = unattended.model_copy(update={"authorization": standing.model_copy(update={"principal_id": "llm"})})

    refused = {
        "RISK_TIER_MISMATCH": _resealed(_rehashed(command, risk_tier=RiskTier.REVERSIBLE_DRAFT)),
        "CHARTER_HASH_MISMATCH": with_auth(charter_hash_sha256="0" * 64),
        "EXPOSURE_MISMATCH": _resealed(_rehashed(command, computed_exposure_minor=1)),
        "RESERVED_SIGNER": with_auth(principal_id="system"),
        "UNAUTHORIZED_SIGNER": with_auth(principal_id="intruso@otra.cl"),
        "APPROVER_INSUFFICIENT_AUTHORITY": with_auth(principal_id=buyer.principal_id),
        "APPROVAL_TTL_EXCEEDED": ten_minutes,
        "T1_NOT_ALLOWED_BY_CHARTER": _resealed(unattended),
        "STANDING_PRINCIPAL_MISMATCH": _resealed(impersonated),
    }
    for expected, forged in refused.items():
        assert _code(WritebackExecutionError, lambda c=forged: wb.execute(c, now_utc=t_sign)) == expected

    # The Charter the engine holds is checked on every command, not only when the engine is built.
    def minted(**terms: object) -> SignedCharter:
        base = {
            "executive_keypair": cfo,
            "charter_id": charter.charter_id,
            "version": charter.version,
            "max_loss_minor": charter.max_loss_minor,
            "min_review_seconds": 5,
            "signers": list(charter.signers),
            "envelopes": list(charter.envelopes),
        }
        return SignedCharter.mint(**{**base, **terms})

    no_bill_envelope = minted(envelopes=[e for e in charter.envelopes if e.operation == DRAFT])
    one_cent_cap = minted(max_loss_minor=1)
    swaps = [
        (dataclasses.replace(charter, max_loss_minor=10**9), command, "CHARTER_INVALID"),  # edited in memory
        (no_bill_envelope, with_auth(charter_hash_sha256=no_bill_envelope.charter_hash()), "NO_ENVELOPE_FOR_OPERATION"),
        (one_cent_cap, with_auth(charter_hash_sha256=one_cent_cap.charter_hash()), "EXCEEDS_CHARTER_MAX_LOSS"),
    ]
    try:
        for held, forged, expected in swaps:
            engine.charter = held
            assert _code(WritebackExecutionError, lambda c=forged: wb.execute(c, now_utc=t_sign)) == expected
    finally:
        engine.charter = charter
    assert s["erp"].count_documents() == 0
    assert wb.execute(command, now_utc=t_sign).applied  # the genuine command still goes through


def test_engine_blocks_compromised_queue_split_t1_and_sod_bypass(tmp_path: Path) -> None:
    """Even if ApprovalQueue (and its HMAC key) is compromised, IdempotentWritebackEngine blocks [1A] & [1B]."""
    from erp_control_seam.wire import Taint

    s = make_stack(tmp_path, max_loss_minor=50_000, draft_envelope_max=5_000, bill_envelope_max=5_000)
    try:
        sub, queue, wb, buyer, cfo, charter = (
            s["sub"],
            s["queue"],
            s["wb"],
            s["buyer"],
            s["cfo"],
            s["charter"],
        )
        # 1) Legitimate first T1 draft PO ($4,500 <= 5,000) applies.
        po1 = sub.stage_draft_po_command(
            po_number="PO-CQ-1", supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", "4.5", 1_000)]
        )
        route1, cmd1, _ = queue.submit(po1, now_utc=T0)
        assert route1 == "STRAIGHT_THROUGH"
        assert wb.execute(cmd1, now_utc=T0).applied is True

        # 2) Compromised queue forges a STANDING_CHARTER command for a second $4,500 draft PO 30s later:
        #    IdempotentWritebackEngine independently enforces the 24h rolling envelope cap over audit_entries!
        t2 = T0 + timedelta(seconds=30)
        po2 = sub.stage_draft_po_command(
            po_number="PO-CQ-2", supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", "4.5", 1_000)]
        )
        forged_standing = AuthorizationProof(
            mode="STANDING_CHARTER",
            charter_hash_sha256=charter.charter_hash(),
            principal_id=charter.standing_principal_id,
            nonce="t1-compromised-queue-001",
            issued_at_utc=t2,
            expires_at_utc=t2 + timedelta(seconds=60),
            signature_ed25519=None,
            reason_code="T1_STANDING_CHARTER_IN_BAND",
        )
        forged_t1 = _resealed(
            command_from_staged(po2, forged_standing).model_copy(update={"queue_record_id": "pend-forged-t1"})
        )
        assert (
            _code(WritebackExecutionError, lambda: wb.execute(forged_t1, now_utc=t2))
            == "T1_ENVELOPE_CUMULATIVE_CAP_EXCEEDED"
        )

        # 3) Compromised queue reseals self-approved UNTRUSTED_AI command without override -> blocked!
        ai_self = sub.stage_draft_po_command(
            po_number="PO-CQ-AI-SELF",
            supplier_tax_id=SUPPLIER_A,
            lines=[("SKU-1", "EA", "2", 1_000)],
            source_taint=Taint.UNTRUSTED_AI,
            initiator_id=buyer.principal_id,
        )
        _, rec_self, _ = queue.submit(ai_self, now_utc=t2)
        self_proof = sign_human_approval(
            approver_keypair=buyer,
            staged=ai_self,
            charter_hash_sha256=charter.charter_hash(),
            reason_code="COMPROMISED_SELF",
            issued_at_utc=t2,
        )
        forged_self = _resealed(command_from_staged(ai_self, self_proof).model_copy(update={"queue_record_id": rec_self}))
        assert _code(WritebackExecutionError, lambda: wb.execute(forged_self, now_utc=t2)) == "SOD_SELF_APPROVAL_FORBIDDEN"

        # 4) Tampering initiator_id post-signature fails content-hash integrity check!
        tampered_init = _resealed(forged_self.model_copy(update={"initiator_id": cfo.principal_id}))
        assert _code(WritebackExecutionError, lambda: wb.execute(tampered_init, now_utc=t2)) == "CONTENT_HASH_MISMATCH"

        # 5) Re-hashing with a spoofed initiator_id fails Ed25519 approval signature check (bound in DOMAIN_APPROVAL)!
        rehashed_init = _resealed(_rehashed(forged_self, initiator_id=cfo.principal_id))
        assert (
            _code(WritebackExecutionError, lambda: wb.execute(rehashed_init, now_utc=t2)) == "APPROVER_ED25519_INVALID"
        )

        # 6) Compromised queue resealing UNTRUSTED_AI without initiator_id -> SOD_INITIATOR_REQUIRED!
        ai_none = sub.stage_draft_po_command(
            po_number="PO-CQ-AI-NONE",
            supplier_tax_id=SUPPLIER_A,
            lines=[("SKU-1", "EA", "2", 1_000)],
            source_taint=Taint.UNTRUSTED_AI,
            initiator_id=None,
        )
        _, rec_none, _ = queue.submit(ai_none, now_utc=t2)
        none_proof = sign_human_approval(
            approver_keypair=cfo,
            staged=ai_none,
            charter_hash_sha256=charter.charter_hash(),
            reason_code="COMPROMISED_NO_INIT",
            issued_at_utc=t2,
        )
        forged_none = _resealed(command_from_staged(ai_none, none_proof).model_copy(update={"queue_record_id": rec_none}))
        assert _code(WritebackExecutionError, lambda: wb.execute(forged_none, now_utc=t2)) == "SOD_INITIATOR_REQUIRED"

        # 7) Compromised queue resealing non-owner SoD override -> SOD_OVERRIDE_OWNER_ONLY!
        ai_nonown = sub.stage_draft_po_command(
            po_number="PO-CQ-AI-OVR",
            supplier_tax_id=SUPPLIER_A,
            lines=[("SKU-1", "EA", "2", 1_000)],
            source_taint=Taint.UNTRUSTED_AI,
            initiator_id=cfo.principal_id,
        )
        _, rec_ovr, _ = queue.submit(ai_nonown, now_utc=t2)
        ovr_proof = sign_human_approval(
            approver_keypair=cfo,
            staged=ai_nonown,
            charter_hash_sha256=charter.charter_hash(),
            reason_code="COMPROMISED_OVR",
            issued_at_utc=t2,
            sod_override_reason="FAKE_OWNER_OVR",
        )
        forged_ovr = _resealed(command_from_staged(ai_nonown, ovr_proof).model_copy(update={"queue_record_id": rec_ovr}))
        assert _code(WritebackExecutionError, lambda: wb.execute(forged_ovr, now_utc=t2)) == "SOD_OVERRIDE_OWNER_ONLY"
    finally:
        close_stack(s)


def test_coordinator_edges_undo_settle_and_expire(s: Stack) -> None:
    wb, sub, queue, erp, audit = s["wb"], s["sub"], s["queue"], s["erp"], s["audit"]
    other_conn, _ = open_wal(s["dir"] / "another_plane.sqlite3")
    try:
        with pytest.raises(ValueError, match="one shared control-plane connection"):
            ControlPlaneCoordinator(
                subledger=sub,
                queue=queue,
                audit=PersistentAuditLedger(other_conn),
                erp=erp,
                engine=s["engine"],
                controller=s["ctrl"],
            )
    finally:
        other_conn.close()

    _, posted, t_sign = _approved_bill(s, "PO-C1", "INV-C1")
    outcome = wb.execute(posted, now_utc=t_sign)
    key = posted.idempotency_key
    assert (
        _code(WritebackExecutionError, lambda: wb.rollback_draft(key, reason=" ", now_utc=t_sign))
        == "ROLLBACK_REASON_REQUIRED"
    )
    assert (
        _code(WritebackExecutionError, lambda: wb.rollback_draft("no-such-key", reason="X", now_utc=t_sign))
        == "UNKNOWN_AUDIT_KEY"
    )
    assert (
        _code(WritebackExecutionError, lambda: wb.rollback_draft(key, reason="X", now_utc=t_sign)) == "NOT_A_DRAFT_PO"
    )
    assert _code(WritebackExecutionError, lambda: erp.unlink_draft(outcome.external_id)) == "CANNOT_UNLINK_POSTED"
    assert _code(WritebackExecutionError, lambda: erp.unlink_draft("ERP-NO-EXISTE")) == "UNKNOWN_EXTERNAL_ID"
    assert _code(WritebackExecutionError, erp.complete_stalled_write) == "NO_STALLED_WRITE"

    # The ledger refuses for certain: everything step A took is given back.
    _, refused, t_2 = _approved_bill(s, "PO-C2", "INV-C2", minutes=10)
    erp.fence_origin(refused.erp_external_ref, 10**9)
    assert _code(WritebackExecutionError, lambda: wb.execute(refused, now_utc=t_2)) == "STALE_FENCING_TOKEN"
    assert (sub.bill_status(refused.idempotency_key), queue.get_status(refused.queue_record_id)) == (
        "ABORTED",
        "CLEARED",
    )
    assert audit.claim_token(refused.idempotency_key) is None

    # The ledger already holds the document and nothing is in flight here: it is written down, not rewritten.
    _, orphaned, t_3 = _approved_bill(s, "PO-C3", "INV-C3", minutes=20)
    held_id = erp.create_document(orphaned, fencing_token=1)
    settled = wb.execute(orphaned, now_utc=t_3)
    assert (settled.applied, settled.idempotent_skip, settled.external_id) == (False, True, held_id)
    assert (
        sub.bill_status(orphaned.idempotency_key) == "POSTED"
        and audit.get(orphaned.idempotency_key)["status"] == "APPLIED"
    )

    # Another writer lands between this worker's look and its write: one document, settled once.
    _, raced, t_4 = _approved_bill(s, "PO-C4", "INV-C4", minutes=30)
    raced_id = erp.create_document(raced, fencing_token=1)
    real_lookup, looks = erp.find_by_origin, []

    def blind_the_first_time(reference: str):
        looks.append(reference)
        return None if len(looks) == 1 else real_lookup(reference)

    erp.find_by_origin = blind_the_first_time
    try:
        assert wb.execute(raced, now_utc=t_4).external_id == raced_id
    finally:
        erp.find_by_origin = real_lookup
    assert erp.count_by_origin(raced.erp_external_ref) == 1 and sub.bill_status(raced.idempotency_key) == "POSTED"

    # A draft whose PO stopped being a draft before the worker got to it.
    late = sub.stage_draft_po_command(po_number="PO-C6", supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", "1", 1000)])
    _, draft_command, _ = queue.submit(late, now_utc=t_4)
    sub.mark_po_open("PO-C6", erp_external_id="ERP-POR-FUERA")
    assert _code(SubledgerInvariantError, lambda: wb.execute(draft_command, now_utc=t_4)) == "PO_NOT_DRAFT"

    # A write that never landed, on a PO that can no longer take the bill: the item expires for good.
    staged, stalled, t_5 = _approved_bill(s, "PO-C5", "INV-C5", minutes=40)
    erp.stall_before_commit_once = True
    with pytest.raises(SimulatedTimeoutInFlight):
        wb.execute(stalled, now_utc=t_5)
    s["conn"].execute("UPDATE purchase_order_headers SET status = 'CLOSED' WHERE po_number = 'PO-C5'")
    later = t_5 + timedelta(seconds=61)
    assert wb.recover_stale_applying(erp.find_by_origin, now_utc=later) == {
        "recovered_applied": 0,
        "reopened_pending": 0,
        "expired": 1,
    }
    assert queue.get_status(stalled.queue_record_id) == "EXPIRED"
    assert _code(GovernanceError, lambda: queue.submit(staged, now_utc=later)) == "ITEM_EXPIRED"
    assert _code(SubledgerInvariantError, lambda: sub.settle_bill(stalled.idempotency_key)) == "BILL_RESERVATION_LOST"


def test_subledger_refuses_orders_and_movements_that_do_not_fit_the_catalog(s: Stack) -> None:
    sub = s["sub"]

    def line(**overrides: object):
        fields = {
            "po_number": "PO-V",
            "supplier_tax_id": SUPPLIER_A,
            "sku": "SKU-1",
            "uom_code": "EA",
            "ordered_qty": "10",
            "unit_price_minor": 1000,
        }
        return lambda: sub.register_po_line(**{**fields, **overrides})

    def move(code: str, qty: str, *, event: str, sku: str = "SKU-1", uom: str = "EA"):
        return lambda: sub.record_movement(
            event_id=event,
            po_number="PO-V",
            delivery_id="D-V",
            sku=sku,
            uom_code=uom,
            movement_code=code,
            qty_decimal=qty,
            ts_utc=T0,
        )

    def draft(po: str, lines: list, supplier: str = SUPPLIER_A):
        return lambda: sub.stage_draft_po_command(po_number=po, supplier_tax_id=supplier, lines=lines)

    def invoice(**changes: object):
        base = {
            "doc_type": "VENDOR_INVOICE",
            "claimed_supplier_tax_id": SUPPLIER_A,
            "claimed_po_number": "PO-V",
            "claimed_doc_number": "INV-V",
            "currency": "USD",
            "lines": [
                {
                    "line_no": 1,
                    "claimed_sku": "SKU-1",
                    "qty_decimal": "1",
                    "uom_code": "EA",
                    "unit_price_minor": 1000,
                    "source_span": "p1",
                    "field_confidence": 0.99,
                }
            ],
        }
        proposal = UntrustedTransducerBoundary(lambda _raw: {**base, **changes}).extract(b"doc")
        return lambda: sub.stage_three_way_match(proposal)

    before_it_exists = [
        (line(sku="SKU-9"), "UNKNOWN_SKU"),
        (line(uom_code="KG"), "UOM_MASTER_MISMATCH"),
        (line(supplier_tax_id="99.999.999-9"), "UNKNOWN_SUPPLIER"),
        (line(unit_price_minor=-1), "INVALID_UNIT_PRICE"),
        (line(unit_price_minor=True), "INVALID_UNIT_PRICE"),
        (lambda: sub.mark_po_open("PO-NADA", erp_external_id="ERP-1"), "UNKNOWN_PO"),
        (lambda: sub.begin_cancel_po("PO-NADA"), "UNKNOWN_PO"),
        (draft("PO-W", [("SKU-1", "EA", "1", 1000)], supplier="99.999.999-9"), "UNKNOWN_SUPPLIER"),
        (draft("PO-W", [("SKU-1", "EA", "1", 1000), ("SKU-1", "EA", "2", 1000)]), "DUPLICATE_PO_LINE"),
        (draft("PO-W", [("SKU-1", "KG", "1", 1000)]), "UOM_MISMATCH"),
        (draft("PO-W", [("SKU-1", " ", "1", 1000)]), "MISSING_UOM_FAIL_CLOSED"),
    ]
    line()()
    once_registered = [
        (line(), "PO_LINE_ALREADY_EXISTS"),
        (line(sku="SKU-2", supplier_tax_id=SUPPLIER_B), "PO_HEADER_MISMATCH"),
        (draft("PO-V", [("SKU-1", "EA", "99", 1000)]), "PO_LINE_ALREADY_EXISTS"),  # registered with other lines
        (move("103", "1", event="V-0"), "PO_NOT_OPEN"),
    ]
    for action, expected in [*before_it_exists, *once_registered]:
        assert _code(SubledgerInvariantError, action) == expected

    sub.mark_po_open("PO-V", erp_external_id="ERP-PO-V")
    sub.mark_po_open("PO-V", erp_external_id="ERP-PO-V")  # opening it again with the same ledger id is harmless
    move("103", "5", event="V-1")()
    move("105", "5", event="V-2")()
    once_open = [
        (lambda: sub.mark_po_open("PO-V", erp_external_id="ERP-OTRO"), "PO_NOT_DRAFT"),
        (line(sku="SKU-2"), "PO_NOT_DRAFT"),
        (move("999", "1", event="V-3"), "INVALID_MOVEMENT_CODE"),
        (move("103", "1", event="V-3", sku="SKU-2"), "UNKNOWN_PO_LINE"),
        (move("103", "1", event="V-3", uom="KG"), "UOM_MISMATCH"),
        (move("104", "6", event="V-3"), "NEGATIVE_BALANCE"),
        (move("103", "1", event="V-1"), "DUPLICATE_MOVEMENT_EVENT"),
        (invoice(currency="CLP"), "CURRENCY_MISMATCH"),
        (
            invoice(
                lines=[
                    {
                        "line_no": 1,
                        "claimed_sku": "SKU-1",
                        "qty_decimal": "1",
                        "uom_code": "KG",
                        "unit_price_minor": 1000,
                        "source_span": "p1",
                        "field_confidence": 0.99,
                    }
                ]
            ),
            "UOM_MISMATCH",
        ),
    ]
    for action, expected in once_open:
        assert _code(SubledgerInvariantError, action) == expected

    # A PO with a bill against it is not cancelled, even if its movements were to vanish.
    sub.register_po_line(
        po_number="PO-B", supplier_tax_id=SUPPLIER_A, sku="SKU-1", uom_code="EA", ordered_qty="1", unit_price_minor=1
    )
    s["conn"].execute(
        "INSERT INTO vendor_bills (bill_key, idempotency_key, erp_external_ref, po_number, supplier_tax_id, doc_number, "
        " sku, uom_code, qty_decimal, unit_price_minor, amount_minor, currency, status, ts_utc) "
        "VALUES ('k', 'key-b', 'NARVI:key-b', 'PO-B', ?, 'INV-B', 'SKU-1', 'EA', '1.0000', 1, 1, 'USD', 'POSTED', ?)",
        (SUPPLIER_A, T0.isoformat()),
    )
    assert _code(SubledgerInvariantError, lambda: sub.begin_cancel_po("PO-B")) == "PO_HAS_BILLS"


def test_queue_and_charter_refuse_proofs_and_terms_outside_the_rules(s: Stack) -> None:
    queue, cfo, buyer, charter, ctrl = s["queue"], s["cfo"], s["buyer"], s["charter"], s["ctrl"]
    receive(s, "PO-Q1", 10)
    staged = s["sub"].stage_three_way_match(invoice_proposal("PO-Q1", "INV-Q1", "10"))
    _, record_id, _ = queue.submit(staged, now_utc=T0)
    signed_at = T0 + timedelta(seconds=10)
    good = sign_human_approval(
        approver_keypair=cfo,
        staged=staged,
        charter_hash_sha256=charter.charter_hash(),
        reason_code="REVISADO",
        issued_at_utc=signed_at,
    )

    def approving(record: str, proof: AuthorizationProof):
        return lambda: queue.approve_and_build_command(
            record, auth_proof=proof, confirmed_exposure_minor=staged.computed_exposure_minor, now_utc=signed_at
        )

    assert _code(GovernanceError, approving("pend-000000000000", good)) == "UNKNOWN_RECORD"
    assert _code(GovernanceError, approving(record_id, good)) == "NOT_OPENED_BY_SIGNER"
    assert _code(GovernanceError, lambda: queue.open_for_review(record_id, "system", now_utc=T0)) == "RESERVED_SIGNER"
    assert (
        _code(GovernanceError, lambda: queue.open_for_review("pend-000000000000", cfo.principal_id, now_utc=T0))
        == "ITEM_NOT_PENDING"
    )
    queue.open_for_review(record_id, cfo.principal_id, now_utc=T0)
    standing = good.model_copy(update={"mode": "STANDING_CHARTER", "signature_ed25519": None})
    endless = good.model_copy(update={"expires_at_utc": signed_at + timedelta(hours=1)})
    assert _code(GovernanceError, approving(record_id, standing)) == "INVALID_AUTH_MODE"
    assert _code(GovernanceError, approving(record_id, endless)) == "APPROVAL_TTL_EXCEEDED"
    command = approving(record_id, good)()
    assert _code(GovernanceError, approving(record_id, good)) == "NOT_PENDING"
    assert (
        _code(GovernanceError, lambda: queue.mark_applying("pend-000000000000", lease_token=1, now_utc=signed_at))
        == "NOT_CLEARED"
    )
    assert (
        _code(GovernanceError, lambda: queue.mark_applied(record_id, lease_token=1, now_utc=signed_at))
        == "LEASE_REVOKED"
    )
    assert _code(GovernanceError, lambda: queue.adopt_lease(record_id, lease_token=1)) == "LEASE_REVOKED"
    assert command.queue_record_id == record_id

    def charter_with(**terms: object):
        base = {
            "executive_keypair": cfo,
            "charter_id": "CH-X",
            "version": 1,
            "max_loss_minor": 1,
            "min_review_seconds": 5,
            "signers": [cfo.principal_id],
            "envelopes": [OperationEnvelope(DRAFT, cfo.principal_id, 1, 5, True)],
        }
        return lambda: SignedCharter.mint(**{**base, **terms})

    twice = [
        OperationEnvelope(DRAFT, cfo.principal_id, 1, 5, True),
        OperationEnvelope(DRAFT, cfo.principal_id, 2, 5, True),
    ]
    bad_terms = [
        (charter_with(signers=[]), "CHARTER_WITHOUT_SIGNERS"),
        (charter_with(charter_id="CH:X"), "CHARTER_ID_INVALID"),
        (charter_with(min_review_seconds=2.5), "CHARTER_REVIEW_SECONDS_INVALID"),
        (charter_with(envelopes=twice), "CHARTER_DUPLICATE_ENVELOPE"),
        (
            charter_with(envelopes=[OperationEnvelope(DRAFT, buyer.principal_id, 1, 5, True)]),
            "CHARTER_OWNER_NOT_SIGNER",
        ),
    ]
    for minting, expected in bad_terms:
        assert _code(GovernanceError, minting) == expected

    # A re-arm proof is bound to the Charter, short-lived and judged at its own time.
    def rearm(proof, when=signed_at):
        return lambda: ctrl.rearm_and_promote(
            proof=proof, charter=charter, executive_keys=s["exec_keys"], b_pressure=0.1, gl_drift_minor=0, now_utc=when
        )

    promotion = sign_promotion(
        executive_keypair=cfo, charter=charter, operations=[DRAFT], reason_code="CALMA", issued_at_utc=signed_at
    )
    stale = promotion.model_copy(update={"charter_hash_sha256": "0" * 64})
    endless_promotion = promotion.model_copy(update={"expires_at_utc": signed_at + timedelta(hours=1)})
    assert _code(GovernanceError, rearm(stale)) == "CHARTER_HASH_MISMATCH"
    assert _code(GovernanceError, rearm(endless_promotion)) == "PROMOTION_TTL_EXCEEDED"
    assert _code(GovernanceError, rearm(promotion, signed_at + timedelta(minutes=5))) == "PROMOTION_PROOF_EXPIRED"

    sub = s["sub"]
    sub.lock_po("PO-Q1", "LEDGER_DRIFT:prueba", 1, signed_at)
    unlock = sign_unlock(approver_keypair=cfo, po_number="PO-Q1", reason_code="REVISADO", issued_at_utc=signed_at)

    def unlocking(proof, when=signed_at):
        return lambda: sub.unlock_po(
            "PO-Q1", auth_proof=proof, verifier_keys=s["approver_keys"], charter=charter, erp=s["erp"], now_utc=when
        )

    endless_unlock = unlock.model_copy(update={"expires_at_utc": signed_at + timedelta(hours=1)})
    assert _code(SubledgerInvariantError, unlocking(endless_unlock)) == "UNLOCK_TTL_EXCEEDED"
    assert _code(SubledgerInvariantError, unlocking(unlock, signed_at + timedelta(minutes=5))) == "UNLOCK_PROOF_EXPIRED"


def test_small_contracts_fail_closed(tmp_path: Path) -> None:
    assert exception_pressure(50.0, 0.1, 0.5, 2.0) == pytest.approx(1.25)  # B = lam * p_e * h / n
    assert exception_pressure(50.0, 0.1, 0.5, 0.0) == float("inf")  # nobody to resolve exceptions

    for bad in ("abc", "-1", float("nan"), 1.5, True):
        with pytest.raises(ValueError):
            normalize_decimal_str(bad, allow_zero=True)
    with pytest.raises(ValueError, match="principal_id"):
        KeyPair.generate("  ")
    with pytest.raises(ValueError, match="seq_no >= 1"):
        SiteToServerEnvelope.seal_as_gateway(
            site_gateway_key=SITE_KEY,
            source=device_event("EV-1", "DEL-1", "PO-1", SiteEventType.GATE_ARRIVED, T0),
            offline_buffered=False,
            seq_no=0,
            prev_event_hash="GENESIS",
        )
    with pytest.raises(ValueError, match="DISCREPANCY"):
        yard().__class__(**{**yard().model_dump(), "optical_plate_scan_match": False})

    boundary = UntrustedTransducerBoundary(lambda _raw: ["not", "an", "object"])
    assert boundary.metrics().agent_exception_rate == 0.0
    with pytest.raises(FlexibleEdgeRejection) as not_a_dict:
        boundary.extract(b"x")
    assert not_a_dict.value.code == "NON_DICT_EXTRACTION" and boundary.metrics().agent_exception_rate == 1.0

    conn, _ = open_wal(tmp_path / "tx.sqlite3")
    try:
        with pytest.raises(ValueError, match="savepoint"), sqlite_savepoint(conn, "not a name"):
            pass
    finally:
        conn.close()
    implicit = sqlite3.connect(tmp_path / "implicit.sqlite3")
    try:
        with pytest.raises(ValueError, match="isolation_level=None"):
            open_wal(implicit)
    finally:
        implicit.close()


def test_the_demo_runs_end_to_end(capsys) -> None:
    assert demo.run_demo() == 0
    output = capsys.readouterr().out
    expected_in_order = [
        "[1] Draft PO routed STRAIGHT_THROUGH",
        "'recovered_applied': 1",
        "erp_documents=1, po_status=OPEN",
        "[2] Offline outbox drained in order (6 envelopes)",
        "READY_FOR_SERVER_105; 105_net=100.0000; quarantine_occupancy=0",
        "dead letter: server=['BLIND_CHALLENGE_BINDING'], site=[('EV-SITE-0009', 'BLIND_CHALLENGE_BINDING')]",
        "[3] Prompt injection of a control field refused at the edge: PROMPT_INJECTION_CONTROL_FIELD",
        "[3b] Well-formed invoice against the wrong PO refused by the core: CRACK1_PO_SKU_MISMATCH",
        "[4] Invoice routed QUEUED; CFO signed (TTL 120 s)",
        "[5] Reconciliation findings=0; SQL audit over the live tables: 0 violations; audit_entries=2",
        "ledger_bills_by_po={'PO-2026-0001': 145000}",
        "[6] Manual void detected: ['EXTERNAL_VOID_OR_EDIT']; po_locked=True; draft_po_tier=T2",
        "[7] Signed unlock while the drift is open: UNLOCK_DRIFT_NONZERO; after the ledger is corrected: UNLOCKED",
        "lock history=['LOCKED', 'UNLOCKED']",
        "[8] Exception pressure B=0.2125 (p_e_agent=0.5), regime=NORMAL; draft_po_tier=T2",
    ]
    position = 0
    for fragment in expected_in_order:
        position = output.index(fragment, position)
