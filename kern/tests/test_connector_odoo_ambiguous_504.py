"""TDD tests for HTTP 504 post-commit ambiguity and idempotent draft-PO reconciliation."""

from __future__ import annotations

import xmlrpc.client

import pytest

from nosilo_core import writeback
from nosilo_core.writeback_store import SqliteAuditLedger
from src.connectors.odoo import (
    InMemoryOdoo,
    OdooAmbiguousWriteError,
    OdooClient,
    OdooConnector,
    OdooError,
    OdooTransportError,
)


def _two_supplier_odoo() -> InMemoryOdoo:
    return InMemoryOdoo(
        {
            "product.product": {
                1: {"default_code": "SKU-1", "name": "Widget", "list_price": 20.0, "standard_price": 12.0},
                2: {"default_code": "SKU-2", "name": "Gadget", "list_price": 50.0, "standard_price": 30.0},
            },
            "product.supplierinfo": {
                400: {"product_id": [1, "Widget"], "partner_id": [70, "Vendor-Beta"], "sequence": 1, "delay": 7.0},
                401: {"product_id": [2, "Gadget"], "partner_id": [71, "Vendor-Gamma"], "sequence": 1, "delay": 14.0},
            },
            "purchase.order": {},
        }
    )


class _ProtocolErrorProxy:
    """Injected xmlrpc proxy that raises canned errors on execute_kw."""

    def __init__(self, *, errors: list[Exception] | None = None, result=None) -> None:
        self._errors = list(errors or [])
        self._result = result if result is not None else [{"id": 1}]
        self.calls = 0

    def authenticate(self, db, username, api_key, ctx):
        return 1

    def execute_kw(self, db, uid, api_key, model, method, args, kwargs):
        self.calls += 1
        if self._errors:
            raise self._errors.pop(0)
        return self._result


class _CommitThenGatewayTimeoutProxy:
    """Wraps InMemoryOdoo to commit purchase.order.create and then raise HTTP 504."""

    def __init__(self, inner: InMemoryOdoo, *, fail_create_calls: set[int]) -> None:
        self._inner = inner
        self._fail_create_calls = set(fail_create_calls)
        self.create_calls = 0

    def authenticate(self, db, username, api_key, ctx):
        return 1

    def execute_kw(self, db, uid, api_key, model, method, args, kwargs):
        result = self._inner.execute_kw(model, method, args, kwargs)
        if model == "purchase.order" and method == "create":
            self.create_calls += 1
            if self.create_calls in self._fail_create_calls:
                raise xmlrpc.client.ProtocolError(
                    "http://proxy/xmlrpc/2/object",
                    504,
                    "Gateway Timeout",
                    {},
                )
        return result


def test_execute_kw_write_504_raises_ambiguous_commit_error():
    proxy = _ProtocolErrorProxy(
        errors=[xmlrpc.client.ProtocolError("http://proxy/xmlrpc/2/object", 504, "Gateway Timeout", {})]
    )
    client = OdooClient("http://proxy", "db", "user", "key", common=proxy, models=proxy, max_attempts=3, backoff_seconds=0.0)

    with pytest.raises(writeback.AmbiguousCommitError) as exc_info:
        client.execute_kw("purchase.order", "create", [{"partner_id": 70}])

    assert isinstance(exc_info.value, OdooTransportError)
    assert proxy.calls == 1


def test_draft_po_504_retains_claim_and_blind_retry_does_not_duplicate():
    odoo = _two_supplier_odoo()
    proxy = _CommitThenGatewayTimeoutProxy(odoo, fail_create_calls={1})
    client = OdooClient("http://proxy", "db", "user", "key", common=proxy, models=proxy, max_attempts=3, backoff_seconds=0.0)
    connector = OdooConnector(client)

    changeset, unsourced = connector.stage_draft_purchase_orders({"SKU-1": 10.0, "SKU-2": 20.0})
    assert unsourced == ()
    approval = writeback.approve(changeset, "compras@cliente.com", now=1000.0)

    with pytest.raises(writeback.AmbiguousCommitError):
        connector.apply_draft_purchase_orders(changeset, approval=approval, now=1000.0)

    assert len(odoo.records("purchase.order")) == 1
    assert connector._po_store.claim_token(changeset.idempotency_key) is not None
    assert changeset.idempotency_key not in connector._po_store.applied_keys()

    retry = connector.apply_draft_purchase_orders(changeset, approval=approval, now=1001.0)
    assert retry == writeback.ApplyResult(applied=False, idempotent_skip=True, audit_id=changeset.idempotency_key)
    assert len(odoo.records("purchase.order")) == 1
    assert proxy.create_calls == 1


def test_reconcile_draft_pos_adopts_committed_po1_and_creates_po2():
    odoo = _two_supplier_odoo()
    proxy = _CommitThenGatewayTimeoutProxy(odoo, fail_create_calls={1})
    client = OdooClient("http://proxy", "db", "user", "key", common=proxy, models=proxy, max_attempts=3, backoff_seconds=0.0)
    connector = OdooConnector(client)

    changeset, _ = connector.stage_draft_purchase_orders({"SKU-1": 10.0, "SKU-2": 20.0})
    approval = writeback.approve(changeset, "compras@cliente.com", now=1000.0)

    with pytest.raises(writeback.AmbiguousCommitError):
        connector.apply_draft_purchase_orders(changeset, approval=approval, now=1000.0)

    po1_id = next(iter(odoo.records("purchase.order")))
    assert odoo.records("purchase.order")[po1_id]["partner_id"] == 70

    result = connector.reconcile_draft_purchase_orders(changeset, approval=approval, now=1005.0)
    assert result == writeback.ApplyResult(applied=True, idempotent_skip=False, audit_id=changeset.idempotency_key)
    assert len(odoo.records("purchase.order")) == 2
    assert proxy.create_calls == 2
    assert {po["partner_id"] for po in odoo.records("purchase.order").values()} == {70, 71}
    assert connector._po_store.created_pos(changeset.idempotency_key)["supplier:70"] == po1_id
    assert changeset.idempotency_key in connector._po_store.applied_keys()
    assert connector._po_store.claim_token(changeset.idempotency_key) is None

    connector.rollback(changeset.idempotency_key)
    assert len(odoo.records("purchase.order")) == 0
    assert changeset.idempotency_key not in connector._po_store.applied_keys()


def test_ambiguous_504_on_second_supplier_reconciles_without_duplicating_first():
    odoo = _two_supplier_odoo()
    proxy = _CommitThenGatewayTimeoutProxy(odoo, fail_create_calls={2})
    client = OdooClient("http://proxy", "db", "user", "key", common=proxy, models=proxy, max_attempts=3, backoff_seconds=0.0)
    connector = OdooConnector(client)

    changeset, _ = connector.stage_draft_purchase_orders({"SKU-1": 10.0, "SKU-2": 20.0})
    approval = writeback.approve(changeset, "compras@cliente.com", now=1000.0)

    with pytest.raises(writeback.AmbiguousCommitError):
        connector.apply_draft_purchase_orders(changeset, approval=approval, now=1000.0)

    # PO #1 must NOT have been unlinked when PO #2 hit ambiguous 504; both exist in Odoo.
    assert len(odoo.records("purchase.order")) == 2
    assert connector._po_store.claim_token(changeset.idempotency_key) is not None

    result = connector.reconcile_draft_purchase_orders(changeset, approval=approval, now=1005.0)
    assert result == writeback.ApplyResult(applied=True, idempotent_skip=False, audit_id=changeset.idempotency_key)
    assert len(odoo.records("purchase.order")) == 2
    assert proxy.create_calls == 2  # neither PO #1 nor PO #2 was recreated
    assert {po["partner_id"] for po in odoo.records("purchase.order").values()} == {70, 71}

    connector.rollback(changeset.idempotency_key)
    assert len(odoo.records("purchase.order")) == 0


def test_execute_kw_read_504_retries_and_404_raises_odoo_error():
    retry_proxy = _ProtocolErrorProxy(
        errors=[
            xmlrpc.client.ProtocolError("http://proxy/xmlrpc/2/object", 502, "Bad Gateway", {}),
            xmlrpc.client.ProtocolError("http://proxy/xmlrpc/2/object", 504, "Gateway Timeout", {}),
        ],
        result=[{"id": 42}],
    )
    client = OdooClient(
        "http://proxy", "db", "user", "key", common=retry_proxy, models=retry_proxy, max_attempts=3, backoff_seconds=0.0
    )
    assert client.execute_kw("purchase.order", "search_read", [[]]) == [{"id": 42}]
    assert retry_proxy.calls == 3

    exhausted_proxy = _ProtocolErrorProxy(
        errors=[
            xmlrpc.client.ProtocolError("http://proxy/xmlrpc/2/object", 503, "Service Unavailable", {}),
            xmlrpc.client.ProtocolError("http://proxy/xmlrpc/2/object", 504, "Gateway Timeout", {}),
        ]
    )
    client_exhausted = OdooClient(
        "http://proxy",
        "db",
        "user",
        "key",
        common=exhausted_proxy,
        models=exhausted_proxy,
        max_attempts=2,
        backoff_seconds=0.0,
    )
    with pytest.raises(OdooTransportError) as err:
        client_exhausted.execute_kw("purchase.order", "search", [[]])
    assert not isinstance(err.value, writeback.AmbiguousCommitError)
    assert exhausted_proxy.calls == 2

    not_found_proxy = _ProtocolErrorProxy(
        errors=[xmlrpc.client.ProtocolError("http://proxy/xmlrpc/2/object", 404, "Not Found", {})]
    )
    client_404 = OdooClient(
        "http://proxy",
        "db",
        "user",
        "key",
        common=not_found_proxy,
        models=not_found_proxy,
        max_attempts=3,
        backoff_seconds=0.0,
    )
    with pytest.raises(OdooError) as err_404:
        client_404.execute_kw("purchase.order", "search", [[]])
    assert not isinstance(err_404.value, OdooTransportError)
    assert not_found_proxy.calls == 1


def test_reconcile_without_active_claim_is_refused():
    connector = OdooConnector(_two_supplier_odoo())
    changeset, _ = connector.stage_draft_purchase_orders({"SKU-1": 10.0})
    approval = writeback.approve(changeset, "compras@cliente.com", now=1000.0)

    with pytest.raises(writeback.WritebackRefused) as exc_info:
        connector.reconcile_draft_purchase_orders(changeset, approval=approval, now=1000.0)

    assert exc_info.value.reason_code == "no_ambiguous_claim"


def test_reconcile_ignores_cancelled_po_and_survives_sqlite_ledger_restart(tmp_path):
    db_path = tmp_path / "odoo_504.sqlite3"
    odoo = _two_supplier_odoo()
    proxy1 = _CommitThenGatewayTimeoutProxy(odoo, fail_create_calls={1})
    client1 = OdooClient("http://proxy", "db", "user", "key", common=proxy1, models=proxy1, max_attempts=3, backoff_seconds=0.0)
    ledger1 = SqliteAuditLedger(db_path)
    try:
        conn1 = OdooConnector(client1, ledger=ledger1)
        changeset, _ = conn1.stage_draft_purchase_orders({"SKU-1": 10.0, "SKU-2": 20.0})
        # Pre-existing cancelled PO with the same origin marker must be ignored.
        odoo.records("purchase.order")[999] = {
            "partner_id": 70,
            "origin": f"kern:{changeset.idempotency_key}:70",
            "state": "cancel",
            "order_line": [],
        }
        approval = writeback.approve(changeset, "compras@cliente.com", now=1000.0)
        with pytest.raises(writeback.AmbiguousCommitError):
            conn1.apply_draft_purchase_orders(changeset, approval=approval, now=1000.0)
    finally:
        ledger1.close()

    # Restarted process with a new connector + ledger recovers the claim and reconciles.
    proxy2 = _CommitThenGatewayTimeoutProxy(odoo, fail_create_calls=set())
    client2 = OdooClient("http://proxy", "db", "user", "key", common=proxy2, models=proxy2, max_attempts=3, backoff_seconds=0.0)
    ledger2 = SqliteAuditLedger(db_path)
    try:
        conn2 = OdooConnector(client2, ledger=ledger2)
        re_changeset, _ = conn2.stage_draft_purchase_orders({"SKU-1": 10.0, "SKU-2": 20.0})
        assert re_changeset == changeset
        fresh_approval = writeback.approve(re_changeset, "compras@cliente.com", now=1050.0)

        res = conn2.reconcile_draft_purchase_orders(re_changeset, approval=fresh_approval, now=1050.0)
        assert res == writeback.ApplyResult(applied=True, idempotent_skip=False, audit_id=changeset.idempotency_key)
        active_pos = [po for po in odoo.records("purchase.order").values() if po.get("state") != "cancel"]
        assert len(active_pos) == 2
        assert proxy2.create_calls == 1  # PO #1 adopted, PO #2 created

        conn2.rollback(changeset.idempotency_key)
        remaining = [po for po in odoo.records("purchase.order").values() if po.get("state") != "cancel"]
        assert remaining == []
    finally:
        ledger2.close()


@pytest.mark.parametrize("exc", [ConnectionError("connection reset"), TimeoutError("timed out")])
def test_execute_kw_write_oserror_and_timeout_raise_ambiguous_commit_error(exc):
    proxy = _ProtocolErrorProxy(errors=[exc])
    client = OdooClient("http://proxy", "db", "user", "key", common=proxy, models=proxy, max_attempts=3, backoff_seconds=0.0)

    with pytest.raises(OdooAmbiguousWriteError) as exc_info:
        client.execute_kw("purchase.order", "create", [{"partner_id": 70}])

    assert isinstance(exc_info.value, writeback.AmbiguousCommitError)
    assert isinstance(exc_info.value, OdooTransportError)
    assert proxy.calls == 1


def test_second_ambiguous_504_during_reconcile_retains_claim_and_3rd_attempt_succeeds():
    odoo = _two_supplier_odoo()
    proxy = _CommitThenGatewayTimeoutProxy(odoo, fail_create_calls={1, 2})
    client = OdooClient("http://proxy", "db", "user", "key", common=proxy, models=proxy, max_attempts=3, backoff_seconds=0.0)
    connector = OdooConnector(client)

    changeset, _ = connector.stage_draft_purchase_orders({"SKU-1": 10.0, "SKU-2": 20.0})
    approval = writeback.approve(changeset, "compras@cliente.com", now=1000.0)

    # Attempt 1: PO #1 commits then hits 504.
    with pytest.raises(writeback.AmbiguousCommitError):
        connector.apply_draft_purchase_orders(changeset, approval=approval, now=1000.0)
    assert len(odoo.records("purchase.order")) == 1
    assert connector._po_store.claim_token(changeset.idempotency_key) is not None

    # Attempt 2: reconcile adopts PO #1, PO #2 commits then hits 504 -> claim retained, both POs preserved.
    with pytest.raises(writeback.AmbiguousCommitError):
        connector.reconcile_draft_purchase_orders(changeset, approval=approval, now=1002.0)
    assert len(odoo.records("purchase.order")) == 2
    assert connector._po_store.claim_token(changeset.idempotency_key) is not None
    assert changeset.idempotency_key not in connector._po_store.applied_keys()

    # Attempt 3: reconcile adopts both PO #1 and PO #2 without duplicating either.
    result = connector.reconcile_draft_purchase_orders(changeset, approval=approval, now=1005.0)
    assert result == writeback.ApplyResult(applied=True, idempotent_skip=False, audit_id=changeset.idempotency_key)
    assert len(odoo.records("purchase.order")) == 2
    assert proxy.create_calls == 2

    connector.rollback(changeset.idempotency_key)
    assert len(odoo.records("purchase.order")) == 0


class _Search504AfterAdoptProxy:
    """Fails purchase.order.search with HTTP 504 for configured call indices."""

    def __init__(self, inner: InMemoryOdoo, *, fail_search_calls: set[int]) -> None:
        self._inner = inner
        self._fail_search_calls = set(fail_search_calls)
        self.search_calls = 0

    def authenticate(self, db, username, api_key, ctx):
        return 1

    def execute_kw(self, db, uid, api_key, model, method, args, kwargs):
        if model == "purchase.order" and method == "search":
            self.search_calls += 1
            if self.search_calls in self._fail_search_calls:
                raise xmlrpc.client.ProtocolError(
                    "http://proxy/xmlrpc/2/object",
                    504,
                    "Gateway Timeout",
                    {},
                )
        return self._inner.execute_kw(model, method, args, kwargs)


def test_read_transport_error_on_search_during_reconcile_retains_claim_and_preserves_adopted_po1():
    odoo = _two_supplier_odoo()
    proxy1 = _CommitThenGatewayTimeoutProxy(odoo, fail_create_calls={1})
    client1 = OdooClient(
        "http://proxy", "db", "user", "key", common=proxy1, models=proxy1, max_attempts=2, backoff_seconds=0.0
    )
    connector = OdooConnector(client1)

    changeset, _ = connector.stage_draft_purchase_orders({"SKU-1": 10.0, "SKU-2": 20.0})
    approval = writeback.approve(changeset, "compras@cliente.com", now=1000.0)

    with pytest.raises(writeback.AmbiguousCommitError):
        connector.apply_draft_purchase_orders(changeset, approval=approval, now=1000.0)
    assert len(odoo.records("purchase.order")) == 1
    po1_id = next(iter(odoo.records("purchase.order")))

    # Swap transport to fail supplier #2's search (call #2 and retry #3) with HTTP 504 -> OdooTransportError.
    search_proxy = _Search504AfterAdoptProxy(odoo, fail_search_calls={2, 3})
    client_flaky_read = OdooClient(
        "http://proxy", "db", "user", "key", common=search_proxy, models=search_proxy, max_attempts=2, backoff_seconds=0.0
    )
    connector._rpc = client_flaky_read
    connector._po_store._rpc = client_flaky_read

    with pytest.raises(OdooTransportError):
        connector.reconcile_draft_purchase_orders(changeset, approval=approval, now=1002.0)

    # Adopted PO #1 MUST NOT be unlinked and claim MUST remain held for the next retry.
    assert list(odoo.records("purchase.order")) == [po1_id]
    assert connector._po_store.claim_token(changeset.idempotency_key) is not None
    assert changeset.idempotency_key not in connector._po_store.applied_keys()

    # Next reconcile succeeds cleanly with 0 duplicates.
    healthy_proxy = _CommitThenGatewayTimeoutProxy(odoo, fail_create_calls=set())
    client_ok = OdooClient(
        "http://proxy", "db", "user", "key", common=healthy_proxy, models=healthy_proxy, max_attempts=2, backoff_seconds=0.0
    )
    connector._rpc = client_ok
    connector._po_store._rpc = client_ok
    result = connector.reconcile_draft_purchase_orders(changeset, approval=approval, now=1005.0)
    assert result == writeback.ApplyResult(applied=True, idempotent_skip=False, audit_id=changeset.idempotency_key)
    assert len(odoo.records("purchase.order")) == 2
    assert healthy_proxy.create_calls == 1


def test_lease_revoked_during_finalize_commit_does_not_unlink_committed_or_adopted_pos():
    odoo = _two_supplier_odoo()
    stolen_once = False
    connector: OdooConnector | None = None
    changeset: writeback.Changeset | None = None

    class _StealLeaseOnSecondCreateProxy:
        def __init__(self, inner: InMemoryOdoo) -> None:
            self._inner = inner
            self.create_calls = 0

        def authenticate(self, db, username, api_key, ctx):
            return 1

        def execute_kw(self, db, uid, api_key, model, method, args, kwargs):
            nonlocal stolen_once
            res = self._inner.execute_kw(model, method, args, kwargs)
            if model == "purchase.order" and method == "create":
                self.create_calls += 1
                if self.create_calls == 2 and not stolen_once:
                    stolen_once = True
                    assert connector is not None and changeset is not None
                    # Recovery worker steals stale lease before stale worker calls finalize_commit.
                    connector._po_store.claim_fenced(changeset.idempotency_key, now=1500.0)
            return res

    proxy = _StealLeaseOnSecondCreateProxy(odoo)
    client = OdooClient("http://proxy", "db", "user", "key", common=proxy, models=proxy, max_attempts=2, backoff_seconds=0.0)
    connector = OdooConnector(client)
    changeset, _ = connector.stage_draft_purchase_orders({"SKU-1": 10.0, "SKU-2": 20.0})

    # Pre-commit PO #1 as an adopted PO, then stale worker holds tok1 and creates PO #2 before lease is stolen.
    tok1 = connector._po_store.claim_fenced(changeset.idempotency_key, now=1000.0)
    assert tok1 is not None
    with pytest.raises(writeback.LeaseRevoked):
        connector._po_store.commit(changeset, "stale-worker", fencing_token=tok1)

    # Both newly-created POs remain untouched in Odoo so winner can reconcile and adopt them.
    assert len(odoo.records("purchase.order")) == 2
    assert proxy.create_calls == 2

    # Recovery worker reconciles with the active stolen token: adopts both with 0 new creates.
    approval = writeback.approve(changeset, "compras@cliente.com", now=1505.0)
    res = connector.reconcile_draft_purchase_orders(changeset, approval=approval, now=1505.0)
    assert res == writeback.ApplyResult(applied=True, idempotent_skip=False, audit_id=changeset.idempotency_key)
    assert len(odoo.records("purchase.order")) == 2
    assert proxy.create_calls == 2


def test_reconcile_enforces_approval_ttl_nonce_and_idempotent_skip_after_completion():
    odoo = _two_supplier_odoo()
    proxy = _CommitThenGatewayTimeoutProxy(odoo, fail_create_calls={1})
    client = OdooClient("http://proxy", "db", "user", "key", common=proxy, models=proxy, max_attempts=2, backoff_seconds=0.0)
    connector = OdooConnector(client)

    changeset, _ = connector.stage_draft_purchase_orders({"SKU-1": 10.0, "SKU-2": 20.0})
    initial_approval = writeback.approve(changeset, "compras@cliente.com", now=1000.0)

    with pytest.raises(writeback.AmbiguousCommitError):
        connector.apply_draft_purchase_orders(changeset, approval=initial_approval, now=1000.0)

    with pytest.raises(writeback.WritebackRefused) as missing_exc:
        connector.reconcile_draft_purchase_orders(changeset, now=1005.0)
    assert missing_exc.value.reason_code == writeback.REASON_APPROVAL_MISSING

    other_cs, _ = connector.stage_draft_purchase_orders({"SKU-1": 99.0})
    other_approval = writeback.approve(other_cs, "compras@cliente.com", now=1005.0)
    with pytest.raises(writeback.WritebackRefused) as mismatch_exc:
        connector.reconcile_draft_purchase_orders(changeset, approval=other_approval, now=1005.0)
    assert mismatch_exc.value.reason_code == writeback.REASON_APPROVAL_MISMATCHED

    with pytest.raises(writeback.WritebackRefused) as expired_exc:
        connector.reconcile_draft_purchase_orders(changeset, approval=initial_approval, now=1200.0)
    assert expired_exc.value.reason_code == writeback.REASON_APPROVAL_EXPIRED

    long_ttl_approval = writeback.approve(changeset, "compras@cliente.com", now=1005.0, ttl_seconds=600.0)
    with pytest.raises(writeback.WritebackRefused) as ttl_exc:
        connector.reconcile_draft_purchase_orders(
            changeset,
            approval=long_ttl_approval,
            now=1005.0,
            ttl_policy=writeback.RISK_TIER_TTL_POLICY,
        )
    assert ttl_exc.value.reason_code == writeback.REASON_APPROVAL_TTL_EXCEEDED
    assert connector._po_store.claim_token(changeset.idempotency_key) is not None

    fresh_approval = writeback.approve(changeset, "compras@cliente.com", now=1005.0, nonce="reconcile-nonce-1")
    res = connector.reconcile_draft_purchase_orders(
        changeset,
        approval=fresh_approval,
        now=1010.0,
        ttl_policy=writeback.RISK_TIER_TTL_POLICY,
    )
    assert res == writeback.ApplyResult(applied=True, idempotent_skip=False, audit_id=changeset.idempotency_key)
    assert len(odoo.records("purchase.order")) == 2

    # Second reconcile after completion returns idempotent_skip=True without creating anything.
    second = connector.reconcile_draft_purchase_orders(changeset, approval=fresh_approval, now=1012.0)
    assert second == writeback.ApplyResult(applied=False, idempotent_skip=True, audit_id=changeset.idempotency_key)
    assert proxy.create_calls == 2

    # Consumed nonce cannot be replayed against a different changeset.
    replayed = writeback.approve(other_cs, "compras@cliente.com", now=1015.0, nonce="reconcile-nonce-1")
    with pytest.raises(writeback.NonceReplayDetected):
        connector.apply_draft_purchase_orders(other_cs, approval=replayed, now=1015.0)


def test_reconcile_ambiguous_unfenced_inspection_is_non_destructive_and_fail_closed():
    class _OpaqueUnfencedStore:
        def __init__(self) -> None:
            self.claim_calls = 0
            self.release_calls = 0

        def applied_keys(self) -> set[str]:
            return set()

        def claim(self, idempotency_key: str, *, now: float | None = None) -> bool:
            self.claim_calls += 1
            return True

        def release(self, idempotency_key: str) -> None:
            self.release_calls += 1

        def commit(self, changeset, approved_by):
            raise AssertionError("commit must not be called")

    opaque = _OpaqueUnfencedStore()
    cs_opaque = writeback.Changeset(
        "erp",
        (writeback.Change("SKU-1", "price", 10, 20),),
        writeback.TIER_REVERSIBLE,
        "k-opaque",
    )
    with pytest.raises(writeback.WritebackRefused) as opaque_exc:
        writeback.reconcile_ambiguous(opaque, cs_opaque, now=100.0, auto_apply_reversible=True)
    assert opaque_exc.value.reason_code == writeback.REASON_NO_AMBIGUOUS_CLAIM
    assert opaque.claim_calls == 0
    assert opaque.release_calls == 0

    class _CustomClaimSubclass(writeback.InMemoryStore):
        """Overrides claim() without overriding claim_token()."""

        def __init__(self, records):
            super().__init__(records)
            self._custom_held: set[str] = set()

        def claim(self, idempotency_key: str, *, now: float | None = None) -> bool:
            if idempotency_key in self._custom_held:
                return False
            self._custom_held.add(idempotency_key)
            return True

        def release(self, idempotency_key: str) -> None:
            self._custom_held.discard(idempotency_key)

        def status_snapshot(self, idempotency_key: str, *, now: float | None = None):
            if idempotency_key in self._custom_held:
                return writeback.WRITEBACK_MACHINE.snapshot(writeback.STATE_CLAIMED)
            return writeback.WRITEBACK_MACHINE.snapshot(writeback.STATE_STAGED)

    sub = _CustomClaimSubclass({"SKU-1": {"price": 10}})
    cs_sub = writeback.stage(sub, "erp", {"SKU-1": {"price": 25}}, risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="k-sub")
    # Held ONLY in subclass state, NOT in InMemoryStore._audit._claims: must still be recognized via own status_snapshot.
    assert sub.claim("k-sub") is True
    assert sub._audit.claim_token("k-sub") is None
    with pytest.raises(writeback.WritebackRefused) as missing_ev_exc:
        writeback.reconcile_ambiguous(sub, cs_sub, now=100.0, auto_apply_reversible=True)
    assert missing_ev_exc.value.reason_code == writeback.REASON_MISSING_RECONCILIATION_EVIDENCE
    assert sub.read("SKU-1")["price"] == 10
    ev_sub = writeback.ReconciliationEvidence(
        idempotency_key="k-sub",
        probe_source="erp:custom_subclass",
        observed_at_epoch=100.0,
        upstream_state="ABSENT_CONFIRMED",
    )
    res = writeback.reconcile_ambiguous(
        sub,
        cs_sub,
        now=100.0,
        auto_apply_reversible=True,
        reconciliation_evidence=ev_sub,
    )
    assert res == writeback.ApplyResult(applied=True, idempotent_skip=False, audit_id="k-sub")
    assert sub.read("SKU-1")["price"] == 25


def test_definite_fault_on_supplier2_during_reconcile_never_unlinks_adopted_po1():
    odoo = _two_supplier_odoo()
    proxy1 = _CommitThenGatewayTimeoutProxy(odoo, fail_create_calls={1})
    client1 = OdooClient(
        "http://proxy", "db", "user", "key", common=proxy1, models=proxy1, max_attempts=2, backoff_seconds=0.0
    )
    connector = OdooConnector(client1)
    changeset, _ = connector.stage_draft_purchase_orders({"SKU-1": 10.0, "SKU-2": 20.0})
    approval = writeback.approve(changeset, "compras@cliente.com", now=1000.0)

    with pytest.raises(writeback.AmbiguousCommitError):
        connector.apply_draft_purchase_orders(changeset, approval=approval, now=1000.0)
    po1_id = next(iter(odoo.records("purchase.order")))

    class _FaultOnCreateProxy:
        def authenticate(self, db, username, api_key, ctx):
            return 1

        def execute_kw(self, db, uid, api_key, model, method, args, kwargs):
            if model == "purchase.order" and method == "create":
                raise xmlrpc.client.Fault(1, "validation error on supplier 2")
            return odoo.execute_kw(model, method, args, kwargs)

    client_fault = OdooClient(
        "http://proxy",
        "db",
        "user",
        "key",
        common=_FaultOnCreateProxy(),
        models=_FaultOnCreateProxy(),
        max_attempts=2,
        backoff_seconds=0.0,
    )
    connector._rpc = client_fault
    connector._po_store._rpc = client_fault

    with pytest.raises(OdooError):
        connector.reconcile_draft_purchase_orders(changeset, approval=approval, now=1002.0)

    # Adopted PO #1 stays intact and claim remains held for operator retry.
    assert list(odoo.records("purchase.order")) == [po1_id]
    assert connector._po_store.claim_token(changeset.idempotency_key) is not None
