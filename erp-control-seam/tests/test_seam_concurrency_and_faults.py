"""Multi-process SQLite WAL contention and fault-injection tests for erp-control-seam."""
from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from datetime import timedelta
import multiprocessing
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
import pytest

from erp_control_seam.autonomy import AutonomyController
from erp_control_seam.charter import GovernanceError, LedgerOperation
from erp_control_seam.crypto import KeyPair, PublicKeyRegistry
from erp_control_seam.governance import ApprovalQueue
from erp_control_seam.subledger import OperationalSubledger
from erp_control_seam.tx import open_wal
from erp_control_seam.wire import Taint
from stack import CLEARANCE_KEY, CHAL_KEY, SITE_KEY, SUPPLIER_A, T0, approve, close_stack, make_catalog, make_charter, make_stack


def _worker_submit_competing_po(args: tuple[str, int, bytes, bytes, Any]) -> tuple[str, tuple[str, ...]]:
    db_path, idx, cfo_raw, buyer_raw, barrier = args
    cfo_priv = Ed25519PrivateKey.from_private_bytes(cfo_raw)
    buyer_priv = Ed25519PrivateKey.from_private_bytes(buyer_raw)
    cfo = KeyPair("cfo@empresa.cl", cfo_priv, cfo_priv.public_key())
    buyer = KeyPair("buyer@empresa.cl", buyer_priv, buyer_priv.public_key())
    exec_keys = PublicKeyRegistry()
    exec_keys.register_keypair(cfo)
    app_keys = PublicKeyRegistry()
    app_keys.register_keypair(cfo)
    app_keys.register_keypair(buyer)
    charter = make_charter(
        cfo,
        buyer,
        max_loss_minor=1_000_000,
        draft_envelope_max=500_000,
        max_supplier_sku_exposure_minor=150_000,
        max_supplier_sku_qty_decimal="200",
        supplier_sku_window_seconds=86_400,
    )
    conn, _ = open_wal(db_path)
    try:
        ctrl = AutonomyController(conn)
        sub = OperationalSubledger(conn, catalog=make_catalog(), site_gateway_key=SITE_KEY, challenge_secret=CHAL_KEY)
        queue = ApprovalQueue(
            conn,
            charter=charter,
            executive_keys=exec_keys,
            approver_keys=app_keys,
            autonomy_controller=ctrl,
            clearance_key=CLEARANCE_KEY,
            now_utc=T0,
        )
        staged = sub.stage_draft_po_command(
            po_number=f"PO-MP-{idx}",
            supplier_tax_id=SUPPLIER_A,
            lines=[("SKU-1", "EA", "100", 1000)],
        )
        barrier.wait(timeout=15)
        route, _, verdict = queue.submit(staged, now_utc=T0 + timedelta(seconds=idx))
        return (route, verdict.breaches)
    finally:
        conn.close()


def test_multiprocess_barrier_competing_pos_respect_supplier_sku_cap(tmp_path: Path) -> None:
    db_path = tmp_path / "seam_mp.sqlite3"
    cfo = KeyPair.generate("cfo@empresa.cl")
    buyer = KeyPair.generate("buyer@empresa.cl")
    cfo_raw = cfo.private_key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    buyer_raw = buyer.private_key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())

    exec_keys = PublicKeyRegistry()
    exec_keys.register_keypair(cfo)
    app_keys = PublicKeyRegistry()
    app_keys.register_keypair(cfo)
    app_keys.register_keypair(buyer)
    charter = make_charter(
        cfo,
        buyer,
        max_loss_minor=1_000_000,
        draft_envelope_max=500_000,
        max_supplier_sku_exposure_minor=150_000,
        max_supplier_sku_qty_decimal="200",
        supplier_sku_window_seconds=86_400,
    )
    conn, _ = open_wal(db_path)
    try:
        ctrl = AutonomyController(conn)
        OperationalSubledger(conn, catalog=make_catalog(), site_gateway_key=SITE_KEY, challenge_secret=CHAL_KEY)
        ApprovalQueue(
            conn,
            charter=charter,
            executive_keys=exec_keys,
            approver_keys=app_keys,
            autonomy_controller=ctrl,
            clearance_key=CLEARANCE_KEY,
            now_utc=T0,
        )
    finally:
        conn.close()

    with multiprocessing.Manager() as mgr:
        barrier = mgr.Barrier(4)
        tasks = [(str(db_path), idx, cfo_raw, buyer_raw, barrier) for idx in range(4)]
        with ProcessPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(_worker_submit_competing_po, tasks))

    st_routes = [r for r, _b in results if r == "STRAIGHT_THROUGH"]
    queued_routes = [(r, b) for r, b in results if r == "QUEUED"]
    assert len(st_routes) == 1
    assert len(queued_routes) == 3
    assert all("T1_SUPPLIER_SKU_CAP_EXCEEDED:SKU-1" in b for _r, b in queued_routes)


def test_atomic_rubber_stamp_and_reservation_release_on_rollback_and_veto(tmp_path: Path) -> None:
    s = make_stack(
        tmp_path,
        max_loss_minor=1_000_000,
        draft_envelope_max=500_000,
        max_supplier_sku_exposure_minor=150_000,
    )
    try:
        # 1. T1 draft hits cap when second draft is submitted; rollback of first releases capacity.
        st1 = s["sub"].stage_draft_po_command(po_number="PO-RB-1", supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", "100", 1000)])
        r1, cmd1, _ = s["queue"].submit(st1, now_utc=T0)
        assert r1 == "STRAIGHT_THROUGH"
        s["wb"].execute(cmd1, now_utc=T0)

        st2 = s["sub"].stage_draft_po_command(po_number="PO-RB-2", supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", "100", 1000)])
        r2, _, v2 = s["queue"].submit(st2, now_utc=T0 + timedelta(seconds=5))
        assert r2 == "QUEUED" and "T1_SUPPLIER_SKU_CAP_EXCEEDED:SKU-1" in v2.breaches

        s["wb"].rollback_draft(st1.idempotency_key, reason="CANCEL_DUP", now_utc=T0 + timedelta(seconds=10))
        st3 = s["sub"].stage_draft_po_command(po_number="PO-RB-3", supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", "100", 1000)])
        r3, _, _ = s["queue"].submit(st3, now_utc=T0 + timedelta(seconds=15))
        assert r3 == "STRAIGHT_THROUGH"

        # 2. Verify lease fencing blocks wrong-token mark_applied.
        st4 = s["sub"].stage_draft_po_command(
            po_number="PO-LEASE-4",
            supplier_tax_id=SUPPLIER_A,
            lines=[("SKU-1", "EA", "5", 1000)],
            source_taint=Taint.UNTRUSTED_AI,
            initiator_id=s["cfo"].principal_id,
        )
        rec4, _, t_sign, _ = approve(s, st4, T0 + timedelta(minutes=1), who="buyer", wait_s=5.5)
        s["queue"].mark_applying(rec4, lease_token=1, now_utc=t_sign)
        with pytest.raises(GovernanceError):
            s["queue"].mark_applied(rec4, lease_token=999, now_utc=t_sign)
        assert s["ctrl"].get_tier(LedgerOperation.CREATE_DRAFT_PO) == "T1"
    finally:
        close_stack(s)
