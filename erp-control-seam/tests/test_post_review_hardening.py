"""What two independent reviews found after the 27 audit findings were closed, each with its test.

A security review and a code review read the hardened code cold. These are the holes they
reproduced: none was in the audit report, all are closed here.
"""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from erp_control_seam.autonomy import AutonomyController, exception_pressure, sign_promotion
from erp_control_seam.charter import TIER_T2, GovernanceError
from erp_control_seam.crypto import PublicKeyRegistry
from erp_control_seam.erp_bridge import PersistentAuditLedger, WritebackExecutionError
from erp_control_seam.erp_double import SimulatedExternalERP
from erp_control_seam.site_edge import SiteGuardrailError
from erp_control_seam.sql_audit import run_control_plane_sql_audit, run_fail_closed_sql_audit
from erp_control_seam.subledger import OperationalSubledger, SubledgerInvariantError
from erp_control_seam.wire import LedgerOperation

from stack import (
    CHAL_KEY,
    SITE_KEY,
    SUPPLIER_A,
    T0,
    Stack,
    approve,
    close_stack,
    invoice_proposal,
    issue_challenge,
    make_catalog,
    make_site,
    make_stack,
    open_po,
    ordered_po,
    post_bill,
    receive,
    site_receive,
)
from test_sql_assertions_fail_closed import _build_audit_db

DRAFT = LedgerOperation.CREATE_DRAFT_PO
GO_LIVE = "2026-11-01"


@pytest.fixture()
def s(tmp_path: Path):
    stack = make_stack(tmp_path)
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


def test_an_unattended_clearance_cannot_be_given_a_new_window(s: Stack) -> None:
    """An unattended clearance has no signature of its own: the queue's seal must also cover its 60 seconds."""
    wb, erp = s["wb"], s["erp"]
    command = _unattended_draft(s, "PO-R1")
    a_day_later = T0 + timedelta(days=1)
    assert _code(WritebackExecutionError, lambda: wb.execute(command, now_utc=a_day_later)) == "APPROVAL_EXPIRED"

    auth = command.authorization
    fresh = auth.model_copy(
        update={"issued_at_utc": a_day_later, "expires_at_utc": a_day_later + timedelta(seconds=60)}
    )
    revived = command.model_copy(update={"authorization": fresh})
    reworded = command.model_copy(update={"authorization": auth.model_copy(update={"reason_code": "OTRA_RAZON"})})
    assert _code(WritebackExecutionError, lambda: wb.execute(revived, now_utc=a_day_later)) == "QUEUE_CLEARANCE_INVALID"
    assert _code(WritebackExecutionError, lambda: wb.execute(reworded, now_utc=T0)) == "QUEUE_CLEARANCE_INVALID"
    assert erp.count_documents() == 0
    assert wb.execute(command, now_utc=T0 + timedelta(seconds=30)).applied  # untouched and inside its minute


@pytest.mark.parametrize("brake", ["pause_t1", "force_degrade_all"])
def test_an_unattended_clearance_is_void_once_t1_is_off(brake: str) -> None:
    """Cleared a moment before the breaker opened, still inside its 60 seconds: it must not run."""
    s = make_stack(None)
    try:
        command = _unattended_draft(s, "PO-R1B")
        getattr(s["ctrl"], brake)("B=0.95>=0.80", T0 + timedelta(seconds=5))
        ten_seconds_in = T0 + timedelta(seconds=10)
        assert (
            _code(WritebackExecutionError, lambda: s["wb"].execute(command, now_utc=ten_seconds_in))
            == "T1_NOT_IN_FORCE"
        )
        assert s["erp"].count_documents() == 0 and s["sub"].get_po_status("PO-R1B") == "DRAFT"
        assert s["queue"].get_status(command.queue_record_id) == "CLEARED"  # nothing was claimed or half-written
    finally:
        close_stack(s)


def test_the_same_invoice_number_is_not_paid_twice(s: Stack) -> None:
    sub, wb, erp = s["sub"], s["wb"], s["erp"]
    receive(s, "PO-R2", 100)
    first = sub.stage_three_way_match(invoice_proposal("PO-R2", "INV-9", "40", price=1000))
    reread = sub.stage_three_way_match(invoice_proposal("PO-R2", "INV-9", "40", price=1010))  # same paper, 1 % off
    assert first.idempotency_key != reread.idempotency_key  # to the queue they are two different documents

    post_bill(s, first, T0)
    _, twin, t_sign, _ = approve(s, reread, T0 + timedelta(minutes=5))  # a human approves the second reading too
    assert _code(SubledgerInvariantError, lambda: wb.execute(twin, now_utc=t_sign)) == "DUPLICATE_INVOICE_NUMBER"
    third_reading = invoice_proposal("PO-R2", "INV-9", "40", price=990)
    assert (
        _code(SubledgerInvariantError, lambda: sub.stage_three_way_match(third_reading)) == "DUPLICATE_INVOICE_NUMBER"
    )

    another = sub.stage_three_way_match(invoice_proposal("PO-R2", "INV-10", "40"))  # a new number is a new invoice
    assert post_bill(s, another, T0 + timedelta(minutes=10))[0].applied
    assert erp.count_documents() == 2


def test_go_live_date_must_be_a_real_day_written_in_ascii(s: Stack) -> None:
    dump = _build_audit_db()
    try:
        for not_a_day in ("٢٠٢٦-١١-٠١", "9999-99-99", "2026-13-45", "2026-02-30"):
            with pytest.raises(ValueError, match="go_live_date"):
                run_fail_closed_sql_audit(dump, not_a_day)
            with pytest.raises(ValueError, match="go_live_date"):
                run_control_plane_sql_audit(s["conn"], s["site"].connection, not_a_day)

        # The reason says what was found, also when it is the poster who is missing.
        for doc, poster, counter in (("DOC-SIN-AUTOR", None, "OP-42"), ("DOC-MISMO", "OP-42", "OP-42")):
            dump.execute("INSERT INTO gl_inventory_adjustments VALUES (?, '701', '2026-11-12', ?)", (doc, poster))
            dump.execute("INSERT INTO site_scrap_telemetry VALUES (?, ?, 1, 0.01)", (f"TX-{doc}", doc))
            dump.execute("INSERT INTO site_blind_counts VALUES (?, 'hash', ?, 0)", (doc, counter))
        reasons = {
            row[0]: row[-1]
            for row in run_fail_closed_sql_audit(dump, GO_LIVE)["ASSERTION_2_BLIND_COUNT_SOD_FAIL_CLOSED"]
        }
        assert reasons["DOC-SIN-AUTOR"].startswith("SOD_UNKNOWN: NULL posting user")
        assert reasons["DOC-MISMO"].startswith("SOD_VIOLATION: Poster is also the counter")
    finally:
        dump.close()


def test_the_breaker_reads_senseless_numbers_as_overload(s: Stack) -> None:
    nan, inf = float("nan"), float("inf")
    senseless = [
        (50.0, nan, 0.5, 2.0),
        (50.0, 0.1, -5.0, 2.0),
        (50.0, 0.1, 0.5, inf),
        (-1.0, 0.1, 0.5, 2.0),
        (50.0, 1.5, 0.5, 2.0),
    ]
    assert [exception_pressure(*numbers) for numbers in senseless] == [inf] * len(senseless)

    ctrl, cfo, charter = s["ctrl"], s["cfo"], s["charter"]
    calm = {
        "lam_per_shift": 40.0,
        "p_e_physical": 0.05,
        "p_e_agent": 0.05,
        "h_hours_per_exception": 0.5,
        "n_staff": 2.0,
    }
    assert ctrl.evaluate_pressure(**calm, now_utc=T0).regime == "NORMAL"
    for bad in ({"p_e_physical": nan}, {"n_staff": inf}, {"h_hours_per_exception": -1.0}, {"shift_hours": 0.0}):
        snapshot = ctrl.evaluate_pressure(**{**calm, **bad}, now_utc=T0)
        assert (snapshot.regime, snapshot.t1_paused, snapshot.llm_allowed) == ("CIRCUIT_BREAKER", True, False)

    later = T0 + timedelta(hours=2)
    for claimed in (nan, -0.1, 0.5):
        proof = sign_promotion(
            executive_keypair=cfo, charter=charter, operations=[DRAFT], reason_code="CALMA", issued_at_utc=later
        )
        rearm = lambda p=proof, b=claimed: ctrl.rearm_and_promote(  # noqa: E731
            proof=p, charter=charter, executive_keys=s["exec_keys"], b_pressure=b, gl_drift_minor=0, now_utc=later
        )
        assert _code(GovernanceError, rearm) == "REARM_PRESSURE_TOO_HIGH"
    assert ctrl.t1_paused


def test_cancelling_a_po_leaves_no_window_for_a_receipt(s: Stack) -> None:
    sub, wb, erp, conn = s["sub"], s["wb"], s["erp"], s["conn"]
    outcome = ordered_po(s, "PO-R5", (("SKU-1", "10", 1000),))
    key = conn.execute("SELECT idempotency_key FROM audit_entries WHERE po_number = 'PO-R5'").fetchone()[0]

    # The cancellation takes the PO before the ledger is asked: nothing can land on it in between.
    sub.begin_cancel_po("PO-R5")
    assert sub.get_po_status("PO-R5") == "CANCELLING"
    challenge = lambda: issue_challenge(s, "CH-R5", "DEL-R5", "PO-R5", "5")  # noqa: E731
    receipt = lambda: sub.record_movement(  # noqa: E731
        event_id="R5-103",
        po_number="PO-R5",
        delivery_id="DEL-R5",
        sku="SKU-1",
        uom_code="EA",
        movement_code="103",
        qty_decimal="5",
        ts_utc=T0,
    )
    assert _code(SubledgerInvariantError, challenge) == "PO_NOT_OPEN"
    assert _code(SubledgerInvariantError, receipt) == "PO_NOT_OPEN"

    def ledger_refuses(_external_id: str) -> None:
        raise WritebackExecutionError("CANNOT_UNLINK_POSTED", "simulated refusal")

    real_unlink, erp.unlink_draft = erp.unlink_draft, ledger_refuses
    try:
        refused = _code(WritebackExecutionError, lambda: wb.rollback_draft(key, reason="DUPLICADA", now_utc=T0))
    finally:
        erp.unlink_draft = real_unlink
    assert refused == "CANNOT_UNLINK_POSTED" and sub.get_po_status("PO-R5") == "OPEN"  # refused for certain: live again

    assert wb.rollback_draft(key, reason="DUPLICADA", now_utc=T0) == outcome.external_id
    assert sub.get_po_status("PO-R5") == "CANCELLED"
    open_po(s, "PO-R5B", (("SKU-1", "10", 1000),))
    assert _code(SubledgerInvariantError, lambda: sub.cancel_po("PO-R5B")) == "PO_NOT_CANCELLING"


def test_site_audit_does_not_go_quiet_when_the_site_evidence_is_gone(s: Stack) -> None:
    site, conn = s["site"], s["conn"]
    ordered_po(s, "PO-R6", (("SKU-1", "10", 1000),))
    site_receive(s, "PO-R6", "DEL-R6", "10")

    def mismatches(site_conn: sqlite3.Connection) -> list[str]:
        found = run_control_plane_sql_audit(conn, site_conn, GO_LIVE)["SITE_2_OUTBOX_SERVER_MISMATCH"]
        return [reason.split(":")[0] for _, _, reason in found]

    assert mismatches(site.connection) == []
    site.connection.execute("DELETE FROM site_outbox")  # the whole outbox is wiped
    assert mismatches(site.connection) == ["UNKNOWN_ORIGIN"] * 5  # every envelope the server holds lost its origin
    with pytest.raises(ValueError, match="not a site node database"):
        mismatches(s["erp"].connection)

    # A site database belongs to one site; a node of another site refuses to open it and lets go of the file.
    other_site = lambda: make_site(s["dir"] / "site.sqlite3", site_id="DC-OTRO", supervisor_keys=PublicKeyRegistry())  # noqa: E731
    assert _code(SiteGuardrailError, other_site) == "SITE_DATABASE_MISMATCH"


def test_a_constructor_that_fails_leaves_no_file_locked(tmp_path: Path) -> None:
    garbage = tmp_path / "not_a_database.sqlite3"
    garbage.write_bytes(b"this is not an sqlite file " * 64)
    builders = [
        lambda: OperationalSubledger(
            garbage, catalog=make_catalog(), site_gateway_key=SITE_KEY, challenge_secret=CHAL_KEY
        ),
        lambda: PersistentAuditLedger(garbage),
        lambda: SimulatedExternalERP(garbage),
        lambda: AutonomyController(garbage),
        lambda: make_site(garbage, supervisor_keys=PublicKeyRegistry()),
    ]
    for build in builders:
        with pytest.raises(sqlite3.DatabaseError):
            build()
    garbage.unlink()  # on Windows this fails while any handle to the file is still open
    assert not garbage.exists()

    # A draft degraded while T1 is off still needs a human: the tier is what the controller persisted.
    plane = make_stack(tmp_path)
    try:
        plane["ctrl"].force_degrade_all("GL_DRIFT=1", T0)
        staged = plane["sub"].stage_draft_po_command(
            po_number="PO-R8", supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", "1", 1000)]
        )
        assert plane["queue"].submit(staged, now_utc=T0)[0] == "QUEUED"
        assert plane["ctrl"].get_tier(DRAFT) == TIER_T2 and plane["sub"].line_balances("PO-R8", "SKU-1")[
            "103_net"
        ] == Decimal("0")
    finally:
        close_stack(plane)
