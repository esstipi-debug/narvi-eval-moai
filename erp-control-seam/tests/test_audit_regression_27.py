"""Regression suite for the hostile audit of 2026-11-18: the 27 findings and the 14 control probes.

Each `test_hNN_*` reproduces finding #NN of `docs/auditoria-erp-control-seam/INFORME_2026-11-18.md`
against the hardened signatures and asserts the exact rejection code. A finding is closed only
when its attack is rejected by a named control, never because an old call no longer type-checks.
"""

from __future__ import annotations

import dataclasses
import sqlite3
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from erp_control_seam import erp_bridge
from erp_control_seam.autonomy import AutonomyController, sign_promotion
from erp_control_seam.charter import TIER_T1, TIER_T2, GovernanceError, OperationEnvelope, SignedCharter, anchor_charter
from erp_control_seam.crypto import (
    DOMAIN_APPROVAL,
    DOMAIN_BREAK_GLASS,
    DOMAIN_QUEUE_CLEARANCE,
    DOMAIN_SITE_DEVICE,
    KeyPair,
    canonical_hash,
    compute_domain_hmac,
)
from erp_control_seam.erp_bridge import WritebackExecutionError
from erp_control_seam.erp_double import SimulatedTimeoutAfterCommit, SimulatedTimeoutInFlight
from erp_control_seam.flexible_edge import DeterministicXmlParser
from erp_control_seam.governance import (
    ApprovalQueue,
    queue_clearance_body,
    sign_human_approval,
    sign_reject,
    sign_unlock,
)
from erp_control_seam.site_edge import SiteGuardrailError, sign_break_glass
from erp_control_seam.sql_audit import run_control_plane_sql_audit, run_fail_closed_sql_audit
from erp_control_seam.subledger import OperationalSubledger, StagedOperationProposal, SubledgerInvariantError
from erp_control_seam.tx import open_wal
from erp_control_seam.wire import (
    TARGET_SYSTEM,
    AuthorizationProof,
    BlindCountChallenge,
    BlindCountPayload,
    BreakGlassPayload,
    CommandLine,
    LedgerOperation,
    Return124Payload,
    RiskTier,
    ScrapPayload,
    ServerDisposition,
    SignedLedgerCommand,
    SiteEventType,
    SiteToServerEnvelope,
    Taint,
    ledger_content_body,
)

from stack import (
    CHAL_KEY,
    CLEARANCE_KEY,
    DEVICE_KEY,
    SITE_KEY,
    SUPPLIER_A,
    SUPPLIER_B,
    T0,
    Stack,
    approve,
    blind_count,
    close_stack,
    command_from_staged,
    device_event,
    invoice_proposal,
    issue_challenge,
    make_charter,
    make_site,
    make_stack,
    open_po,
    ordered_po,
    post_bill,
    receive,
    registry,
    site_receive,
    walk_to_blocked_103,
)
from test_sql_assertions_fail_closed import _build_audit_db

BILL = LedgerOperation.POST_VENDOR_BILL
DRAFT = LedgerOperation.CREATE_DRAFT_PO
EVIDENCE_COLUMNS = (
    "signature_ed25519, auth_mode, nonce, issued_at_utc, expires_at_utc, "
    "charter_hash_sha256, source_document_sha256, queue_clearance_mac"
)


@pytest.fixture()
def s(tmp_path: Path):
    stack = make_stack(tmp_path)
    try:
        yield stack
    finally:
        close_stack(stack)


def _count(stack: Stack, table: str) -> int:
    return int(stack["conn"].execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])  # noqa: S608  (fixed names)


def _restage(staged: StagedOperationProposal, **changes: object) -> StagedOperationProposal:
    """A caller-built proposal: edit fields and recompute the (public) content hash."""
    altered = dataclasses.replace(staged, **changes)
    body = ledger_content_body(
        operation=altered.operation,
        po_number=altered.po_number,
        supplier_tax_id=altered.supplier_tax_id,
        doc_number=altered.doc_number,
        currency=altered.currency,
        risk_tier=altered.risk_tier,
        computed_exposure_minor=altered.computed_exposure_minor,
        erp_external_ref=altered.erp_external_ref,
        source_taint=altered.source_taint,
        source_document_sha256=altered.source_document_sha256,
        initiator_id=altered.initiator_id,
        lines=altered.lines,
    )
    return dataclasses.replace(altered, content_hash_sha256=canonical_hash(body))


def _rehash(cmd: SignedLedgerCommand, **changes: object) -> SignedLedgerCommand:
    """An attacker edits a command and recomputes the (public) content hash."""
    altered = cmd.model_copy(update=changes)
    return altered.model_copy(update={"content_hash_sha256": canonical_hash(altered.canonical_content_body())})


def _forged_standing(
    charter: SignedCharter,
    *,
    operation: LedgerOperation,
    risk_tier: RiskTier,
    taint: Taint = Taint.TRUSTED_CORE,
) -> SignedLedgerCommand:
    """The audit's P1 command: STANDING_CHARTER mode, public data only, no key of any kind."""
    proof = AuthorizationProof(
        mode="STANDING_CHARTER",
        charter_hash_sha256=charter.charter_hash(),
        principal_id="llm",
        nonce="x" * 12,
        issued_at_utc=T0,
        expires_at_utc=T0 + timedelta(seconds=60),
        signature_ed25519=None,
        reason_code="NADA",
    )
    stub = SignedLedgerCommand(
        idempotency_key="forged-0001",
        erp_external_ref="FORGED:0001",
        target_system=TARGET_SYSTEM,
        operation=operation,
        po_number="PO-NO-EXISTE",
        supplier_tax_id="99.999.999-9",
        doc_number="INV-FORJADA",
        currency="USD",
        lines=(CommandLine(sku="SKU-1", uom_code="EA", qty_decimal="1000000", unit_price_minor=99_999),),
        risk_tier=risk_tier,
        source_taint=taint,
        computed_exposure_minor=0,
        content_hash_sha256="0" * 64,
        authorization=proof,
    )
    return stub.model_copy(update={"content_hash_sha256": canonical_hash(stub.canonical_content_body())})


def _draft(stack: Stack, po: str, qty: str = "10") -> StagedOperationProposal:
    return stack["sub"].stage_draft_po_command(
        po_number=po, supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", qty, 1000)]
    )


def _bill(stack: Stack, po: str, doc: str, qty: int) -> StagedOperationProposal:
    receive(stack, po, qty)
    return stack["sub"].stage_three_way_match(invoice_proposal(po, doc, str(qty)))


# ---------------------------------------------------------------------------
# Ola 1 — findings 1, 2, 3, 4, 9, 10, 23, 24 (and the governance half of 25)
# ---------------------------------------------------------------------------


def test_h01_bill_without_any_key_is_rejected(s: Stack) -> None:
    charter, wb = s["charter"], s["wb"]
    cleared_looking = _forged_standing(charter, operation=DRAFT, risk_tier=RiskTier.REVERSIBLE_DRAFT).model_copy(
        update={"queue_record_id": "pend-000000000000", "queue_clearance_mac": "a" * 64}
    )
    attempts = [
        (_forged_standing(charter, operation=BILL, risk_tier=RiskTier.REVERSIBLE_DRAFT), "RISK_TIER_MISMATCH"),
        (
            _forged_standing(charter, operation=BILL, risk_tier=RiskTier.IRREVERSIBLE),
            "IRREVERSIBLE_REQUIRES_NAMED_SIGNER",
        ),
        (
            _forged_standing(charter, operation=DRAFT, risk_tier=RiskTier.REVERSIBLE_DRAFT, taint=Taint.UNTRUSTED_AI),
            "UNTRUSTED_AI_FORBIDDEN_IN_T1",
        ),
        (_forged_standing(charter, operation=DRAFT, risk_tier=RiskTier.REVERSIBLE_DRAFT), "QUEUE_CLEARANCE_INVALID"),
        (cleared_looking, "QUEUE_CLEARANCE_INVALID"),
    ]
    for forged, expected in attempts:
        with pytest.raises(WritebackExecutionError) as exc:
            wb.execute(forged, now_utc=T0)
        assert exc.value.code == expected
    assert s["erp"].count_documents() == 0
    assert s["audit"].count_entries() == 0


def test_h01_standing_clearance_expires_and_exposure_is_recomputed(s: Stack) -> None:
    queue, wb = s["queue"], s["wb"]
    mode, command, _ = queue.submit(_draft(s, "PO-H01"), now_utc=T0)
    assert mode == "STRAIGHT_THROUGH"
    with pytest.raises(WritebackExecutionError) as exc:
        wb.execute(command, now_utc=T0 + timedelta(seconds=61))
    assert exc.value.code == "APPROVAL_EXPIRED"

    understated = _restage(_draft(s, "PO-H01B", qty="400"), computed_exposure_minor=1)
    mode, command, _ = queue.submit(understated, now_utc=T0)
    assert mode == "STRAIGHT_THROUGH"
    with pytest.raises(WritebackExecutionError) as exc:
        wb.execute(command, now_utc=T0)
    assert exc.value.code == "EXPOSURE_MISMATCH"
    assert s["erp"].count_documents() == 0


def test_h02_every_critical_field_is_authenticated(s: Stack) -> None:
    staged = _bill(s, "PO-H02", "INV-H02", 10)
    _, command, t_sign, _ = approve(s, staged, T0)
    wb, erp = s["wb"], s["erp"]
    relabelled_mode = command.authorization.model_copy(update={"mode": "STANDING_CHARTER"})
    other_charter = command.authorization.model_copy(update={"charter_hash_sha256": "c" * 64})
    tampered = [
        (command.model_copy(update={"erp_external_ref": "NARVI:otro-origen"}), "CONTENT_HASH_MISMATCH"),
        (command.model_copy(update={"source_taint": Taint.TRUSTED_CORE}), "CONTENT_HASH_MISMATCH"),
        (command.model_copy(update={"source_document_sha256": "b" * 64}), "CONTENT_HASH_MISMATCH"),
        (_rehash(command, erp_external_ref="NARVI:otro-origen"), "QUEUE_CLEARANCE_INVALID"),
        (_rehash(command, source_taint=Taint.TRUSTED_CORE), "QUEUE_CLEARANCE_INVALID"),
        (command.model_copy(update={"authorization": relabelled_mode}), "IRREVERSIBLE_REQUIRES_NAMED_SIGNER"),
        (command.model_copy(update={"authorization": other_charter}), "CHARTER_HASH_MISMATCH"),
    ]
    for altered, expected in tampered:
        with pytest.raises(WritebackExecutionError) as exc:
            wb.execute(altered, now_utc=t_sign)
        assert exc.value.code == expected

    # One signature never yields two ERP documents, not even across a timeout-after-commit.
    erp.fail_after_commit_once = True
    with pytest.raises(SimulatedTimeoutAfterCommit):
        wb.execute(command, now_utc=t_sign)
    with pytest.raises(WritebackExecutionError):
        wb.execute(_rehash(command, erp_external_ref="NARVI:otro-origen"), now_utc=t_sign + timedelta(seconds=5))
    assert wb.execute(command, now_utc=t_sign + timedelta(seconds=5)).idempotent_skip
    assert erp.posted_bills_by_po() == {"PO-H02": staged.computed_exposure_minor}


def test_h02_approver_signs_the_real_charter_hash(s: Stack) -> None:
    staged = _bill(s, "PO-H02B", "INV-H02B", 10)
    queue, cfo = s["queue"], s["cfo"]
    _, record_id, _ = queue.submit(staged, now_utc=T0)
    queue.open_for_review(record_id, cfo.principal_id, now_utc=T0)
    t_sign = T0 + timedelta(seconds=6)

    def proof(charter_hash: str) -> AuthorizationProof:
        return sign_human_approval(
            approver_keypair=cfo,
            staged=staged,
            charter_hash_sha256=charter_hash,
            reason_code="REVISADO",
            issued_at_utc=t_sign,
            ttl_seconds=120.0,
        )

    real_hash = s["charter"].charter_hash()
    cases = [
        (proof("d" * 64), "CHARTER_HASH_MISMATCH"),
        (proof(real_hash).model_copy(update={"reason_code": "OTRO_MOTIVO"}), "ED25519_SIGNATURE_INVALID"),
        (proof("d" * 64).model_copy(update={"charter_hash_sha256": real_hash}), "ED25519_SIGNATURE_INVALID"),
    ]
    for auth_proof, expected in cases:
        with pytest.raises(GovernanceError) as exc:
            queue.approve_and_build_command(
                record_id,
                auth_proof=auth_proof,
                confirmed_exposure_minor=staged.computed_exposure_minor,
                now_utc=t_sign,
            )
        assert exc.value.code == expected
    assert queue.get_status(record_id) == "PENDING"


def test_h03_queue_cannot_be_skipped_with_a_real_signature(s: Stack) -> None:
    staged = _bill(s, "PO-H03", "INV-H03", 10)
    proof = sign_human_approval(
        approver_keypair=s["cfo"],
        staged=staged,
        charter_hash_sha256=s["charter"].charter_hash(),
        reason_code="SIN_COLA",
        issued_at_utc=T0,
        ttl_seconds=120.0,
    )
    with pytest.raises(WritebackExecutionError) as exc:
        s["wb"].execute(command_from_staged(staged, proof), now_utc=T0 + timedelta(seconds=1))
    assert exc.value.code == "QUEUE_CLEARANCE_INVALID"
    assert s["erp"].count_documents() == 0

    # The legitimate path leaves exactly the evidence the bypass lacked.
    outcome, _ = post_bill(s, staged, T0)
    assert outcome.applied
    assert (_count(s, "pending_items"), _count(s, "used_nonces"), _count(s, "review_telemetry")) == (1, 1, 1)


def test_h04_idempotency_key_cannot_be_squatted(s: Stack, tmp_path: Path) -> None:
    queue, wb = s["queue"], s["wb"]
    legit = _draft(s, "PO-H04")
    _, command, _ = queue.submit(legit, now_utc=T0)
    assert wb.execute(command, now_utc=T0).applied
    assert wb.execute(command, now_utc=T0 + timedelta(seconds=1)).idempotent_skip

    # A second queue (another database, same clearance key) clears different content under the same key.
    other_conn, _ = open_wal(tmp_path / "other_plane.sqlite3")
    try:
        other_queue = ApprovalQueue(
            other_conn,
            charter=s["charter"],
            executive_keys=s["exec_keys"],
            approver_keys=s["approver_keys"],
            autonomy_controller=AutonomyController(other_conn),
            clearance_key=CLEARANCE_KEY,
            now_utc=T0,
        )
        squatter = _restage(_draft(s, "PO-H04X", qty="99"), idempotency_key=legit.idempotency_key)
        _, squat_command, _ = other_queue.submit(squatter, now_utc=T0)
        with pytest.raises(WritebackExecutionError) as exc:
            wb.execute(squat_command, now_utc=T0)
        assert exc.value.code == "IDEMPOTENCY_KEY_CONTENT_CONFLICT"
        with pytest.raises(GovernanceError) as exc_queue:
            queue.submit(squatter, now_utc=T0)
        assert exc_queue.value.code == "IDEMPOTENCY_KEY_CONTENT_CONFLICT"
    finally:
        other_conn.close()
    assert s["erp"].count_documents() == 1


def test_h09_signature_evidence_is_persisted(s: Stack) -> None:
    receive(s, "PO-H09", 10)
    xml = (
        f"<Document><DocType>VENDOR_INVOICE</DocType><SupplierTaxId>{SUPPLIER_A}</SupplierTaxId>"
        "<PoNumber>PO-H09</PoNumber><DocNumber>DTE-H09</DocNumber><Currency>USD</Currency><Lines>"
        "<Line><Sku>SKU-1</Sku><Qty>10</Qty><Uom>EA</Uom><UnitPriceMinor>1000</UnitPriceMinor></Line>"
        "</Lines></Document>"
    )
    proposal = DeterministicXmlParser().parse_dte_xml(xml)
    staged = s["sub"].stage_three_way_match(proposal)
    assert staged.source_document_sha256 == proposal.source_sha256
    record_id, command, t_sign, _ = approve(s, staged, T0)
    s["wb"].execute(command, now_utc=t_sign)

    auth = command.authorization
    expected = (
        auth.signature_ed25519,
        "NAMED_SIGNER_ED25519",
        auth.nonce,
        auth.issued_at_utc.isoformat(),
        auth.expires_at_utc.isoformat(),
        s["charter"].charter_hash(),
        proposal.source_sha256,
        command.queue_clearance_mac,
    )
    lookups = (
        ("audit_entries", "idempotency_key", command.idempotency_key),
        ("pending_items", "record_id", record_id),
        ("used_nonces", "nonce", auth.nonce),
    )
    for table, key_column, key in lookups:
        row = (
            s["conn"]
            .execute(
                f"SELECT {EVIDENCE_COLUMNS} FROM {table} WHERE {key_column} = ?",
                (key,),  # noqa: S608  (fixed names)
            )
            .fetchone()
        )
        assert row == expected, table

    # Automatic drafts are attributed to the Charter, never to the executive as a person.
    _, t1_command, _ = s["queue"].submit(_draft(s, "PO-H09T1"), now_utc=T0)
    s["wb"].execute(t1_command, now_utc=T0)
    charter = s["charter"]
    assert s["audit"].get(t1_command.idempotency_key)["principal_id"] == (
        f"STANDING_CHARTER:{charter.charter_id}:v{charter.version}"
    )


def test_h10_charter_needs_signers_and_cannot_roll_back(tmp_path: Path) -> None:
    cfo, buyer = KeyPair.generate("cfo@empresa.cl"), KeyPair.generate("buyer@empresa.cl")
    exec_keys = registry(cfo)
    with pytest.raises(GovernanceError) as exc:
        SignedCharter.mint(
            executive_keypair=cfo,
            charter_id="CH-X",
            version=1,
            max_loss_minor=1000,
            min_review_seconds=5,
            signers=[],
            envelopes=[OperationEnvelope(DRAFT, cfo.principal_id, 1000, 5, True)],
        )
    assert exc.value.code == "CHARTER_WITHOUT_SIGNERS"

    v1 = make_charter(cfo, buyer, version=1, max_loss_minor=10**12)
    v2 = make_charter(cfo, buyer, version=2, max_loss_minor=1000)
    stripped = dataclasses.replace(v1, signers=())
    assert not stripped.verify(exec_keys)

    conn, _ = open_wal(tmp_path / "plane.sqlite3")
    try:
        anchor_charter(conn, v1, exec_keys, now_utc=T0)
        anchor_charter(conn, v2, exec_keys, now_utc=T0)  # ratchets forward
        anchor_charter(conn, v2, exec_keys, now_utc=T0)  # same version, same hash: idempotent
        rollbacks = (
            v1,
            make_charter(cfo, buyer, version=2, max_loss_minor=999),
            make_charter(cfo, buyer, charter_id="CH-OTRA", version=9),
        )
        for bad in rollbacks:
            with pytest.raises(GovernanceError) as exc:
                anchor_charter(conn, bad, exec_keys, now_utc=T0)
            assert exc.value.code == "CHARTER_ROLLBACK_DETECTED"
        with pytest.raises(GovernanceError) as exc:
            anchor_charter(conn, stripped, exec_keys, now_utc=T0)
        assert exc.value.code == "CHARTER_SIGNATURE_INVALID"
        with pytest.raises(GovernanceError) as exc:
            ApprovalQueue(
                conn,
                charter=v1,
                executive_keys=exec_keys,
                approver_keys=registry(cfo, buyer),
                autonomy_controller=AutonomyController(conn),
                clearance_key=CLEARANCE_KEY,
                now_utc=T0,
            )
        assert exc.value.code == "CHARTER_ROLLBACK_DETECTED"
    finally:
        conn.close()


def test_h23_charter_limits_bind_human_approvers(tmp_path: Path) -> None:
    s = make_stack(tmp_path, max_loss_minor=500_000, bill_envelope_max=100_000)
    try:
        queue = s["queue"]
        over_cap = _bill(s, "PO-H23A", "INV-H23A", 600)
        with pytest.raises(GovernanceError) as exc:
            queue.submit(over_cap, now_utc=T0)
        assert exc.value.code == "EXCEEDS_CHARTER_MAX_LOSS"

        above_envelope = _bill(s, "PO-H23B", "INV-H23B", 300)
        with pytest.raises(GovernanceError) as exc:
            approve(s, above_envelope, T0, who="buyer")
        assert exc.value.code == "APPROVER_INSUFFICIENT_AUTHORITY"
        outcome, _ = post_bill(s, above_envelope, T0 + timedelta(minutes=1), who="cfo")
        assert outcome.applied

        within_envelope = _bill(s, "PO-H23C", "INV-H23C", 50)
        outcome, _ = post_bill(s, within_envelope, T0 + timedelta(minutes=5), who="buyer")
        assert outcome.applied
    finally:
        close_stack(s)


def test_h23_t1_cumulative_cap_stops_split_purchases(s: Stack) -> None:
    queue = s["queue"]
    routes = []
    for i in range(6):  # 6 x 99,000 = 594,000 against a 500,000 Charter cap
        mode, _, verdict = queue.submit(_draft(s, f"PO-FRACC-{i}", qty="99"), now_utc=T0 + timedelta(minutes=i))
        routes.append((mode, verdict.breaches))
    assert [mode for mode, _ in routes] == ["STRAIGHT_THROUGH"] * 5 + ["QUEUED"]
    assert "T1_CUMULATIVE_CAP_EXCEEDED" in routes[5][1]
    mode, _, _ = queue.submit(_draft(s, "PO-FRACC-9", qty="99"), now_utc=T0 + timedelta(hours=25))
    assert mode == "STRAIGHT_THROUGH"  # the window is rolling


def test_h24_veto_is_signed_and_a_rejected_document_is_not_requeued(s: Stack) -> None:
    receive(s, "PO-H24", 10)
    proposal = invoice_proposal("PO-H24", "INV-H24", "10")
    staged = s["sub"].stage_three_way_match(proposal)
    queue, cfo, buyer = s["queue"], s["cfo"], s["buyer"]
    _, record_id, _ = queue.submit(staged, now_utc=T0)
    outsider = KeyPair.generate("practicante@empresa.cl")
    s["approver_keys"].register_keypair(outsider)  # holds a key, is not a Charter signer

    def veto(keypair: KeyPair):
        return sign_reject(
            approver_keypair=keypair,
            record_id=record_id,
            idempotency_key=staged.idempotency_key,
            reason_code="NO_CORRESPONDE",
            issued_at_utc=T0,
        )

    cases = [
        (veto(outsider), "UNAUTHORIZED_SIGNER"),
        (veto(cfo).model_copy(update={"principal_id": buyer.principal_id}), "REJECT_SIGNATURE_INVALID"),
        (veto(cfo).model_copy(update={"expires_at_utc": T0 + timedelta(hours=1)}), "REJECT_TTL_EXCEEDED"),
        (veto(cfo).model_copy(update={"record_id": "pend-000000000000"}), "REJECT_BINDING_MISMATCH"),
    ]
    for proof, expected in cases:
        with pytest.raises(GovernanceError) as exc:
            queue.reject(record_id, proof=proof, now_utc=T0 + timedelta(seconds=1))
        assert exc.value.code == expected
    assert queue.get_status(record_id) == "PENDING"

    good = veto(cfo)
    queue.reject(record_id, proof=good, now_utc=T0 + timedelta(seconds=1))
    stored = (
        s["conn"]
        .execute(
            "SELECT status, resolved_by, reject_signature_ed25519 FROM pending_items WHERE record_id = ?", (record_id,)
        )
        .fetchone()
    )
    assert stored == ("REJECTED", cfo.principal_id, good.signature_ed25519)

    with pytest.raises(GovernanceError) as exc:
        queue.submit(staged, now_utc=T0 + timedelta(hours=1))
    assert exc.value.code == "ITEM_PREVIOUSLY_REJECTED"
    revision = s["sub"].stage_three_way_match(proposal, revision_no=1)
    assert revision.idempotency_key != staged.idempotency_key
    mode, _, _ = queue.submit(revision, now_utc=T0 + timedelta(hours=1))
    assert mode == "QUEUED"


def test_h24_veto_nonce_is_single_use(s: Stack) -> None:
    queue, cfo = s["queue"], s["cfo"]
    first = _bill(s, "PO-H24A", "INV-H24A", 10)
    second = _bill(s, "PO-H24B", "INV-H24B", 10)
    _, record_a, _ = queue.submit(first, now_utc=T0)
    _, record_b, _ = queue.submit(second, now_utc=T0)

    def veto(record_id: str, staged: StagedOperationProposal):
        return sign_reject(
            approver_keypair=cfo,
            record_id=record_id,
            idempotency_key=staged.idempotency_key,
            reason_code="NO_CORRESPONDE",
            issued_at_utc=T0,
            nonce="veto-nonce-0123456789",
        )

    queue.reject(record_a, proof=veto(record_a, first), now_utc=T0 + timedelta(seconds=1))
    with pytest.raises(GovernanceError) as exc:
        queue.reject(record_b, proof=veto(record_b, second), now_utc=T0 + timedelta(seconds=2))
    assert exc.value.code == "NONCE_REPLAY_DETECTED"
    assert queue.get_status(record_b) == "PENDING"


# ---------------------------------------------------------------------------
# Finding 25 — brake that persists, holds instead of dumping, and re-arms on a signature
# ---------------------------------------------------------------------------

OVERLOAD = {
    "lam_per_shift": 320,
    "p_e_physical": 0.05,
    "p_e_agent": 0.25,
    "h_hours_per_exception": 0.25,
    "n_staff": 2.0,
}
CALM = {"lam_per_shift": 1, "p_e_physical": 0.0, "p_e_agent": 0.0, "h_hours_per_exception": 0.1, "n_staff": 10.0}


def test_h25_brake_survives_restart_and_overload_holds_instead_of_dumping(s: Stack) -> None:
    ctrl, queue = s["ctrl"], s["queue"]
    snapshot = ctrl.evaluate_pressure(**OVERLOAD, now_utc=T0)
    assert (snapshot.regime, snapshot.t1_paused, snapshot.llm_allowed) == ("CIRCUIT_BREAKER", True, False)
    assert ctrl.get_tier(DRAFT) == TIER_T1  # overload pauses T1; it does not push drafts onto saturated humans
    mode, record_id, _ = queue.submit(_draft(s, "PO-H25"), now_utc=T0)
    assert (mode, queue.get_status(record_id)) == ("HELD", "HELD")

    restarted = AutonomyController(s["conn"])
    assert restarted.t1_paused and not restarted.llm_enabled

    # One minor unit of GL drift degrades T1 -> T2, and a restart cannot undo it either.
    restarted.evaluate_pressure(**CALM, reconciliation_drift_minor=1, now_utc=T0)
    assert AutonomyController(s["conn"]).get_tier(DRAFT) == TIER_T2
    assert AutonomyController(s["conn"], {DRAFT: TIER_T1}).get_tier(DRAFT) == TIER_T2
    calm = AutonomyController(s["conn"]).evaluate_pressure(**CALM, now_utc=T0 + timedelta(days=30))
    assert (calm.regime, calm.llm_allowed, calm.t1_paused) == ("NORMAL", False, True)


def test_h25_rearm_requires_executive_signature_and_calm_conditions(s: Stack) -> None:
    ctrl, charter, cfo, buyer = s["ctrl"], s["charter"], s["cfo"], s["buyer"]
    ctrl.evaluate_pressure(**OVERLOAD, now_utc=T0)
    ctrl.evaluate_pressure(**CALM, reconciliation_drift_minor=1, now_utc=T0)
    later = T0 + timedelta(hours=2)

    def proof(keypair: KeyPair = cfo, at=later, operations=(DRAFT,)):
        return sign_promotion(
            executive_keypair=keypair,
            charter=charter,
            operations=operations,
            reason_code="CALMA_VERIFICADA",
            issued_at_utc=at,
        )

    def rearm(promotion, **overrides: object):
        arguments = {
            "proof": promotion,
            "charter": charter,
            "executive_keys": s["exec_keys"],
            "b_pressure": 0.2,
            "gl_drift_minor": 0,
            "now_utc": promotion.issued_at_utc + timedelta(seconds=1),
        }
        return ctrl.rearm_and_promote(**{**arguments, **overrides})

    # A valid signature and good numbers claimed are not enough: the controller must have read calm itself.
    with pytest.raises(GovernanceError) as frozen:
        rearm(proof())
    assert frozen.value.code == "REARM_PROMOTION_FROZEN" and ctrl.promotion_frozen
    ctrl.evaluate_pressure(**CALM, now_utc=T0 + timedelta(minutes=1))
    assert not ctrl.promotion_frozen and ctrl.get_tier(DRAFT) == TIER_T2 and ctrl.t1_paused  # thawed, nothing else

    forged = proof().model_copy(update={"reason_code": "OTRA_COSA"})
    cases = [
        (lambda: rearm(proof(keypair=buyer)), "PROMOTION_REQUIRES_EXECUTIVE"),
        (lambda: rearm(forged), "PROMOTION_SIGNATURE_INVALID"),
        (lambda: rearm(proof(), b_pressure=0.5), "REARM_PRESSURE_TOO_HIGH"),
        (lambda: rearm(proof(), gl_drift_minor=5), "REARM_GL_DRIFT_NONZERO"),
        (lambda: rearm(proof(at=T0 + timedelta(minutes=10))), "REARM_COOLDOWN_NOT_MET"),
        (lambda: rearm(proof(operations=(BILL,))), "PROMOTION_NOT_ALLOWED_BY_CHARTER"),
    ]
    for attempt, expected in cases:
        with pytest.raises(GovernanceError) as exc:
            attempt()
        assert exc.value.code == expected
    assert ctrl.get_tier(DRAFT) == TIER_T2 and ctrl.t1_paused

    good = proof()
    assert rearm(good) == [DRAFT]
    assert (ctrl.get_tier(DRAFT), ctrl.t1_paused, ctrl.llm_enabled, ctrl.promotion_frozen) == (
        TIER_T1,
        False,
        True,
        False,
    )
    with pytest.raises(GovernanceError) as exc:
        rearm(good)
    assert exc.value.code == "NONCE_REPLAY_DETECTED"


def test_h25_held_drafts_are_released_after_rearm(s: Stack) -> None:
    ctrl, queue, charter = s["ctrl"], s["queue"], s["charter"]
    ctrl.evaluate_pressure(**OVERLOAD, now_utc=T0)
    mode, record_id, _ = queue.submit(_draft(s, "PO-H25R"), now_utc=T0)
    assert mode == "HELD"
    assert queue.release_held(now_utc=T0 + timedelta(minutes=1)) == []

    later = T0 + timedelta(hours=2)
    ctrl.evaluate_pressure(**CALM, now_utc=later)  # the calm the re-arm relies on is the controller's own reading
    assert queue.release_held(now_utc=later) == []  # a calm reading alone releases nothing
    promotion = sign_promotion(
        executive_keypair=s["cfo"], charter=charter, operations=(DRAFT,), reason_code="CALMA", issued_at_utc=later
    )
    ctrl.rearm_and_promote(
        proof=promotion,
        charter=charter,
        executive_keys=s["exec_keys"],
        b_pressure=0.2,
        gl_drift_minor=0,
        now_utc=later + timedelta(seconds=1),
    )
    released = queue.release_held(now_utc=later + timedelta(seconds=2))
    assert [mode for mode, _ in released] == ["STRAIGHT_THROUGH"]
    assert queue.get_status(record_id) == "CLEARED"
    assert s["wb"].execute(released[0][1], now_utc=later + timedelta(seconds=3)).applied


def _approve_series(stack: Stack, prefix: str, waits: list[float]) -> None:
    t_open = T0
    for index, wait in enumerate(waits):
        staged = _bill(stack, f"{prefix}-{index:02d}", f"INV-{prefix}-{index:02d}", 10)
        _, _, t_sign, _ = approve(stack, staged, t_open, wait_s=wait, ttl_s=60.0)
        t_open = t_sign + timedelta(seconds=1)


def test_h25_mechanical_approval_cadence_is_detected(s: Stack) -> None:
    ctrl = s["ctrl"]
    _approve_series(s, "PO-RS", [5.6] * 20)  # the audit's evasion: just above the 1.1x "rushed" line
    assert ctrl.get_tier(DRAFT) == TIER_T2
    assert [alert["rule"] for alert in ctrl.rubber_stamp_alerts()] == ["MECHANICAL_CADENCE"]
    assert any("RUBBER_STAMP_SUSPECTED" in entry["reason"] for entry in ctrl.degradation_log)


def test_h25_one_veto_does_not_reset_the_rushed_streak(s: Stack) -> None:
    ctrl, queue, cfo = s["ctrl"], s["queue"], s["cfo"]
    _approve_series(s, "PO-RU", [5.05] * 10)
    vetoed = _bill(s, "PO-RU-VETO", "INV-RU-VETO", 10)
    _, record_id, _ = queue.submit(vetoed, now_utc=T0 + timedelta(hours=1))
    queue.reject(
        record_id,
        proof=sign_reject(
            approver_keypair=cfo,
            record_id=record_id,
            idempotency_key=vetoed.idempotency_key,
            reason_code="NO_CORRESPONDE",
            issued_at_utc=T0 + timedelta(hours=1),
        ),
        now_utc=T0 + timedelta(hours=1, seconds=1),
    )
    _approve_series(s, "PO-RV", [5.05] * 10)
    assert [alert["rule"] for alert in ctrl.rubber_stamp_alerts()] == ["RUSHED_18_OF_20"]
    assert ctrl.get_tier(DRAFT) == TIER_T2


def test_h25_attentive_review_raises_no_alert(s: Stack) -> None:
    waits = [8.0, 21.0, 13.5, 40.0, 9.0, 17.0, 33.0, 12.0, 26.0, 7.5] * 2
    _approve_series(s, "PO-OK", waits)
    assert s["ctrl"].rubber_stamp_alerts() == []
    assert s["ctrl"].get_tier(DRAFT) == TIER_T1


# ---------------------------------------------------------------------------
# Ola 2 — findings 20, 21, 22: P2P accounting, PO anchor and document-level reconciliation
# ---------------------------------------------------------------------------


def _line(qty: str, price: int = 1000) -> CommandLine:
    return CommandLine(sku="SKU-1", uom_code="EA", qty_decimal=qty, unit_price_minor=price)


def _move(stack: Stack, po: str, code: str, qty: str) -> None:
    stack["sub"].record_movement(
        event_id=f"{po}-{code}-{qty}",
        po_number=po,
        delivery_id=f"D-{po}",
        sku="SKU-1",
        uom_code="EA",
        movement_code=code,
        qty_decimal=qty,
        ts_utc=T0,
    )


def test_h20_repeated_sku_lines_cannot_bill_more_than_received(s: Stack) -> None:
    sub = s["sub"]
    receive(s, "PO-H20", 100)
    tripled = invoice_proposal("PO-H20", "INV-H20", "100", extra_lines=(("SKU-1", "100", 1000), ("SKU-1", "100", 1000)))
    with pytest.raises(SubledgerInvariantError) as exc:
        sub.stage_three_way_match(tripled)
    assert exc.value.code == "MASS_OVERBILLING_REJECTED"

    # Lines that add up to what was received are legitimate: they are summed, not refused.
    split = sub.stage_three_way_match(
        invoice_proposal("PO-H20", "INV-H20B", "60", extra_lines=(("SKU-1", "40", 1000),))
    )
    outcome, _ = post_bill(s, split, T0)
    assert outcome.applied
    assert sub.billed_quantity("PO-H20", "SKU-1") == Decimal("100.0000")

    # The guard right before the ERP write aggregates too: a hand-built proposal cannot slip repeats past it.
    honest = _bill(s, "PO-H20C", "INV-H20C", 100)
    repeated = _restage(honest, lines=(_line("50"), _line("50"), _line("50")), computed_exposure_minor=150_000)
    _, command, t_sign, _ = approve(s, repeated, T0 + timedelta(minutes=5))
    with pytest.raises(SubledgerInvariantError) as exc:
        s["wb"].execute(command, now_utc=t_sign)
    assert exc.value.code == "TOCTOU_OVERBILLING_REJECTED"
    assert s["erp"].posted_bills_by_po() == {"PO-H20": 100_000}


def test_h21_po_line_is_immutable_and_only_an_open_po_receives(s: Stack) -> None:
    sub = s["sub"]

    def register(sku: str = "SKU-1", price: int = 1000, supplier: str = SUPPLIER_A) -> None:
        sub.register_po_line(
            po_number="PO-H21",
            supplier_tax_id=supplier,
            sku=sku,
            uom_code="EA",
            ordered_qty="5",
            unit_price_minor=price,
        )

    register()
    attempts = [
        (lambda: register(price=5000), "PO_LINE_ALREADY_EXISTS"),
        (lambda: register(), "PO_LINE_ALREADY_EXISTS"),
        (lambda: register(sku="SKU-2", price=2000, supplier=SUPPLIER_B), "PO_HEADER_MISMATCH"),
    ]
    for attempt, expected in attempts:
        with pytest.raises(SubledgerInvariantError) as exc:
            attempt()
        assert exc.value.code == expected
    assert sub.get_po_line("PO-H21", "SKU-1").unit_price_minor == 1000

    assert sub.get_po_status("PO-H21") == "DRAFT"
    with pytest.raises(SubledgerInvariantError) as exc:
        _move(s, "PO-H21", "103", "5")
    assert exc.value.code == "PO_NOT_OPEN"

    sub.mark_po_open("PO-H21", erp_external_id="ERP-PO-H21")
    with pytest.raises(SubledgerInvariantError) as exc:
        _move(s, "PO-H21", "103", "6")
    assert exc.value.code == "OVER_RECEIPT_EXCEEDS_PO"
    _move(s, "PO-H21", "103", "5")
    _move(s, "PO-H21", "105", "5")
    assert sub.line_balances("PO-H21", "SKU-1")["105_net"] == Decimal("5.0000")


def test_h21_zero_priced_po_keeps_the_price_check(s: Stack) -> None:
    sub = s["sub"]
    receive(s, "PO-H21Z", 10, price=0)
    with pytest.raises(SubledgerInvariantError) as exc:
        sub.stage_three_way_match(invoice_proposal("PO-H21Z", "INV-H21Z", "10", price=9_999_999))
    assert exc.value.code == "PRICE_VARIANCE_EXCEEDED"
    free = sub.stage_three_way_match(invoice_proposal("PO-H21Z", "INV-H21Z", "10", price=0))
    assert free.computed_exposure_minor == 0


def test_h21_cancelled_and_closed_pos_accept_nothing(s: Stack) -> None:
    sub, queue, wb, erp = s["sub"], s["queue"], s["wb"], s["erp"]
    _, command, _ = queue.submit(_draft(s, "PO-H21K"), now_utc=T0)
    assert sub.get_po_status("PO-H21K") == "DRAFT"
    wb.execute(command, now_utc=T0)
    assert sub.get_po_status("PO-H21K") == "OPEN"  # the PO opens only when its draft is applied in the ERP

    wb.rollback_draft(command.idempotency_key, reason="COMPRA_CANCELADA", now_utc=T0)
    assert sub.get_po_status("PO-H21K") == "CANCELLED"
    assert erp.find_by_origin(command.erp_external_ref)["status"] == "CANCELLED"
    with pytest.raises(SubledgerInvariantError) as exc:
        _move(s, "PO-H21K", "103", "10")
    assert exc.value.code == "PO_NOT_OPEN"
    with pytest.raises(SubledgerInvariantError) as exc:
        sub.stage_three_way_match(invoice_proposal("PO-H21K", "INV-H21K", "10"))
    assert exc.value.code == "PO_NOT_OPEN"

    # A PO with goods on the floor cannot be cancelled, and its ERP draft is left untouched.
    _, live_command, _ = queue.submit(_draft(s, "PO-H21L"), now_utc=T0)
    wb.execute(live_command, now_utc=T0)
    _move(s, "PO-H21L", "103", "10")
    with pytest.raises(SubledgerInvariantError) as exc:
        wb.rollback_draft(live_command.idempotency_key, reason="TARDE", now_utc=T0)
    assert exc.value.code == "PO_HAS_RECEIPTS"
    assert erp.find_by_origin(live_command.erp_external_ref)["status"] == "DRAFT"

    # Fully billed -> CLOSED: nothing more is received or billed against it.
    outcome, _ = post_bill(s, _bill(s, "PO-H21C", "INV-H21C", 10), T0 + timedelta(minutes=5))
    assert outcome.applied and sub.get_po_status("PO-H21C") == "CLOSED"
    with pytest.raises(SubledgerInvariantError) as exc:
        sub.stage_three_way_match(invoice_proposal("PO-H21C", "INV-H21C-2", "1"))
    assert exc.value.code == "PO_NOT_OPEN"


def test_h21_billing_beyond_the_ordered_quantity_is_refused_even_on_corrupt_receipts(s: Stack) -> None:
    sub = s["sub"]
    receive(s, "PO-H21O", 10)
    # Receipts the movement API would never accept, written straight into the table.
    for code in ("103", "105"):
        sub.connection.execute(
            "INSERT INTO physical_movements (event_id, po_number, delivery_id, sku, uom_code, movement_code, "
            " qty_decimal, unit_cost_minor, ts_utc) VALUES (?, 'PO-H21O', 'D', 'SKU-1', 'EA', ?, '90.0000', 1000, ?)",
            (f"CORRUPT-{code}", code, T0.isoformat()),
        )
    with pytest.raises(SubledgerInvariantError) as exc:
        sub.stage_three_way_match(invoice_proposal("PO-H21O", "INV-H21O", "50"))
    assert exc.value.code == "OVER_BILLING_EXCEEDS_PO"


def test_h22_void_and_repost_to_another_payee_is_two_findings(s: Stack) -> None:
    sub, erp, rec, ctrl = s["sub"], s["erp"], s["rec"], s["ctrl"]
    outcome, t_sign = post_bill(s, _bill(s, "PO-H22", "INV-H22", 10), T0)
    assert rec.reconcile(now_utc=t_sign) == []

    erp.manual_accountant_void(outcome.external_id)
    erp.manual_accountant_gl_entry("PO-H22", 10_000, currency="CLP")  # same number, other payee, other currency
    findings = rec.reconcile(now_utc=t_sign + timedelta(minutes=1))
    assert sorted(f.kind for f in findings) == ["EXTERNAL_VOID_OR_EDIT", "ORPHAN_GL_ENTRY"]
    assert {f.po_number for f in findings} == {"PO-H22"}
    assert sub.is_po_locked("PO-H22")
    assert ctrl.get_tier(DRAFT) == TIER_T2


def test_h22_edited_and_reassigned_documents_are_caught(s: Stack) -> None:
    erp, rec, sub = s["erp"], s["rec"], s["sub"]
    edited, _ = post_bill(s, _bill(s, "PO-H22E", "INV-H22E", 10), T0)
    moved, _ = post_bill(s, _bill(s, "PO-H22M", "INV-H22M", 10), T0 + timedelta(minutes=5))
    untouched, t_sign = post_bill(s, _bill(s, "PO-H22U", "INV-H22U", 10), T0 + timedelta(minutes=10))
    assert rec.reconcile(now_utc=t_sign) == []

    erp.manual_accountant_edit_amount(edited.external_id, 99_000)
    erp.manual_accountant_reassign_po(moved.external_id, "PO-H22X")
    findings = rec.reconcile(now_utc=t_sign + timedelta(minutes=1))
    assert sorted((f.po_number, f.kind) for f in findings) == [
        ("PO-H22E", "EXTERNAL_VOID_OR_EDIT"),
        ("PO-H22M", "LEDGER_DRIFT"),
        ("PO-H22X", "LEDGER_DRIFT"),
    ]
    assert untouched.applied and not sub.is_po_locked("PO-H22U")

    # Two bills of the same amount swapped between two POs: the totals of each PO still add up.
    erp.manual_accountant_reassign_po(moved.external_id, "PO-H22U")
    erp.manual_accountant_reassign_po(untouched.external_id, "PO-H22M")
    swap = rec.reconcile(now_utc=t_sign + timedelta(minutes=2))
    drift = sorted((f.po_number, f.delta_minor) for f in swap if f.kind == "LEDGER_DRIFT")
    assert drift == [("PO-H22M", -10_000), ("PO-H22M", 10_000), ("PO-H22U", -10_000), ("PO-H22U", 10_000)]
    assert sub.is_po_locked("PO-H22U")

    # Locks are append-only events, and re-running the reconciler does not pile up duplicates.
    rec.reconcile(now_utc=t_sign + timedelta(minutes=3))
    assert [event["event"] for event in sub.lock_history("PO-H22E")] == ["LOCKED"]


# ---------------------------------------------------------------------------
# Ola 3 — findings 11, 12, 13, 14, 16, 17, 18, 19: transactional control plane
# ---------------------------------------------------------------------------

NOTHING_RECOVERED = {"recovered_applied": 0, "reopened_pending": 0, "expired": 0}


def test_h11_crash_between_erp_and_books_cannot_double_bill(s: Stack) -> None:
    sub, queue, erp, wb, audit = s["sub"], s["queue"], s["erp"], s["wb"], s["audit"]
    staged = _bill(s, "PO-H11", "INV-H11A", 20)
    record_id, command, t_sign, _ = approve(s, staged, T0)
    erp.fail_after_commit_once = True
    with pytest.raises(SimulatedTimeoutAfterCommit):
        wb.execute(command, now_utc=t_sign)  # the bill is in the ERP; the process dies here

    def second_invoice_for_the_same_goods() -> str:
        with pytest.raises(SubledgerInvariantError) as exc:
            sub.stage_three_way_match(invoice_proposal("PO-H11", "INV-H11B", "20"))
        return exc.value.code

    # The reservation taken before the ERP call already protects the goods, with no recovery yet.
    assert second_invoice_for_the_same_goods() == "MASS_OVERBILLING_REJECTED"
    assert sub.bill_status(command.idempotency_key) == "PENDING_POST"

    assert wb.recover_stale_applying(erp.find_by_origin, now_utc=t_sign + timedelta(seconds=30)) == NOTHING_RECOVERED
    recovered = wb.recover_stale_applying(erp.find_by_origin, now_utc=t_sign + timedelta(seconds=61))
    assert recovered == {**NOTHING_RECOVERED, "recovered_applied": 1}
    # One sweep settles the three books together.
    assert queue.get_status(record_id) == "APPLIED"
    assert audit.get(command.idempotency_key)["status"] == "APPLIED"
    assert sub.bill_status(command.idempotency_key) == "POSTED"
    assert second_invoice_for_the_same_goods() == "PO_NOT_OPEN"  # fully billed: the PO closed
    assert erp.posted_bills_by_po() == {"PO-H11": 20_000}


def test_h12_late_retry_settles_what_the_erp_already_holds(s: Stack) -> None:
    sub, queue, erp, wb, audit = s["sub"], s["queue"], s["erp"], s["wb"], s["audit"]
    record_id, command, t_sign, _ = approve(s, _bill(s, "PO-H12", "INV-H12", 10), T0)
    erp.fail_after_commit_once = True
    with pytest.raises(SimulatedTimeoutAfterCommit):
        wb.execute(command, now_utc=t_sign)

    late = wb.execute(command, now_utc=t_sign + timedelta(seconds=200))  # the 120 s signature has expired
    assert late.idempotent_skip and not late.applied
    assert audit.get(command.idempotency_key)["external_id"] == late.external_id
    assert (queue.get_status(record_id), sub.bill_status(command.idempotency_key)) == ("APPLIED", "POSTED")
    assert erp.count_by_origin(command.erp_external_ref) == 1

    # Expiry still stops what never reached the ERP.
    _, unused, t_unused, _ = approve(s, _bill(s, "PO-H12B", "INV-H12B", 10), T0 + timedelta(minutes=10))
    with pytest.raises(WritebackExecutionError) as exc:
        wb.execute(unused, now_utc=t_unused + timedelta(seconds=200))
    assert exc.value.code == "APPROVAL_EXPIRED"
    assert erp.find_by_origin(unused.erp_external_ref) is None
    assert sub.bill_status(unused.idempotency_key) is None


def test_h13_recovery_spares_fresh_rows_and_a_revoked_lease_fails_loudly(s: Stack) -> None:
    sub, queue, erp, wb = s["sub"], s["queue"], s["erp"], s["wb"]
    staged = _bill(s, "PO-H13", "INV-H13", 10)
    record_id, command, t_sign, _ = approve(s, staged, T0)
    erp.stall_before_commit_once = True
    with pytest.raises(SimulatedTimeoutInFlight):
        wb.execute(command, now_utc=t_sign)  # the write is still travelling to the ERP
    assert queue.get_status(record_id) == "APPLYING"

    assert wb.recover_stale_applying(erp.find_by_origin, now_utc=t_sign + timedelta(seconds=10)) == NOTHING_RECOVERED
    assert queue.get_status(record_id) == "APPLYING"  # a row in flight is not swept

    swept = wb.recover_stale_applying(erp.find_by_origin, now_utc=t_sign + timedelta(seconds=61))
    assert swept == {**NOTHING_RECOVERED, "reopened_pending": 1}
    assert (queue.get_status(record_id), sub.bill_status(command.idempotency_key)) == ("PENDING", "ABORTED")

    # The write that was in flight lands late: the ledger refuses the fenced writer.
    with pytest.raises(WritebackExecutionError) as exc:
        erp.complete_stalled_write()
    assert exc.value.code == "STALE_FENCING_TOKEN"
    assert erp.count_documents() == 0
    # And a worker whose lease is gone can never report success.
    with pytest.raises(GovernanceError) as exc_lease:
        queue.mark_applied(record_id, lease_token=1, now_utc=t_sign)
    assert exc_lease.value.code == "LEASE_REVOKED"

    # The reopened item goes through a fresh human approval and posts exactly once.
    outcome, _ = post_bill(s, staged, t_sign + timedelta(minutes=5))
    assert outcome.applied and erp.posted_bills_by_po() == {"PO-H13": 10_000}


def test_h14_overbilling_and_locks_stop_the_command_before_the_erp(s: Stack) -> None:
    sub, erp, wb = s["sub"], s["erp"], s["wb"]
    receive(s, "PO-H14", 100)
    first = sub.stage_three_way_match(invoice_proposal("PO-H14", "INV-H14A", "60"))
    second = sub.stage_three_way_match(invoice_proposal("PO-H14", "INV-H14B", "60"))
    _, command_1, _, _ = approve(s, first, T0)
    _, command_2, t_2, _ = approve(s, second, T0 + timedelta(seconds=10))

    erp.stall_before_commit_once = True
    with pytest.raises(SimulatedTimeoutInFlight):
        wb.execute(command_1, now_utc=t_2)  # 60 units reserved, bill not yet in the ERP
    with pytest.raises(SubledgerInvariantError) as exc:
        wb.execute(command_2, now_utc=t_2)
    assert exc.value.code == "TOCTOU_OVERBILLING_REJECTED"
    assert erp.count_documents() == 0  # the second bill never left for the ERP

    locked = _bill(s, "PO-H14L", "INV-H14L", 10)
    _, locked_command, t_locked, _ = approve(s, locked, T0 + timedelta(minutes=5))
    sub.lock_po("PO-H14L", "LEDGER_DRIFT:test", 1, t_locked)
    with pytest.raises(SubledgerInvariantError) as exc:
        wb.execute(locked_command, now_utc=t_locked)
    assert exc.value.code == "PO_RECONCILIATION_LOCKED"
    assert erp.count_documents() == 0 and sub.bill_status(locked_command.idempotency_key) is None


def test_h16_own_in_flight_bill_is_not_an_orphan_and_unlock_is_signed(s: Stack) -> None:
    sub, erp, wb, rec, ctrl = s["sub"], s["erp"], s["wb"], s["rec"], s["ctrl"]
    cfo, charter, keys = s["cfo"], s["charter"], s["approver_keys"]
    _, command, t_sign, _ = approve(s, _bill(s, "PO-H16", "INV-H16", 10), T0)
    erp.fail_after_commit_once = True
    with pytest.raises(SimulatedTimeoutAfterCommit):
        wb.execute(command, now_utc=t_sign)
    assert rec.reconcile(now_utc=t_sign) == []  # in the ERP, still PENDING_POST here: ours, not an orphan
    assert not sub.is_po_locked("PO-H16") and ctrl.get_tier(DRAFT) == TIER_T1
    settled = wb.execute(command, now_utc=t_sign + timedelta(seconds=1))
    assert settled.idempotent_skip

    erp.manual_accountant_void(settled.external_id)
    assert [f.kind for f in rec.reconcile(now_utc=t_sign + timedelta(minutes=1))] == ["EXTERNAL_VOID_OR_EDIT"]
    assert sub.is_po_locked("PO-H16")
    when = t_sign + timedelta(minutes=2)

    def proof(keypair: KeyPair, at=when, nonce: str | None = None):
        return sign_unlock(
            approver_keypair=keypair, po_number="PO-H16", reason_code="LEDGER_CORREGIDO", issued_at_utc=at, nonce=nonce
        )

    def unlock(unlock_proof, at=when) -> None:
        sub.unlock_po(
            "PO-H16",
            auth_proof=unlock_proof,
            verifier_keys=keys,
            charter=charter,
            erp=erp,
            now_utc=at + timedelta(seconds=1),
        )

    outsider = KeyPair.generate("practicante@empresa.cl")
    keys.register_keypair(outsider)
    cases = [
        (proof(outsider), "UNAUTHORIZED_SIGNER"),
        (proof(cfo).model_copy(update={"reason_code": "OTRA_COSA"}), "UNLOCK_SIGNATURE_INVALID"),
        (proof(cfo).model_copy(update={"po_number": "PO-OTRA"}), "UNLOCK_BINDING_MISMATCH"),
        (proof(cfo), "UNLOCK_DRIFT_NONZERO"),  # a valid signature cannot paper over live drift
    ]
    for unlock_proof, expected in cases:
        with pytest.raises(SubledgerInvariantError) as exc:
            unlock(unlock_proof)
        assert exc.value.code == expected
    assert sub.is_po_locked("PO-H16")

    erp.manual_accountant_repost(settled.external_id)  # the accountant restores the bill: drift is 0 again
    good = proof(cfo, nonce="unlock-nonce-0123456789")
    unlock(good)
    assert not sub.is_po_locked("PO-H16")
    history = sub.lock_history("PO-H16")
    assert [event["event"] for event in history] == ["LOCKED", "UNLOCKED"]
    assert history[-1]["principal_id"] == cfo.principal_id
    with pytest.raises(SubledgerInvariantError) as exc:
        unlock(good)
    assert exc.value.code == "PO_NOT_LOCKED"
    sub.lock_po("PO-H16", "LEDGER_DRIFT:otra-vez", 1, when)
    with pytest.raises(SubledgerInvariantError) as exc:
        unlock(good)
    assert exc.value.code == "NONCE_REPLAY_DETECTED"


def test_h17_two_connections_cannot_break_mass_conservation(s: Stack) -> None:
    first: OperationalSubledger = s["sub"]
    first.register_po_line(
        po_number="PO-H17",
        supplier_tax_id=SUPPLIER_A,
        sku="SKU-1",
        uom_code="EA",
        ordered_qty="200",
        unit_price_minor=1000,
    )
    first.mark_po_open("PO-H17", erp_external_id="ERP-PO-H17")
    _move(s, "PO-H17", "103", "100")  # 100 units blocked, none released yet
    other_conn = sqlite3.connect(s["dir"] / "control_plane.sqlite3", timeout=0.2, isolation_level=None)
    second = OperationalSubledger(
        other_conn, catalog=first.catalog, site_gateway_key=SITE_KEY, challenge_secret=CHAL_KEY
    )

    def release_60(node: OperationalSubledger, event_id: str) -> None:
        node.record_movement(
            event_id=event_id,
            po_number="PO-H17",
            delivery_id="D",
            sku="SKU-1",
            uom_code="EA",
            movement_code="105",
            qty_decimal="60",
            ts_utc=T0,
        )

    original, interleaved = first.billed_quantity, []

    def other_connection_tries_in_between(po: str, sku: str, **kwargs: object) -> Decimal:
        if not interleaved:
            try:
                release_60(second, "SECOND-105")
            except sqlite3.OperationalError as error:
                interleaved.append(str(error))
        return original(po, sku, **kwargs)

    try:
        first.billed_quantity = other_connection_tries_in_between
        release_60(first, "FIRST-105")
        assert interleaved == ["database is locked"]  # the write lock was taken before the first read
        with pytest.raises(SubledgerInvariantError) as exc:
            release_60(second, "SECOND-105")
        assert exc.value.code == "MASS_CONSERVATION_BREACH"
        balances = first.line_balances("PO-H17", "SKU-1")
        assert (balances["103_net"], balances["105_net"]) == (Decimal("100.0000"), Decimal("60.0000"))
    finally:
        other_conn.close()


def test_h18_stale_writer_is_fenced_and_one_origin_holds_one_document(tmp_path: Path) -> None:
    worker_1 = make_stack(tmp_path)
    worker_2 = make_stack(tmp_path, reuse=worker_1)
    try:
        staged = _draft(worker_1, "PO-H18")
        _, command, _ = worker_1["queue"].submit(staged, now_utc=T0)
        worker_1["erp"].stall_before_commit_once = True
        with pytest.raises(SimulatedTimeoutInFlight):
            worker_1["wb"].execute(command, now_utc=T0)  # worker 1 hangs mid-write

        with pytest.raises(WritebackExecutionError) as exc:
            worker_2["wb"].execute(command, now_utc=T0 + timedelta(seconds=5))
        assert exc.value.code == "CONCURRENT_IN_FLIGHT_CLAIM"

        erp_2 = worker_2["erp"]
        swept = worker_2["wb"].recover_stale_applying(erp_2.find_by_origin, now_utc=T0 + timedelta(seconds=61))
        assert swept == {**NOTHING_RECOVERED, "reopened_pending": 1}
        with pytest.raises(WritebackExecutionError) as exc:
            worker_1["erp"].complete_stalled_write()  # worker 1 wakes up after 300 s or more
        assert exc.value.code == "STALE_FENCING_TOKEN"

        mode, fresh, _ = worker_2["queue"].submit(staged, now_utc=T0 + timedelta(seconds=62))
        assert mode == "STRAIGHT_THROUGH"
        assert worker_2["wb"].execute(fresh, now_utc=T0 + timedelta(seconds=62)).applied
        assert erp_2.count_by_origin(command.erp_external_ref) == 1
        with pytest.raises(WritebackExecutionError) as exc:
            erp_2.create_document(fresh, fencing_token=10**6)
        assert exc.value.code == "ORIGIN_ALREADY_EXISTS"
    finally:
        close_stack(worker_2)
        close_stack(worker_1)


def test_h19_rollback_completes_after_a_crash_between_erp_and_audit(s: Stack) -> None:
    sub, queue, erp, wb, audit = s["sub"], s["queue"], s["erp"], s["wb"], s["audit"]
    _, command, _ = queue.submit(_draft(s, "PO-H19"), now_utc=T0)
    outcome = wb.execute(command, now_utc=T0)
    erp.unlink_draft(outcome.external_id)  # first half of a rollback; the process dies before the second

    assert wb.rollback_draft(command.idempotency_key, reason="REINTENTO", now_utc=T0) == outcome.external_id
    assert audit.get(command.idempotency_key)["status"] == "ROLLED_BACK"
    assert (erp.find_by_origin(command.erp_external_ref)["status"], sub.get_po_status("PO-H19")) == (
        "CANCELLED",
        "CANCELLED",
    )
    assert wb.rollback_draft(command.idempotency_key, reason="OTRA_VEZ", now_utc=T0) == outcome.external_id
    with pytest.raises(WritebackExecutionError) as exc:
        wb.execute(command, now_utc=T0)
    assert exc.value.code == "ROLLED_BACK_KEY_IMMUTABLE"


# -- Ola 4: site edge, blind count, break-glass and quarantine ----------------------------------------

GATE, BLOCKED, COUNT = SiteEventType.GATE_ARRIVED, SiteEventType.BLOCKED_103, SiteEventType.BLIND_COUNT


def _site_code(action) -> str:
    with pytest.raises(SiteGuardrailError) as exc:
        action()
    return exc.value.code


def _server_code(action) -> str:
    with pytest.raises(SubledgerInvariantError) as exc:
        action()
    return exc.value.code


def _device_resign(envelope: SiteToServerEnvelope, **changes: object) -> SiteToServerEnvelope:
    """A device-key holder edits an envelope and signs it again with the only key it has."""
    altered = envelope.model_copy(update=changes)
    mac = compute_domain_hmac(DEVICE_KEY, DOMAIN_SITE_DEVICE, altered.signing_body())
    return altered.model_copy(update={"site_hmac_sha256": mac})


def _as_gateway(
    source: SiteToServerEnvelope, *, key: bytes = SITE_KEY, seq_no: int = 1, prev: str = "GENESIS"
) -> SiteToServerEnvelope:
    return SiteToServerEnvelope.seal_as_gateway(
        site_gateway_key=key, source=source, offline_buffered=False, seq_no=seq_no, prev_event_hash=prev
    )


def _count_event(
    stack: Stack,
    event_id: str,
    delivery: str,
    po: str,
    challenge: BlindCountChallenge,
    pallets: list[tuple[str, str]],
    when,
    *,
    bin_location: str = "Q-01",
) -> None:
    """The handheld submits a blind count to the site node."""
    payload = blind_count(challenge, pallets, bin_location=bin_location)
    stack["site"].ingest_event(device_event(event_id, delivery, po, COUNT, when, payload), now_utc=when)


def _permit(signer: KeyPair, *, claims_to_be: str | None = None, **fields: object) -> BreakGlassPayload:
    """A break-glass permit built by hand, so a test can sign anything a supervisor's key could sign."""
    unsigned = BreakGlassPayload(
        supervisor_id=claims_to_be or signer.principal_id, supervisor_signature_ed25519="A" * 88, **fields
    )
    signature = signer.sign(DOMAIN_BREAK_GLASS, unsigned.signing_body())
    return unsigned.model_copy(update={"supervisor_signature_ed25519": signature})


def test_h05_a_raw_device_envelope_carries_no_gateway_authority(s: Stack) -> None:
    site, sub = s["site"], s["sub"]
    open_po(s, "PO-H05", (("SKU-1", "50", 1000),))
    challenge = issue_challenge(s, "CH-H05", "DEL-H05", "PO-H05", "50")
    when = T0 + timedelta(minutes=1)
    raw = device_event("EV-H05-1", "DEL-H05", "PO-H05", COUNT, when, blind_count(challenge, [("SKU-1", "50")]))

    # The node refuses the count (no truck ever arrived), so it never reaches the outbox...
    assert _site_code(lambda: site.ingest_event(raw, now_utc=when)) == "ILLEGAL_TRANSITION"
    assert site.pending_outbox() == []
    # ...and the server refuses a raw device envelope, whoever delivers it.
    assert _server_code(lambda: sub.ingest_site_envelope(raw, now_utc=when)) == "UNSIGNED_RAW_DEVICE_ENVELOPE"
    # Holding the device key does not let anyone seal as the gateway.
    forgeries = (
        raw.model_copy(update={"seq_no": 1, "prev_event_hash": "GENESIS"}),
        _device_resign(raw, seq_no=1, prev_event_hash="GENESIS"),
        _as_gateway(raw, key=DEVICE_KEY),
    )
    for forged in forgeries:
        assert _server_code(lambda e=forged: sub.ingest_site_envelope(e, now_utc=when)) == "SITE_HMAC_INVALID"
    assert sub.line_balances("PO-H05", "SKU-1")["105_net"] == Decimal("0")
    assert _count(s, "site_ingested_envelopes") == 0

    # The two directions are separate domains: a gateway-sealed envelope is not a device event.
    assert _site_code(lambda: site.ingest_event(_as_gateway(raw), now_utc=when)) == "HMAC_VERIFICATION_FAILED"
    # The node chains only the events of its own site.
    foreign = device_event("EV-H05-2", "DEL-SID", "PO-H05", GATE, when, site_id="OTRO-SITIO-99")
    assert _site_code(lambda: site.ingest_event(foreign, now_utc=when)) == "SITE_ID_MISMATCH"


def test_h06_blind_challenge_is_bound_to_its_sku_bin_and_server_hmac(s: Stack) -> None:
    site, sub, conn = s["site"], s["sub"], s["conn"]
    open_po(s, "PO-H06", (("SKU-1", "50", 1000), ("SKU-2", "5", 2000)))
    challenge = issue_challenge(s, "CH-H06", "DEL-H06", "PO-H06", "50")  # SKU-1 at Q-01
    assert "expected" not in challenge.model_dump_json()  # the handheld never sees the quantity
    too_much = lambda: issue_challenge(s, "CH-BIG", "DEL-BIG", "PO-H06", "1000000", sku="SKU-2")  # noqa: E731
    assert _server_code(too_much) == "BLIND_EXPECTED_EXCEEDS_PO"
    walk_to_blocked_103(site, delivery_id="DEL-H06", po_number="PO-H06", t_start=T0, prefix="H06")

    def attempt(n: int, payload: BlindCountPayload) -> ServerDisposition:
        when = T0 + timedelta(minutes=10 + n)
        site.ingest_event(device_event(f"H06-C{n}", "DEL-H06", "PO-H06", COUNT, when, payload), now_utc=when)
        return site.drain_outbox(sub, now_utc=when)[-1]

    other_sku = attempt(1, blind_count(challenge, [("SKU-2", "5")]))
    other_bin = attempt(2, blind_count(challenge, [("SKU-1", "50")], bin_location="OTRA-UBIC"))
    guessed = blind_count(challenge, [("SKU-1", "50")]).model_copy(update={"challenge_hmac": "ab" * 32})
    forged_hmac = attempt(3, guessed)
    conn.execute("UPDATE blind_challenges SET sku = 'SKU-2' WHERE challenge_id = 'CH-H06'")  # someone edits the row
    edited_row = attempt(4, blind_count(challenge, [("SKU-2", "5")]))
    conn.execute("UPDATE blind_challenges SET sku = 'X' WHERE challenge_id = 'CH-H06'")  # ...or breaks it outright
    broken_row = attempt(5, blind_count(challenge, [("SKU-1", "50")]))
    conn.execute("UPDATE blind_challenges SET sku = 'SKU-1' WHERE challenge_id = 'CH-H06'")

    verdicts = (other_sku, other_bin, forged_hmac, edited_row, broken_row)
    expected = ["BLIND_CHALLENGE_BINDING"] * 2 + ["BLIND_CHALLENGE_TAMPERED"] * 3
    assert [(d.outcome, d.reject_code) for d in verdicts] == [("REJECTED", code) for code in expected]
    assert _count(s, "physical_movements") == 0
    assert conn.execute("SELECT consumed FROM blind_challenges WHERE challenge_id = 'CH-H06'").fetchone()[0] == 0
    assert site.get_delivery_state("DEL-H06")["state"] == "DISCREPANCY_HOLD"
    assert [letter["event_id"] for letter in sub.site_dead_letters()] == [f"H06-C{n}" for n in range(1, 6)]
    assert [row["reject_code"] for row in site.server_rejections()] == expected


def test_h06_the_expected_quantity_decides_between_hold_and_release(s: Stack) -> None:
    site, sub, conn = s["site"], s["sub"], s["conn"]
    open_po(s, "PO-H06Q", (("SKU-1", "50", 1000),))
    first = issue_challenge(s, "CH-H06Q-1", "DEL-H06Q", "PO-H06Q", "50")
    walk_to_blocked_103(site, delivery_id="DEL-H06Q", po_number="PO-H06Q", t_start=T0, prefix="H06Q")

    def count(n: int, challenge: BlindCountChallenge, counted: str) -> ServerDisposition:
        when = T0 + timedelta(minutes=10 + n)
        _count_event(s, f"H06Q-C{n}", "DEL-H06Q", "PO-H06Q", challenge, [("SKU-1", counted)], when)
        return site.drain_outbox(sub, now_utc=when)[-1]

    short = count(1, first, "49")
    assert (short.outcome, short.delivery_state) == ("APPLIED", "DISCREPANCY_HOLD")
    assert sub.line_balances("PO-H06Q", "SKU-1")["105_net"] == Decimal("0")  # nothing is released on a mismatch
    assert site.quarantine_occupancy() == 1

    guess_again = count(2, first, "50")  # a second answer to the same challenge: no guessing until it fits
    assert (guess_again.outcome, guess_again.reject_code) == ("REJECTED", "BLIND_CHALLENGE_REPLAY")

    recount = issue_challenge(s, "CH-H06Q-2", "DEL-H06Q", "PO-H06Q", "50", issued_at=T0 + timedelta(minutes=12))
    exact = count(3, recount, "50")
    assert (exact.outcome, exact.delivery_state) == ("APPLIED", "READY_FOR_SERVER_105")
    balances = sub.line_balances("PO-H06Q", "SKU-1")
    assert (balances["103_net"], balances["105_net"]) == (Decimal("50.0000"), Decimal("50.0000"))
    assert site.get_delivery_state("DEL-H06Q")["state"] == "READY_FOR_SERVER_105"
    assert site.quarantine_occupancy() == 0
    outcomes = conn.execute("SELECT challenge_id, outcome FROM blind_challenges ORDER BY challenge_id").fetchall()
    assert outcomes == [("CH-H06Q-1", "DISCREPANCY_HOLD"), ("CH-H06Q-2", "READY_FOR_SERVER_105")]
    once_more = lambda: issue_challenge(s, "CH-H06Q-3", "DEL-H06Q", "PO-H06Q", "1")  # noqa: E731
    assert _server_code(once_more) == "RECEIPT_ALREADY_RELEASED"


def test_h06_challenge_expiry_is_judged_by_the_server_clock(s: Stack) -> None:
    site, sub = s["site"], s["sub"]
    open_po(s, "PO-H06T", (("SKU-1", "90", 1000),))

    def counted_at_minute_30(n: int, *, link_online: bool, server_now) -> ServerDisposition:
        delivery = f"DEL-H06T-{n}"
        challenge = issue_challenge(s, f"CH-H06T-{n}", delivery, "PO-H06T", "30", valid_hours=1.0)
        site.link_online = link_online
        walk_to_blocked_103(site, delivery_id=delivery, po_number="PO-H06T", t_start=T0, prefix=f"H06T{n}")
        _count_event(s, f"H06T{n}-C", delivery, "PO-H06T", challenge, [("SKU-1", "30")], T0 + timedelta(minutes=30))
        site.link_online = True
        return site.drain_outbox(sub, now_utc=server_now)[-1]

    two_hours_later = T0 + timedelta(hours=2)  # the challenge expired at T0 + 1 h
    online = counted_at_minute_30(1, link_online=True, server_now=two_hours_later)
    buffered = counted_at_minute_30(2, link_online=False, server_now=two_hours_later)
    too_old = counted_at_minute_30(3, link_online=False, server_now=T0 + timedelta(hours=30))
    assert [(d.outcome, d.reject_code, d.delivery_state) for d in (online, buffered, too_old)] == [
        ("REJECTED", "BLIND_CHALLENGE_EXPIRED", "DISCREPANCY_HOLD"),  # the sender's clock is not evidence
        ("APPLIED", None, "READY_FOR_SERVER_105"),  # the gateway attests it buffered the count offline
        ("REJECTED", "BLIND_CHALLENGE_EXPIRED", "DISCREPANCY_HOLD"),  # ...but only for a bounded outage
    ]
    assert sub.line_balances("PO-H06T", "SKU-1")["105_net"] == Decimal("30.0000")


def test_h07_freshness_is_enforced_by_the_node_not_declared_by_the_device(s: Stack) -> None:
    site = s["site"]
    stale = device_event("EV-H07-1", "DEL-H07", "PO-H07", GATE, T0 - timedelta(days=20))
    patient = device_event("EV-H07-2", "DEL-H07", "PO-H07", GATE, T0 - timedelta(minutes=20), max_age_seconds=86_400)
    early = device_event("EV-H07-3", "DEL-H07", "PO-H07", GATE, T0 + timedelta(minutes=20))
    cases = [
        (stale, "STALE_EVENT_REJECTED"),
        (_device_resign(stale, offline_buffered=True), "FORGED_GATEWAY_METADATA"),
        (_device_resign(stale, seq_no=7), "FORGED_GATEWAY_METADATA"),
        (_device_resign(stale, prev_event_hash="GENESIS"), "FORGED_GATEWAY_METADATA"),
        (patient, "STALE_EVENT_REJECTED"),  # a device asking for a day of tolerance gets the node's ceiling
        (early, "FUTURE_TIMESTAMP_ANOMALY"),
    ]
    for envelope, expected in cases:
        assert _site_code(lambda e=envelope: site.ingest_event(e, now_utc=T0)) == expected
    assert site.pending_outbox() == [] and site.get_delivery_state("DEL-H07") is None

    chained = site.ingest_event(device_event("EV-H07-4", "DEL-H07", "PO-H07", GATE, T0), now_utc=T0)
    assert (chained.seq_no, chained.offline_buffered) == (1, False)  # only the node writes these two fields
    site.link_online = False
    weighed = device_event("EV-H07-5", "DEL-H07", "PO-H07", SiteEventType.WEIGHED_IN, T0 + timedelta(minutes=1))
    assert site.ingest_event(weighed, now_utc=T0 + timedelta(minutes=1)).offline_buffered is True


def test_h08_break_glass_is_single_use_and_bound_to_site_load_and_time(tmp_path: Path) -> None:
    supervisor, rogue = KeyPair.generate("sup@x.cl"), KeyPair.generate("rogue@x.cl")
    keys = registry(supervisor)
    node = make_site(tmp_path / "q1.sqlite3", site_id="DC-Q", supervisor_keys=keys, quarantine_capacity=1)
    roomy = make_site(tmp_path / "q2.sqlite3", site_id="DC-Q", supervisor_keys=keys, quarantine_capacity=5)
    try:
        walk_to_blocked_103(node, delivery_id="DEL-1", po_number="PO-1", t_start=T0, prefix="A")  # the floor is full
        start = T0 + timedelta(minutes=30)
        for site, delivery, prefix in ((node, "DEL-2", "B"), (node, "DEL-3", "C"), (roomy, "DEL-2", "R")):
            walk_to_blocked_103(
                site, delivery_id=delivery, po_number="PO-2", t_start=start, prefix=prefix, upto=SiteEventType.UNLOADING
            )
        when = start + timedelta(minutes=4)
        fields = {
            "site_id": "DC-Q",
            "delivery_id": "DEL-2",
            "cost_center": "CC-X",
            "reason_code": "COLD_CHAIN",
            "nonce": "bg-nonce-0123456789",
            "issued_at_utc": when,
            "expires_at_utc": when + timedelta(seconds=300),
            "quarantine_load_at_trigger": 1,
            "quarantine_capacity": 1,
        }

        def blocked(site, delivery: str, event_id: str, permit: BreakGlassPayload | None) -> None:
            event = device_event(event_id, delivery, "PO-2", BLOCKED, when, site_id="DC-Q")
            site.ingest_event(event, now_utc=when, break_glass=permit)

        month_old = when - timedelta(days=30)
        refused = [
            (None, "QUARANTINE_FLOOR_OVERFLOW"),
            (_permit(supervisor, **{**fields, "quarantine_capacity": 999_999}), "BREAK_GLASS_CAPACITY_MISMATCH"),
            (_permit(supervisor, **{**fields, "quarantine_load_at_trigger": 0}), "BREAK_GLASS_LOAD_MISMATCH"),
            (_permit(supervisor, **{**fields, "site_id": "DC-OTRO"}), "BREAK_GLASS_SITE_MISMATCH"),
            (_permit(supervisor, **{**fields, "delivery_id": "DEL-9"}), "BREAK_GLASS_DELIVERY_MISMATCH"),
            (
                _permit(supervisor, **{**fields, "expires_at_utc": when + timedelta(hours=1)}),
                "BREAK_GLASS_TTL_EXCEEDED",
            ),
            (
                _permit(
                    supervisor,
                    **{**fields, "issued_at_utc": month_old, "expires_at_utc": month_old + timedelta(seconds=300)},
                ),
                "BREAK_GLASS_EXPIRED",
            ),
            (_permit(rogue, claims_to_be=supervisor.principal_id, **fields), "BREAK_GLASS_SIGNATURE_INVALID"),
            (
                _permit(supervisor, **fields).model_copy(update={"cost_center": "CC-AJENO"}),
                "BREAK_GLASS_SIGNATURE_INVALID",
            ),
        ]
        for permit, expected in refused:
            assert _site_code(lambda p=permit: blocked(node, "DEL-2", "B-004", p)) == expected
        assert node.quarantine_occupancy() == 1 and node.overflow_events() == []

        good = sign_break_glass(
            supervisor_keypair=supervisor,
            site_id="DC-Q",
            delivery_id="DEL-2",
            cost_center="CC-X",
            reason_code="COLD_CHAIN",
            quarantine_load_at_trigger=1,
            quarantine_capacity=1,
            issued_at_utc=when,
        )
        blocked(node, "DEL-2", "B-004", good)
        (logged,) = node.overflow_events()
        assert (logged["imputation"], logged["cost_center"], logged["load_after"], logged["capacity"]) == (
            "OVERFLOW_IMPUTED",
            "CC-X",
            2,
            1,
        )
        assert (logged["nonce"], logged["signature_ed25519"]) == (good.nonce, good.supervisor_signature_ed25519)
        assert (logged["issued_at_utc"], logged["expires_at_utc"], logged["quarantine_state"]) == (
            good.issued_at_utc.isoformat(),
            good.expires_at_utc.isoformat(),
            "FLOOR_OVERFLOW",
        )

        # The same permit again, still inside its window, for the next truck.
        assert _site_code(lambda: blocked(node, "DEL-3", "C-004", good)) == "BREAK_GLASS_REPLAY"
        # A permit nobody needed is not swallowed, and nobody can mint a long-lived one.
        spare = sign_break_glass(
            supervisor_keypair=supervisor,
            site_id="DC-Q",
            delivery_id="DEL-2",
            cost_center="CC-X",
            reason_code="POR_LAS_DUDAS",
            quarantine_load_at_trigger=0,
            quarantine_capacity=5,
            issued_at_utc=when,
        )
        assert _site_code(lambda: blocked(roomy, "DEL-2", "R-004", spare)) == "BREAK_GLASS_NOT_REQUIRED"
        at_the_gate = device_event("S-001", "DEL-4", "PO-2", GATE, when, site_id="DC-Q")
        waved = lambda: roomy.ingest_event(at_the_gate, now_utc=when, break_glass=spare)  # noqa: E731
        assert _site_code(waved) == "BREAK_GLASS_NOT_REQUIRED"
        long_lived = lambda: sign_break_glass(  # noqa: E731
            supervisor_keypair=supervisor,
            site_id="DC-Q",
            delivery_id="DEL-2",
            cost_center="CC-X",
            reason_code="UN_ANIO",
            quarantine_load_at_trigger=1,
            quarantine_capacity=1,
            issued_at_utc=when,
            ttl_seconds=365 * 86_400.0,
        )
        assert _site_code(long_lived) == "BREAK_GLASS_TTL_EXCEEDED"
    finally:
        node.close()
        roomy.close()


def test_h15_a_rejected_count_leaves_nothing_behind_and_the_chain_moves_on(s: Stack) -> None:
    site, sub, conn = s["site"], s["sub"], s["conn"]
    open_po(s, "PO-H15", (("SKU-1", "100", 1000),))
    challenge = issue_challenge(s, "CH-H15", "DEL-W1", "PO-H15", "100")
    for code in ("103", "105"):  # another delivery takes 30 units of the PO after the challenge was issued
        sub.record_movement(
            event_id=f"W0-{code}",
            po_number="PO-H15",
            delivery_id="DEL-W0",
            sku="SKU-1",
            uom_code="EA",
            movement_code=code,
            qty_decimal="30",
            ts_utc=T0,
        )
    walk_to_blocked_103(site, delivery_id="DEL-W1", po_number="PO-H15", t_start=T0, prefix="W")
    two_pallets = [("SKU-1", "60"), ("SKU-1", "40")]
    _count_event(s, "W-005", "DEL-W1", "PO-H15", challenge, two_pallets, T0 + timedelta(minutes=10))
    walk_to_blocked_103(site, delivery_id="DEL-W2", po_number="PO-H15", t_start=T0 + timedelta(minutes=20), prefix="X")
    sent = site.pending_outbox()

    dispositions = site.drain_outbox(sub, now_utc=T0 + timedelta(minutes=30))
    assert [d.outcome for d in dispositions] == ["APPLIED"] * 4 + ["REJECTED"] + ["APPLIED"] * 4
    assert dispositions[4].reject_code == "OVER_RECEIPT_EXCEEDS_PO"  # pallet 1 fitted, pallet 2 did not
    balances = sub.line_balances("PO-H15", "SKU-1")
    assert (balances["103_net"], balances["105_net"]) == (Decimal("30.0000"), Decimal("30.0000"))  # pallet 1 undone
    assert conn.execute("SELECT consumed, outcome FROM blind_challenges").fetchone() == (0, "ISSUED")
    assert site.pending_outbox() == []  # the eight other envelopes went through: the site is not stuck
    (letter,) = sub.site_dead_letters()
    assert (letter["seq_no"], letter["event_id"], letter["reject_code"]) == (5, "W-005", "OVER_RECEIPT_EXCEEDS_PO")

    # At-least-once delivery: the whole outbox sent again changes nothing.
    movements = _count(s, "physical_movements")
    for envelope in sent:
        assert sub.ingest_site_envelope(envelope, now_utc=T0 + timedelta(minutes=31)) == ["IDEMPOTENT_REPLAY_ACK"]
    assert _count(s, "physical_movements") == movements
    # Another envelope under a sequence already taken, or a gap in the sequence, is a broken chain.
    stranger = device_event("W-999", "DEL-W9", "PO-H15", GATE, T0)
    for seq_no in (1, 11):
        impostor = _as_gateway(stranger, seq_no=seq_no)
        assert _server_code(lambda e=impostor: sub.ingest_site_envelope(e, now_utc=T0)) == "SITE_CHAIN_BROKEN"

    # Two pallets of one SKU in one count, when they do fit: one movement per pallet.
    recount = issue_challenge(s, "CH-H15-B", "DEL-W1", "PO-H15", "70", issued_at=T0 + timedelta(minutes=32))
    refit = [("SKU-1", "30"), ("SKU-1", "40")]
    _count_event(s, "W-006", "DEL-W1", "PO-H15", recount, refit, T0 + timedelta(minutes=40))
    (released,) = site.drain_outbox(sub, now_utc=T0 + timedelta(minutes=41))
    assert released.delivery_state == "READY_FOR_SERVER_105"
    keys = conn.execute("SELECT event_id FROM physical_movements WHERE event_id LIKE '%W-006%' ORDER BY id").fetchall()
    assert [key for (key,) in keys] == [
        "DC-01:W-006:L0:103:SKU-1",
        "DC-01:W-006:L0:105:SKU-1",
        "DC-01:W-006:L1:103:SKU-1",
        "DC-01:W-006:L1:105:SKU-1",
    ]
    assert sub.line_balances("PO-H15", "SKU-1")["105_net"] == Decimal("100.0000")
    superseded = conn.execute("SELECT consumed, outcome FROM blind_challenges WHERE challenge_id = 'CH-H15'")
    assert superseded.fetchone() == (1, "SUPERSEDED")  # the unanswered challenge cannot be answered any more


def test_h26_the_quarantine_slot_is_freed_only_by_a_signed_server_disposition(tmp_path: Path) -> None:
    s = make_stack(tmp_path, quarantine_capacity=1)
    try:
        site, sub = s["site"], s["sub"]
        open_po(s, "PO-H26", (("SKU-1", "100", 1000),))
        first = issue_challenge(s, "CH-H26-1", "DEL-1", "PO-H26", "40")
        walk_to_blocked_103(site, delivery_id="DEL-1", po_number="PO-H26", t_start=T0, prefix="A")
        leaves = T0 + timedelta(minutes=6)
        site.ingest_event(device_event("A-DEP", "DEL-1", "PO-H26", SiteEventType.DEPART, leaves), now_utc=leaves)
        assert site.quarantine_occupancy() == 1  # the truck left; its goods are still on the quarantine floor

        start_2 = T0 + timedelta(minutes=10)
        walk_to_blocked_103(
            site, delivery_id="DEL-2", po_number="PO-H26", t_start=start_2, prefix="B", upto=SiteEventType.UNLOADING
        )
        too_soon = device_event("B-004", "DEL-2", "PO-H26", BLOCKED, start_2 + timedelta(minutes=4))
        refusal = _site_code(lambda: site.ingest_event(too_soon, now_utc=too_soon.event_ts_utc))
        assert refusal == "QUARANTINE_FLOOR_OVERFLOW"

        counted = T0 + timedelta(minutes=20)
        _count_event(s, "A-005", "DEL-1", "PO-H26", first, [("SKU-1", "40")], counted)
        assert site.quarantine_occupancy() == 1  # the site cannot release itself: it does not know what was expected
        sent = site.pending_outbox()
        for envelope in sent:
            sub.ingest_site_envelope(envelope, now_utc=counted)
        verdict = sub.site_disposition("DC-01", sent[-1].seq_no)
        assert verdict.delivery_state == "READY_FOR_SERVER_105"

        # Nobody but the server can write that verdict, and verdicts apply in sequence.
        forged = sub.site_disposition("DC-01", sent[0].seq_no).model_copy(
            update={"delivery_state": "READY_FOR_SERVER_105"}
        )
        assert _site_code(lambda: site.apply_server_disposition(forged)) == "DISPOSITION_HMAC_INVALID"
        assert _site_code(lambda: site.apply_server_disposition(verdict)) == "DISPOSITION_OUT_OF_ORDER"
        assert site.quarantine_occupancy() == 1

        site.drain_outbox(sub, now_utc=counted)  # sent again after the "crash": acknowledged, applied in order
        state = site.get_delivery_state("DEL-1")
        assert (state["state"], state["truck_departed"], state["in_quarantine"]) == (
            "READY_FOR_SERVER_105",
            True,
            False,
        )
        assert site.quarantine_occupancy() == 0
        assert site.apply_server_disposition(verdict) is False  # a verdict replayed later changes nothing

        retry_at = T0 + timedelta(minutes=25)
        site.ingest_event(device_event("B-004", "DEL-2", "PO-H26", BLOCKED, retry_at), now_utc=retry_at)
        assert site.quarantine_occupancy() == 1 and site.overflow_events() == []  # no break-glass was needed

        # A delivery rejected in full leaves quarantine too: 30 returned, zero left to count.
        second = issue_challenge(s, "CH-H26-2", "DEL-2", "PO-H26", "30", issued_at=retry_at)
        returned_at = retry_at + timedelta(minutes=5)
        rejected = Return124Payload(
            sku="SKU-1", uom_code="EA", rejected_decimal="30", inspector_badge_id="QA-01", carrier_ack_sha256="b" * 64
        )
        back = device_event("B-005", "DEL-2", "PO-H26", SiteEventType.RETURN_124, returned_at, rejected)
        site.ingest_event(back, now_utc=returned_at)
        after_return = site.drain_outbox(sub, now_utc=returned_at)[-1]
        assert after_return.delivery_state is None and site.quarantine_occupancy() == 1  # nobody counted what is left
        counted_2 = returned_at + timedelta(minutes=1)
        _count_event(s, "B-006", "DEL-2", "PO-H26", second, [("SKU-1", "0")], counted_2)
        (closed,) = site.drain_outbox(sub, now_utc=counted_2)
        assert closed.delivery_state == "READY_FOR_SERVER_105" and site.quarantine_occupancy() == 0
        balances = sub.line_balances("PO-H26", "SKU-1")
        assert (balances["103_net"], balances["105_net"], balances["124_net"]) == (
            Decimal("70.0000"),
            Decimal("40.0000"),
            Decimal("30.0000"),
        )
    finally:
        close_stack(s)


# -- Ola 5: SQL audit assertions (finding 27) ---------------------------------------------------------

# The rows the project's own SQL test injects (tests/test_sql_assertions_fail_closed.py).
ORIGINAL_SQL_VIOLATIONS = (
    "INSERT INTO gl_inventory_adjustments VALUES ('DOC-NULL-VERIF', '551', '2026-11-10', 'FIN-01')",
    "INSERT INTO site_scrap_telemetry VALUES ('TX-N1', 'DOC-NULL-VERIF', NULL, 0.01)",
    "INSERT INTO gl_inventory_adjustments VALUES ('DOC-NULL-WEIGHT', '552', '2026-11-10', 'FIN-01')",
    "INSERT INTO site_scrap_telemetry VALUES ('TX-N2', 'DOC-NULL-WEIGHT', 1, NULL)",
    "INSERT INTO gl_inventory_adjustments VALUES ('DOC-SAP-DATS', '551', '20261101', 'FIN-01')",
    "INSERT INTO gl_inventory_adjustments VALUES ('DOC-NULL-BADGE', '701', '2026-11-11', 'FIN-01')",
    "INSERT INTO site_scrap_telemetry VALUES ('TX-N3', 'DOC-NULL-BADGE', 1, 0.01)",
    "INSERT INTO site_blind_counts VALUES ('DOC-NULL-BADGE', 'hash-ok', NULL, 0)",
    "INSERT INTO gl_inventory_adjustments VALUES ('DOC-NULL-REVEAL', '702', '2026-11-11', 'FIN-01')",
    "INSERT INTO site_scrap_telemetry VALUES ('TX-N4', 'DOC-NULL-REVEAL', 1, 0.01)",
    "INSERT INTO site_blind_counts VALUES ('DOC-NULL-REVEAL', 'hash-ok', 'OP-99', NULL)",
    "INSERT INTO po_items VALUES ('PO-NULL-DEMAND', 'SKU-NEW', 'DC-1', 9999.0, '2026-11-12')",
    "INSERT INTO po_items VALUES ('PO-NULL-RATE', 'SKU-Z', 'DC-1', 500.0, '2026-11-12')",
    "INSERT INTO demand_baselines VALUES ('SKU-Z', 'DC-1', NULL)",
)
GO_LIVE = "2026-11-01"


def _flagged(result: dict[str, list[tuple]]) -> dict[str, list[str]]:
    """`{"A1": [...], "A2": [...], "A3": [...]}` with the identifier of every row an assertion raised."""
    return {"A" + name.split("_")[1]: sorted(row[0] for row in rows) for name, rows in result.items()}


def test_h27_level0_assertions_refuse_a_non_iso_go_live_date() -> None:
    conn = _build_audit_db()
    try:
        for statement in ORIGINAL_SQL_VIOLATIONS:
            conn.execute(statement)
        assert _flagged(run_fail_closed_sql_audit(conn, GO_LIVE)) == {
            "A1": ["DOC-NULL-VERIF", "DOC-NULL-WEIGHT", "DOC-SAP-DATS"],
            "A2": ["DOC-NULL-BADGE", "DOC-NULL-REVEAL"],
            "A3": ["PO-NULL-DEMAND", "PO-NULL-RATE"],
        }
        # In another format the parameter used to hide six of these seven rows; now the audit refuses to run.
        for not_iso in ("20261101", "2026/11/01", "2026-11-01 ", "2026-11-01\n", "", None):
            with pytest.raises(ValueError, match="go_live_date"):
                run_fail_closed_sql_audit(conn, not_iso)
        with pytest.raises(ValueError, match="aggregate_window_days"):
            run_fail_closed_sql_audit(conn, GO_LIVE, aggregate_window_days=0)
        assert erp_bridge.run_fail_closed_sql_audit is run_fail_closed_sql_audit  # still importable from its old home
    finally:
        conn.close()


def test_h27_level0_assertions_see_non_iso_rows_quality_stock_and_split_orders() -> None:
    conn = _build_audit_db()
    try:
        # An inventory difference with no blind count and an order with no baseline, both dated dd.mm.yyyy.
        conn.execute("INSERT INTO gl_inventory_adjustments VALUES ('DOC-DDMM', '701', '15.11.2026', 'FIN-01')")
        conn.execute("INSERT INTO site_scrap_telemetry VALUES ('TX-D', 'DOC-DDMM', 1, 0.01)")
        conn.execute("INSERT INTO po_items VALUES ('PO-DDMM', 'SKU-SIN-BASE', 'DC-1', 99999.0, '15.11.2026')")
        # Write-offs and differences out of quality or blocked stock, with no telemetry.
        for movement in ("553", "555", "707"):
            row = (f"DOC-{movement}", movement)
            conn.execute("INSERT INTO gl_inventory_adjustments VALUES (?, ?, '2026-11-12', 'FIN-01')", row)
        # Ten orders of 89 days of coverage each for the same SKU and site.
        conn.execute("INSERT INTO demand_baselines VALUES ('SKU-S', 'DC-1', 1.0)")
        split = [f"PO-FRACC-{i}" for i in range(10)]
        for po in split:
            conn.execute("INSERT INTO po_items VALUES (?, 'SKU-S', 'DC-1', 89.0, '2026-11-12')", (po,))

        assert _flagged(run_fail_closed_sql_audit(conn, GO_LIVE)) == {
            "A1": ["DOC-553", "DOC-555", "DOC-707"],
            "A2": ["DOC-707", "DOC-DDMM"],
            "A3": ["PO-DDMM", *split],
        }
        for po in split[:9]:  # with nine approved, what is left is one order of 89 days
            conn.execute("INSERT INTO cfo_approvals VALUES (?, 'SKU-S', 1)", (po,))
        assert _flagged(run_fail_closed_sql_audit(conn, GO_LIVE))["A3"] == ["PO-DDMM"]

        # Several telemetry rows for one document: a bad one taints it, and it is reported once.
        conn.execute("INSERT INTO gl_inventory_adjustments VALUES ('DOC-MIX', '551', '2026-11-12', 'FIN-01')")
        conn.execute("INSERT INTO site_scrap_telemetry VALUES ('TX-M1', 'DOC-MIX', 1, 0.01)")
        conn.execute("INSERT INTO site_scrap_telemetry VALUES ('TX-M2', 'DOC-MIX', 0, 0.01)")
        conn.execute("INSERT INTO gl_inventory_adjustments VALUES ('DOC-LIGHT', '551', '2026-11-12', 'FIN-01')")
        conn.execute("INSERT INTO site_scrap_telemetry VALUES ('TX-L', 'DOC-LIGHT', 1, -0.5)")  # half the weight
        raised = [row[0] for row in run_fail_closed_sql_audit(conn, GO_LIVE)["ASSERTION_1_SCRAP_PROOF_FAIL_CLOSED"]]
        assert raised.count("DOC-MIX") == 1 and "DOC-LIGHT" in raised

        # Two orders of 60 days, 38 days apart: separate in a 30-day window, split orders in a 60-day one.
        conn.execute("INSERT INTO demand_baselines VALUES ('SKU-W', 'DC-1', 1.0)")
        conn.execute("INSERT INTO po_items VALUES ('PO-W1', 'SKU-W', 'DC-1', 60.0, '2026-11-12')")
        conn.execute("INSERT INTO po_items VALUES ('PO-W2', 'SKU-W', 'DC-1', 60.0, '2026-12-20')")
        assert "PO-W2" not in _flagged(run_fail_closed_sql_audit(conn, GO_LIVE))["A3"]
        assert "PO-W2" in _flagged(run_fail_closed_sql_audit(conn, GO_LIVE, aggregate_window_days=60))["A3"]
    finally:
        conn.close()


def test_h27_the_audit_runs_on_the_tables_the_system_really_writes(s: Stack) -> None:
    sub, site, conn = s["sub"], s["site"], s["conn"]

    def audit() -> dict[str, list[str]]:
        result = run_control_plane_sql_audit(conn, site.connection, GO_LIVE)
        return {name: [str(row[0]) for row in rows] for name, rows in result.items() if rows}

    # The governed path end to end: a draft PO cleared by the queue, a blind-counted receipt, a signed bill.
    ordered_po(s, "PO-H27", (("SKU-1", "100", 1000),))
    assert site_receive(s, "PO-H27", "DEL-H27", "40").delivery_state == "READY_FOR_SERVER_105"
    post_bill(s, sub.stage_three_way_match(invoice_proposal("PO-H27", "INV-H27", "40")), T0 + timedelta(hours=1))
    assert audit() == {}
    assert len(run_control_plane_sql_audit(conn, site.connection, GO_LIVE)) == 7
    with pytest.raises(ValueError, match="go_live_date"):
        run_control_plane_sql_audit(conn, site.connection, "20261101")

    # Stock moved by hand: blocked, released and scrapped with no site envelope behind any of it.
    for code, qty in (("103", "20"), ("105", "10"), ("555", "5")):
        sub.record_movement(
            event_id=f"HAND-{code}",
            po_number="PO-H27",
            delivery_id="DEL-HAND",
            sku="SKU-1",
            uom_code="EA",
            movement_code=code,
            qty_decimal=qty,
            ts_utc=T0,
        )
    open_po(s, "PO-BYPASS", (("SKU-1", "10", 1000),))  # a PO opened with no command behind it
    # A counter who also scraps the difference: 30 expected, 10 scrapped and 20 counted by the same badge.
    challenge = issue_challenge(s, "CH-SOD", "DEL-SOD", "PO-H27", "30")
    later = T0 + timedelta(hours=2)
    walk_to_blocked_103(site, delivery_id="DEL-SOD", po_number="PO-H27", t_start=later, prefix="SOD")
    scrap = ScrapPayload(
        sku="SKU-1",
        uom_code="EA",
        units_decimal="10",
        scale_measured_grams=5_000,
        operator_badge_id="OP-001",
        reason_code="DAMAGED_IN_TRANSIT",
        photo_sha256="c" * 64,
    )
    scrapped_at = later + timedelta(minutes=10)
    site.ingest_event(
        device_event("SOD-SCR", "DEL-SOD", "PO-H27", SiteEventType.SCRAP, scrapped_at, scrap), now_utc=scrapped_at
    )
    _count_event(s, "SOD-CNT", "DEL-SOD", "PO-H27", challenge, [("SKU-1", "20")], later + timedelta(minutes=11))
    assert site.drain_outbox(sub, now_utc=later + timedelta(minutes=12))[-1].delivery_state == "READY_FOR_SERVER_105"

    assert audit() == {
        "CONTROL_1_REMOVAL_WITHOUT_SITE_PROOF": ["HAND-555"],
        "CONTROL_2_RELEASE_WITHOUT_BLIND_COUNT": ["HAND-105", "DC-01:SOD-CNT:L0:105:SKU-1"],
        "CONTROL_3_DOCUMENT_WITHOUT_AUTHORIZED_COMMAND": ["PO-BYPASS"],
    }
    reasons = run_control_plane_sql_audit(conn, site.connection, GO_LIVE)["CONTROL_2_RELEASE_WITHOUT_BLIND_COUNT"]
    assert [row[-1].split(":")[0] for row in reasons] == ["NO_SITE_PROOF", "SOD_VIOLATION"]

    # The site's outbox and the server's log must hold the same envelopes.
    unsent = device_event("X-001", "DEL-X", "PO-H27", GATE, later)
    site.ingest_event(unsent, now_utc=later)
    site.connection.execute("UPDATE site_outbox SET synced = 1 WHERE event_id = 'X-001'")  # acknowledged by nobody
    site.connection.execute("UPDATE site_outbox SET event_hash = ? WHERE seq_no = 2", ("f" * 64,))
    site.connection.execute("DELETE FROM site_outbox WHERE seq_no = 1")
    mismatches = run_control_plane_sql_audit(conn, site.connection, GO_LIVE)["SITE_2_OUTBOX_SERVER_MISMATCH"]
    assert [(seq_no, reason.split(":")[0]) for _, seq_no, reason in mismatches] == [
        (2, "CHAIN_DIVERGED"),
        (12, "PHANTOM_ACK"),
        (1, "UNKNOWN_ORIGIN"),
    ]


def test_h27_site_audit_checks_every_overflow_admission_against_its_permit(tmp_path: Path) -> None:
    s = make_stack(tmp_path, quarantine_capacity=1)
    try:
        site, conn = s["site"], s["conn"]
        walk_to_blocked_103(site, delivery_id="DEL-1", po_number="PO-1", t_start=T0, prefix="A")
        when = T0 + timedelta(minutes=14)
        permit = sign_break_glass(
            supervisor_keypair=s["sup"],
            site_id="DC-01",
            delivery_id="DEL-2",
            cost_center="CC-X",
            reason_code="COLD_CHAIN",
            quarantine_load_at_trigger=1,
            quarantine_capacity=1,
            issued_at_utc=when,
        )
        walk_to_blocked_103(
            site,
            delivery_id="DEL-2",
            po_number="PO-2",
            t_start=T0 + timedelta(minutes=10),
            prefix="B",
            break_glass=permit,
        )
        overflow = lambda: run_control_plane_sql_audit(conn, site.connection, GO_LIVE)["SITE_1_OVERFLOW_WITHOUT_PERMIT"]  # noqa: E731
        assert overflow() == []  # admitted over capacity, with a signed and spent permit, charged to a cost center
        site.connection.execute("DELETE FROM used_break_glass_nonces")
        assert [row[-1].split(":")[0] for row in overflow()] == ["NONCE_NOT_SPENT"]
        site.connection.execute("UPDATE overflow_log SET signature_ed25519 = ''")
        assert [row[-1].split(":")[0] for row in overflow()] == ["NO_SIGNATURE"]
    finally:
        close_stack(s)


# -- The 14 control probes of section 5 (poc_08): what resisted must keep resisting -------------------------
#    N1 (1 probe), N2 (1), N3 (5), N4 (2), N5 (1), N6 (4).


def _wb_code(action) -> str:
    with pytest.raises(WritebackExecutionError) as exc:
        action()
    return exc.value.code


def _gov_code(action) -> str:
    with pytest.raises(GovernanceError) as exc:
        action()
    return exc.value.code


def _resealed(command: SignedLedgerCommand) -> SignedLedgerCommand:
    """What an attacker holding the queue's clearance key could do: seal an edited command again."""
    seal = compute_domain_hmac(CLEARANCE_KEY, DOMAIN_QUEUE_CLEARANCE, queue_clearance_body(command))
    return command.model_copy(update={"queue_clearance_mac": seal})


def test_n1_a_break_glass_signature_is_not_a_ledger_approval(s: Stack) -> None:
    queue, cfo = s["queue"], s["cfo"]
    receive(s, "PO-N1", 10)
    staged = s["sub"].stage_three_way_match(invoice_proposal("PO-N1", "INV-N1", "10"))
    _, record_id, _ = queue.submit(staged, now_utc=T0)
    queue.open_for_review(record_id, cfo.principal_id, now_utc=T0)
    t_sign = T0 + timedelta(seconds=6)
    proof = sign_human_approval(
        approver_keypair=cfo,
        staged=staged,
        charter_hash_sha256=s["charter"].charter_hash(),
        reason_code="REVISADO",
        issued_at_utc=t_sign,
        ttl_seconds=120.0,
    )
    permit = sign_break_glass(
        supervisor_keypair=cfo,
        site_id="DC-01",
        delivery_id="DEL-X",
        cost_center="CC-X",
        reason_code="REVISADO",
        quarantine_load_at_trigger=1,
        quarantine_capacity=1,
        issued_at_utc=t_sign,
    )
    # The audit's original probe: a break-glass-shaped body signed under the approval tag, as both once shared it.
    old_body = {
        "delivery_id": "X",
        "supervisor_id": cfo.principal_id,
        "cost_center": "CC",
        "reason_code": "REVISADO",
        "quarantine_capacity": 1,
    }
    for signature in (permit.supervisor_signature_ed25519, cfo.sign(DOMAIN_APPROVAL, old_body)):
        grafted = proof.model_copy(update={"signature_ed25519": signature})
        approving = lambda p=grafted: queue.approve_and_build_command(  # noqa: E731
            record_id, auth_proof=p, confirmed_exposure_minor=staged.computed_exposure_minor, now_utc=t_sign
        )
        assert _gov_code(approving) == "ED25519_SIGNATURE_INVALID"


def test_n2_n3_an_approval_cannot_be_moved_to_another_bill_nor_stretched(s: Stack) -> None:
    sub, wb = s["sub"], s["wb"]
    for po in ("PO-N2A", "PO-N2B", "PO-N3"):
        receive(s, po, 10)

    def approved(po: str, doc: str, seconds: int) -> tuple[SignedLedgerCommand, object]:
        staged = sub.stage_three_way_match(invoice_proposal(po, doc, "10"))
        _, command, t_sign, _ = approve(s, staged, T0 + timedelta(seconds=seconds))
        return command, t_sign

    # N2: the approval of bill A pasted into the command of bill B.
    command_a, _ = approved("PO-N2A", "INV-N2A", 0)
    command_b, t_b = approved("PO-N2B", "INV-N2B", 10)
    crossed = command_b.model_copy(update={"authorization": command_a.authorization})
    assert _wb_code(lambda: wb.execute(crossed, now_utc=t_b)) == "QUEUE_CLEARANCE_INVALID"  # the queue's seal, first
    assert (
        _wb_code(lambda: wb.execute(_resealed(crossed), now_utc=t_b)) == "APPROVER_ED25519_INVALID"
    )  # as in 2026-11-18

    # N3: approve X, apply Y.
    command, t_sign = approved("PO-N3", "INV-N3", 20)
    inflated = (CommandLine(sku="SKU-1", uom_code="EA", qty_decimal="9999", unit_price_minor=1000),)
    changes = (
        {"lines": inflated},
        {"computed_exposure_minor": 1},
        {"po_number": "PO-OTRA"},
        {"supplier_tax_id": SUPPLIER_B},
    )
    for change in changes:
        altered = command.model_copy(update=change)
        assert _wb_code(lambda c=altered: wb.execute(c, now_utc=t_sign)) == "CONTENT_HASH_MISMATCH"
    rekeyed = command.model_copy(update={"idempotency_key": "otra-clave"})
    assert _wb_code(lambda: wb.execute(rekeyed, now_utc=t_sign)) == "QUEUE_CLEARANCE_INVALID"
    assert _wb_code(lambda: wb.execute(_resealed(rekeyed), now_utc=t_sign)) == "APPROVER_ED25519_INVALID"
    assert s["erp"].count_documents() == 0


def test_n4_a_second_worker_cannot_take_a_bill_that_is_in_flight(s: Stack) -> None:
    receive(s, "PO-N4", 10)
    staged = s["sub"].stage_three_way_match(invoice_proposal("PO-N4", "INV-N4", "10"))
    _, command, t_sign, _ = approve(s, staged, T0)
    s["audit"].claim(command.idempotency_key, now_epoch=t_sign.timestamp(), stale_after_seconds=300.0)  # worker 1
    assert _wb_code(lambda: s["wb"].execute(command, now_utc=t_sign)) == "CONCURRENT_IN_FLIGHT_CLAIM"
    stolen_at = t_sign + timedelta(seconds=301)
    assert _wb_code(lambda: s["wb"].execute(command, now_utc=stolen_at)) == "APPROVAL_EXPIRED"
    assert s["erp"].count_documents() == 0 and s["sub"].bill_status(command.idempotency_key) is None


def test_n5_a_spent_signature_cannot_approve_the_item_once_it_is_reopened(s: Stack) -> None:
    queue, wb, erp = s["queue"], s["wb"], s["erp"]
    receive(s, "PO-N5", 10)
    staged = s["sub"].stage_three_way_match(invoice_proposal("PO-N5", "INV-N5", "10"))
    record_id, command, t_sign, _ = approve(s, staged, T0)
    erp.stall_before_commit_once = True
    with pytest.raises(SimulatedTimeoutInFlight):
        wb.execute(command, now_utc=t_sign)  # the worker dies mid-write; the ERP never got the bill
    later = t_sign + timedelta(seconds=61)
    assert wb.recover_stale_applying(erp.find_by_origin, now_utc=later) == {**NOTHING_RECOVERED, "reopened_pending": 1}
    queue.open_for_review(record_id, s["cfo"].principal_id, now_utc=later)
    again = lambda: queue.approve_and_build_command(  # noqa: E731
        record_id,
        auth_proof=command.authorization,
        confirmed_exposure_minor=staged.computed_exposure_minor,
        now_utc=later + timedelta(seconds=6),
    )
    assert _gov_code(again) == "NONCE_REPLAY_DETECTED"


def test_n6_a_device_envelope_altered_without_the_key_is_refused(s: Stack) -> None:
    signed = device_event("EV-N6", "DEL-N6", "PO-N6", GATE, T0 - timedelta(days=20))
    changes = ({"offline_buffered": True}, {"max_age_seconds": 86_400}, {"seq_no": 7}, {"event_ts_utc": T0})
    for change in changes:
        altered = signed.model_copy(update=change)
        assert _site_code(lambda e=altered: s["site"].ingest_event(e, now_utc=T0)) == "HMAC_VERIFICATION_FAILED"
    assert s["site"].pending_outbox() == []
