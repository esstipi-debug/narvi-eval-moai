"""Real multi-process SQLite WAL contention and fault-injection tests for Kern's control plane."""
from __future__ import annotations

import json
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from nosilo_core import writeback
from nosilo_core.access import PRINCIPAL_HUMAN, Principal
from nosilo_core.approver_keys import encode_public_key
from nosilo_core.writeback_store import CLAIM_STALE_SECONDS, SqliteAuditLedger
from scm_agent.autonomy import (
    STATUS_APPLYING,
    STATUS_PENDING,
    TIER_T2,
    AutonomyLedger,
    approve_pending_writeback,
    enforce_writeback_tier,
    open_pending_writeback,
)


def _worker_apply_same_key(args: tuple[str, str, Any]) -> tuple[bool, bool, str | None]:
    db_path, secret, barrier = args
    os.environ["LINCHPIN_APPROVAL_SECRET"] = secret
    os.environ["LINCHPIN_APPROVAL_SCHEME"] = "hmac"
    ledger = SqliteAuditLedger(db_path)
    try:
        store = writeback.InMemoryStore({"SKU-1": {"price": 100}}, ledger=ledger)
        cs = writeback.stage(
            store,
            "erp",
            {"SKU-1": {"price": 120}},
            risk_tier=writeback.TIER_IRREVERSIBLE,
            idempotency_key="mp-race-key",
        )
        appr = writeback.approve(cs, "alice", now=100.0, nonce="mp-shared-nonce-1")
        barrier.wait(timeout=15)
        res = writeback.apply(store, cs, approval=appr, now=100.0)
        return (res.applied, res.idempotent_skip, res.audit_id)
    finally:
        ledger.close()


def _worker_ack_same_record(args: tuple[str, str, str, Any]) -> str:
    db_path, record_id, who, barrier = args
    ledger = AutonomyLedger(db_path)
    try:
        barrier.wait(timeout=15)
        try:
            ledger.acknowledge(record_id, who, now=datetime(2026, 11, 20, 12, 1, tzinfo=timezone.utc))
            return f"OK:{who}"
        except ValueError as exc:
            return f"ERR:{exc}"
    finally:
        ledger.close()


def test_multiprocess_barrier_apply_same_key_only_applies_once(tmp_path: Path) -> None:
    db_path = tmp_path / "mp_apply.sqlite3"
    init_ledger = SqliteAuditLedger(db_path)
    init_ledger.close()

    with multiprocessing.Manager() as mgr:
        barrier = mgr.Barrier(4)
        tasks = [(str(db_path), "mp-secret-123", barrier) for _ in range(4)]
        with ProcessPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(_worker_apply_same_key, tasks))

    applied_count = sum(1 for applied, _skip, _ in results if applied)
    skip_count = sum(1 for _applied, skip, _ in results if skip)
    assert applied_count == 1
    assert skip_count == 3

    verify_ledger = SqliteAuditLedger(db_path)
    try:
        assert verify_ledger.applied_keys() == {"mp-race-key"}
        assert verify_ledger.verify_chain() == []
    finally:
        verify_ledger.close()


def test_multiprocess_barrier_autonomy_acknowledge_allows_only_one_winner(tmp_path: Path) -> None:
    db_path = tmp_path / "mp_ack.sqlite3"
    seed_ledger = AutonomyLedger(db_path)
    try:
        rec = seed_ledger.record(
            tier=TIER_T2,
            status=STATUS_PENDING,
            event_type="stock_below_rop",
            event_id="evt-mp-1",
            summary="approve once",
            now=datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc),
        )
    finally:
        seed_ledger.close()

    with multiprocessing.Manager() as mgr:
        barrier = mgr.Barrier(4)
        tasks = [(str(db_path), rec.id, f"user-{i}", barrier) for i in range(4)]
        with ProcessPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(_worker_ack_same_record, tasks))

    wins = [o for o in outcomes if o.startswith("OK:")]
    losses = [o for o in outcomes if o.startswith("ERR:")]
    assert len(wins) == 1
    assert len(losses) == 3


def test_fault_injection_crash_after_remote_mutation_preserves_lease_and_fences_late_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LINCHPIN_ALLOW_UNSIGNED_APPROVALS", "1")
    db_path = tmp_path / "fault_ambiguous.sqlite3"
    ledger = SqliteAuditLedger(db_path)

    class _CrashAfterRemoteWriteStore(writeback.InMemoryStore):
        def commit(self, changeset, approved_by, *, fencing_token=None, consume_nonce=None):
            self._audit.preflight_commit(
                changeset.idempotency_key,
                fencing_token=fencing_token,
                consume_nonce=consume_nonce,
            )
            self._records.setdefault(changeset.changes[0].entity_id, {})[changeset.changes[0].field] = (
                changeset.changes[0].after
            )
            raise writeback.AmbiguousCommitError("connection dropped after ERP ACK before local record()")

    try:
        store = _CrashAfterRemoteWriteStore({"SKU-1": {"price": 100}}, ledger=ledger)
        cs = writeback.stage(
            store,
            "erp",
            {"SKU-1": {"price": 140}},
            risk_tier=writeback.TIER_IRREVERSIBLE,
            idempotency_key="k-ambig",
        )
        appr = writeback.approve(cs, "alice", now=1000.0)
        with pytest.raises(writeback.AmbiguousCommitError):
            writeback.apply(store, cs, approval=appr, now=1000.0)

        # Claim token must remain held (never auto-released on ambiguous failure).
        held_tok = ledger.claim_token("k-ambig")
        assert held_tok is not None
        assert "k-ambig" not in ledger.applied_keys()
        assert ledger.claim_fenced("k-ambig", now=1010.0) is None

        # After stale window expires, a recovery worker steals with a strictly higher fencing token.
        new_tok = ledger.claim_fenced("k-ambig", now=1000.0 + CLAIM_STALE_SECONDS + 5.0)
        assert new_tok is not None and new_tok > held_tok
        assert store.release_fenced("k-ambig", held_tok) is False
        assert ledger.claim_token("k-ambig") == new_tok
        with pytest.raises(writeback.LeaseRevoked):
            store.commit(cs, "stale-worker", fencing_token=held_tok)

        # Direct SQLite atomic nonce replay check inside record_fenced
        assert ledger.consume_nonce("direct-nonce", expires_at=2000.0, now=1000.0) is True
        entry_direct = writeback.AuditEntry("k-nonce-sql", "erp", "alice", (), applied=())
        tok_sql = ledger.claim_fenced("k-nonce-sql", now=1000.0)
        assert tok_sql is not None
        with pytest.raises(writeback.NonceReplayDetected):
            ledger.record_fenced(entry_direct, tok_sql, nonce="direct-nonce", nonce_expires_at=2000.0)
    finally:
        ledger.close()


def test_fault_injection_queue_ambiguous_commit_keeps_applying_and_clock_jump_blocks_expired_sig(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    priv = Ed25519PrivateKey.generate()
    keys_file = tmp_path / "approvers.json"
    keys_file.write_text(json.dumps({"c.mora": encode_public_key(priv.public_key())}), encoding="utf-8")
    monkeypatch.setenv("LINCHPIN_APPROVAL_SCHEME", "ed25519")
    monkeypatch.setenv("LINCHPIN_APPROVER_KEYS", str(keys_file))

    db_path = tmp_path / "fault_queue.sqlite3"
    aut_ledger = AutonomyLedger(db_path)

    class _AmbigStore(writeback.InMemoryStore):
        def commit(self, changeset, approved_by, *, fencing_token=None, consume_nonce=None):
            raise writeback.AmbiguousCommitError("socket reset after remote write")

    try:
        store = writeback.InMemoryStore({"SKU-1": {"reorder_point": 100}})
        ambig_store = _AmbigStore({"SKU-1": {"reorder_point": 100}})
        cs = writeback.stage(
            store,
            "erp",
            {"SKU-1": {"reorder_point": 150}},
            risk_tier=writeback.TIER_IRREVERSIBLE,
            idempotency_key="k-q-fault",
        )
        enforce_writeback_tier(store, cs, TIER_T2, now=0.0, ledger=aut_ledger)
        (rec,) = aut_ledger.list_pending()

        open_pending_writeback(aut_ledger, rec.id, "c.mora", now=36000.0)
        # Clock jump past 120s Ed25519 signature TTL refuses apply
        expired_sig = writeback.sign_approval(cs, "c.mora", priv, now=36010.0, ttl_seconds=120.0)
        with pytest.raises(writeback.WritebackRefused):
            approve_pending_writeback(
                aut_ledger,
                rec.id,
                store,
                signer=Principal("c.mora", PRINCIPAL_HUMAN),
                now=36131.0,
                approval=expired_sig,
            )

        # Fresh signature + AmbiguousCommitError keeps STATUS_APPLYING (never reopens to pending)
        fresh_sig = writeback.sign_approval(cs, "c.mora", priv, now=36140.0, ttl_seconds=120.0)
        with pytest.raises(writeback.AmbiguousCommitError):
            approve_pending_writeback(
                aut_ledger,
                rec.id,
                ambig_store,
                signer=Principal("c.mora", PRINCIPAL_HUMAN),
                now=36141.0,
                approval=fresh_sig,
            )
        reloaded = aut_ledger.get(rec.id)
        assert reloaded is not None and reloaded.status == STATUS_APPLYING
    finally:
        aut_ledger.close()
