"""Odoo price writeback connector (Linchpin 3.0 PR-18, plan section 7 P3
``repricing_multichannel``).

Sibling to ``src.connectors.odoo.OdooConnector`` -- that module's write side
is reorder-point/purchase-order restocking; this one is a focused
``product.product.list_price`` writer, kept as its own small store rather
than growing ``OdooConnector`` with an unrelated concern (repo file-org
convention: many small, cohesive files over one large one). It reuses
``OdooRPC``/``InMemoryOdoo``/``OdooError``/``demo_odoo`` from
``src.connectors.odoo`` verbatim -- no second Odoo transport or stand-in is
built here (DRY): a live Odoo needs no new extra (stdlib
``xmlrpc.client``, same as ``OdooClient``), and the offline stand-in is the
SAME ``InMemoryOdoo`` used everywhere else in the repo.

``OdooPriceStore`` holds the writeback ``store`` surface
(read/applied_keys/claim/release/commit/rollback) over ``product.product``,
addressed by SKU (``default_code``) -- the same
connector-independence pattern ``_ReorderRuleStore`` established: the
safety plane (risk tiers, signed Approval, idempotency, audit, rollback) is
100% reused from ``nosilo_core.writeback``, unchanged.
"""

from __future__ import annotations

import threading

from nosilo_core import writeback
from src.connectors import WRITE_APPROVAL_GATED, WriteSurface
from src.connectors.odoo import InMemoryOdoo, OdooError, OdooRPC, demo_odoo  # noqa: F401  (re-exported)

_M_PRODUCT = "product.product"
_WB_TARGET = "odoo"


class OdooPriceStore:
    """writeback system-of-record surface over Odoo ``product.product.list_price``.

    ``ledger``, when given (a ``nosilo_core.writeback_store.SqliteAuditLedger``),
    persists the audit/idempotency bookkeeping across a process restart --
    matching every other store in this repo.
    """

    def __init__(self, rpc: OdooRPC, *, ledger: object | None = None) -> None:
        self._rpc = rpc
        self._audit = writeback.AuditBookkeeping(ledger)
        self._id_by_sku: dict[str, int] = {}
        self._lock = threading.RLock()

    def _resolve(self, sku: str) -> int | None:
        if sku in self._id_by_sku:
            return self._id_by_sku[sku]
        ids = self._rpc.execute_kw(_M_PRODUCT, "search", [[["default_code", "=", sku]]], {"limit": 1})
        if not ids:
            return None
        self._id_by_sku[sku] = int(ids[0])
        return self._id_by_sku[sku]

    def read(self, entity_id: str) -> dict:
        with self._lock:
            pid = self._resolve(entity_id)
            if pid is None:
                return {}
            rows = self._rpc.execute_kw(_M_PRODUCT, "read", [[pid]], {"fields": ["list_price"]})
            if not rows:
                return {}
            return {"price": float(rows[0].get("list_price") or 0.0)}

    def applied_keys(self) -> set[str]:
        return self._audit.applied_keys()

    def claim_fenced(self, idempotency_key: str, *, now: float | None = None) -> int | None:
        return self._audit.claim_fenced(idempotency_key, now=now)

    def claim(self, idempotency_key: str, *, now: float | None = None) -> bool:
        return self._audit.claim(idempotency_key, now=now)

    def claim_token(self, idempotency_key: str) -> int | None:
        return self._audit.claim_token(idempotency_key)

    def release_fenced(self, idempotency_key: str, fencing_token: int) -> bool:
        return self._audit.release_fenced(idempotency_key, fencing_token)

    def release(self, idempotency_key: str) -> None:
        self._audit.release(idempotency_key)

    def nonce_used(self, nonce: str) -> bool:
        return self._audit.nonce_used(nonce)

    def commit(
        self,
        changeset: writeback.Changeset,
        approved_by: str,
        *,
        fencing_token: int | None = None,
        consume_nonce: tuple[str, float] | None = None,
    ) -> writeback.AuditEntry:
        with self._lock:
            self._audit.preflight_commit(
                changeset.idempotency_key,
                fencing_token=fencing_token,
                consume_nonce=consume_nonce,
            )
            pids: dict[str, int] = {}
            current_by_sku: dict[str, dict] = {}
            for c in changeset.changes:
                if c.is_noop:
                    continue
                pid = self._resolve(c.entity_id)
                if pid is None:
                    raise OdooError(f"unknown SKU {c.entity_id!r} in Odoo (no product.product.default_code match)")
                pids[c.entity_id] = pid
                if c.entity_id not in current_by_sku:
                    current_by_sku[c.entity_id] = self.read(c.entity_id)

            writeback.assert_cas_before(
                changeset,
                lambda eid: current_by_sku.get(eid) if eid in current_by_sku else self.read(eid),
                none_is_absent=True,
            )

            restore: list[tuple[str, str, object]] = []
            applied_vals: list[tuple[str, str, object]] = []
            try:
                for c in changeset.changes:
                    if c.is_noop:
                        continue
                    current = current_by_sku[c.entity_id]
                    restore.append((c.entity_id, c.field, current.get(c.field, writeback.ABSENT)))
                    new_price = float(c.after)
                    self._rpc.execute_kw(_M_PRODUCT, "write", [[pids[c.entity_id]], {"list_price": new_price}])
                    applied_vals.append((c.entity_id, c.field, new_price))
                entry = writeback.AuditEntry(
                    changeset.idempotency_key,
                    changeset.target,
                    approved_by,
                    tuple(restore),
                    applied=tuple(applied_vals),
                )
                self._audit.finalize_commit(entry, fencing_token=fencing_token, consume_nonce=consume_nonce)
                return entry
            except Exception:
                self._apply_restore(restore)
                raise

    def rollback(self, idempotency_key: str, *, force: bool = False) -> None:
        with self._lock:
            entry = self._audit.get(idempotency_key)
            if entry is None:
                raise KeyError(idempotency_key)
            writeback.assert_cas_rollback(entry, self.read, force=force, none_is_absent=True)
            self._apply_restore(entry.restore)
            self._audit.forget(idempotency_key)

    def _apply_restore(self, restore: list[tuple[str, str, object]] | tuple[tuple[str, str, object], ...]) -> None:
        for entity_id, _field, original in restore:
            if original is writeback.ABSENT:
                continue  # nothing existed before (mirrors _ReorderRuleStore's identical convention)
            pid = self._resolve(entity_id)
            if pid is None:
                raise OdooError(f"cannot restore: SKU {entity_id!r} no longer exists in Odoo")
            self._rpc.execute_kw(_M_PRODUCT, "write", [[pid], {"list_price": float(original)}])


#: Que escribe este conector en el sistema del cliente (ver ``WriteSurface``).
WRITE_SURFACE = WriteSurface(
    WRITE_APPROVAL_GATED,
    objects=(
        'product.template.list_price',
    ),
    means=(
        'cambio de precio con dry-run, aprobacion firmada y rollback; lo consume el playbook de repricing, que ademas exige >=2 citas del grafo antes de escribir (gate de precios).'
    ),
)
