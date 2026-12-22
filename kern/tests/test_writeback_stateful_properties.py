"""Hypothesis stateful property tests for Kern writeback CAS, rollback, clock, and fencing."""
from __future__ import annotations

import os
from collections import OrderedDict
from tempfile import TemporaryDirectory

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule

from nosilo_core import writeback
from nosilo_core.writeback_store import SqliteAuditLedger


class WritebackStateMachine(RuleBasedStateMachine):
    """Models concurrent proposers, clock advances, CAS conflicts, conditional rollbacks, and leases."""

    def __init__(self) -> None:
        super().__init__()
        os.environ["LINCHPIN_ALLOW_UNSIGNED_APPROVALS"] = "1"
        self._tmpdir = TemporaryDirectory()
        self._ledger = SqliteAuditLedger(f"{self._tmpdir.name}/wb.sqlite3")
        self._store = writeback.InMemoryStore({"SKU-1": {"price": 100}}, ledger=self._ledger)
        self._model_val: int = 100
        self._now: float = 1000.0
        self._key_seq: int = 0
        self._nonce_seq: int = 0
        self._staged: OrderedDict[str, tuple[writeback.Changeset, int, writeback.Approval]] = OrderedDict()
        self._applied_hist: dict[str, tuple[int, int]] = {}  # key -> (before_val, after_val)
        self._used_nonces: set[str] = set()

    def teardown(self) -> None:
        self._ledger.close()
        self._tmpdir.cleanup()

    @initialize()
    def seed(self) -> None:
        self._now = 1000.0

    @rule(new_val=st.integers(min_value=1, max_value=500), sign_ttl=st.sampled_from([60.0, 120.0]))
    def stage_and_sign(self, new_val: int, sign_ttl: float) -> None:
        self._key_seq += 1
        self._nonce_seq += 1
        key = f"k-{self._key_seq}"
        cs = writeback.stage(
            self._store,
            "erp",
            {"SKU-1": {"price": new_val}},
            risk_tier=writeback.TIER_IRREVERSIBLE,
            idempotency_key=key,
        )
        appr = writeback.approve(cs, "alice", now=self._now, ttl_seconds=sign_ttl, nonce=f"n-{self._nonce_seq}")
        assert isinstance(cs.changes[0].before, int)
        self._staged[key] = (cs, cs.changes[0].before, appr)
        if len(self._staged) > 12:
            self._staged.popitem(last=False)

    @rule(delta=st.floats(min_value=1.0, max_value=200.0))
    def advance_clock(self, delta: float) -> None:
        self._now += delta

    @precondition(lambda self: len(self._staged) > 0)
    @rule(idx=st.integers(min_value=0, max_value=11))
    def try_apply(self, idx: int) -> None:
        keys = list(self._staged)
        key = keys[idx % len(keys)]
        cs, staged_before, appr = self._staged[key]
        already_applied = key in self._store.applied_keys()
        expired = not appr.is_valid_at(self._now)
        replayed = appr.nonce in self._used_nonces and not already_applied

        if expired:
            try:
                writeback.apply(self._store, cs, approval=appr, now=self._now)
            except writeback.WritebackRefused:
                return
            raise AssertionError("expired approval must never apply")

        if replayed:
            try:
                writeback.apply(self._store, cs, approval=appr, now=self._now)
            except writeback.NonceReplayDetected:
                return
            raise AssertionError("replayed nonce must raise NonceReplayDetected")

        if already_applied:
            res = writeback.apply(self._store, cs, approval=appr, now=self._now)
            assert res.idempotent_skip is True and res.applied is False
            return

        if staged_before != self._model_val:
            try:
                writeback.apply(self._store, cs, approval=appr, now=self._now)
            except writeback.StaleChangeset:
                assert self._store.read("SKU-1")["price"] == self._model_val
                return
            raise AssertionError("stale changeset must raise StaleChangeset")

        res = writeback.apply(self._store, cs, approval=appr, now=self._now)
        assert res.applied is True
        after_val = int(cs.changes[0].after)  # type: ignore[arg-type]
        self._model_val = after_val
        self._applied_hist[key] = (staged_before, after_val)
        self._used_nonces.add(appr.nonce)

    @precondition(lambda self: len(self._applied_hist) > 0)
    @rule(idx=st.integers(min_value=0, max_value=11), force=st.booleans())
    def try_rollback(self, idx: int, force: bool) -> None:
        keys = list(self._applied_hist)
        key = keys[idx % len(keys)]
        before_val, after_val = self._applied_hist[key]
        if not force and after_val != self._model_val:
            try:
                self._store.rollback(key, force=False)
            except writeback.RollbackConflict:
                assert self._store.read("SKU-1")["price"] == self._model_val
                return
            raise AssertionError("conditional rollback must fail when a newer write landed")
        self._store.rollback(key, force=force)
        self._model_val = before_val
        del self._applied_hist[key]

    @invariant()
    def model_matches_and_journal_valid(self) -> None:
        assert self._store.read("SKU-1")["price"] == self._model_val
        assert self._ledger.verify_chain() == []


TestWritebackStateMachine = WritebackStateMachine.TestCase
TestWritebackStateMachine.settings = settings(max_examples=1000, stateful_step_count=15, deadline=None)
