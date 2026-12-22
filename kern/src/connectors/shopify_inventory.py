"""Shopify Admin API inventory writeback connector (Linchpin / Kern 3.0) -- ``[CRED]``, offline-first.

Mirrors ``src/connectors/shopify_prices.py`` and ``src/connectors/odoo.py``:

- ``ShopifyInventoryRPC`` is the Protocol defining RPC operations:
  finding inventory item by SKU, querying stock by location, adjusting and setting stock.
- ``ShopifyInventoryClient`` is the real transport over Shopify's GraphQL Admin API
  (inventorySetQuantities, inventoryAdjustQuantities, locations). Both inventory
  mutations carry the ``@idempotent`` directive, required since API version
  2026-04.
- ``ShopifyInventoryStore`` holds the writeback ``store`` surface
  (read/applied_keys/claim/release/commit/rollback) speaking ``ShopifyInventoryRPC``.
- ``InMemoryShopifyInventory`` is the offline stand-in for zero-dependency testing.
"""

from __future__ import annotations

import inspect
import threading
from typing import Any, Protocol, runtime_checkable

from nosilo_core import writeback
from src.connectors import WRITE_APPROVAL_GATED, WriteSurface, health
from src.connectors.shopify_api_version import PINNED_VERSION, check_served

try:
    import httpx  # noqa: F401  -- solo se testea disponibilidad

    _HAS_HTTPX = True
except ImportError:
    _HAS_HTTPX = False

_WB_TARGET = "shopify_inventory"


class ShopifyInventoryError(RuntimeError):
    """A Shopify inventory read/write failed (transport, auth, or unknown SKU)."""


class ShopifyInventoryStaleError(writeback.StaleChangeset, ShopifyInventoryError):
    """Shopify compareQuantity CAS mismatch or stale inventory level prior to commit."""


class ShopifyInventoryRollbackConflict(writeback.RollbackConflict, ShopifyInventoryError):
    """Shopify inventory level diverged after commit, refusing unsafe rollback."""


@runtime_checkable
class ShopifyInventoryRPC(Protocol):
    """RPC interface for inventory operations against Shopify Admin API."""

    def list_locations(self) -> list[dict]: ...

    def find_inventory_item_by_sku(self, sku: str) -> dict | None: ...

    def get_inventory_level(self, inventory_item_id: str, location_id: str) -> int: ...

    #: Optional: every quantity name the API reports for one item at one location,
    #: e.g. ``{"available": 12, "incoming": 30}``. An adapter that does not implement
    #: it is read for ``available`` alone, and the caller declares the absence rather
    #: than reading a missing ``incoming`` as zero units inbound.
    def get_inventory_quantities(self, inventory_item_id: str, location_id: str) -> dict[str, int]: ...

    def adjust_inventory(self, inventory_item_id: str, location_id: str, delta: int,
                         reason: str = "correction", *, idempotency_key: str) -> int: ...

    def set_inventory(self, inventory_item_id: str, location_id: str, available: int,
                      reason: str = "correction", *, idempotency_key: str,
                      compare_quantity: int | None = None) -> int: ...


#: The cheapest read the Admin API offers: one point, no mutation.
_HEALTH_QUERY = "{ shop { name } }"


class ShopifyInventoryClient(health.NoCredentialRepair):
    """Real Shopify GraphQL Admin API client for inventory management."""

    def __init__(self, http: Any, *, api_version: str = PINNED_VERSION) -> None:
        if not _HAS_HTTPX:
            raise ShopifyInventoryError(
                "httpx is required for live Shopify transport -- install 'repricing' extra "
                "or use InMemoryShopifyInventory for offline tests"
            )
        self._http = http
        self._api_version = api_version
        self._graphql_path = f"/admin/api/{api_version}/graphql.json"
        self._item_id_cache: dict[str, dict] = {}
        self._auth_budget = health.AuthRepairBudget()

    def _graphql(self, query: str, variables: dict, *, is_write: bool = False) -> dict:
        resp = self._http.post(self._graphql_path, json={"query": query, "variables": variables})
        resp.raise_for_status()
        check_served(resp, requested=self._api_version, is_write=is_write)
        body = resp.json()
        if body.get("errors"):
            raise ShopifyInventoryError(f"Shopify GraphQL error: {body['errors']}")
        return body["data"]

    # -- connection health (see src/connectors/health.py) ----------------------

    def is_healthy(self) -> bool:
        """Probe with ``{ shop { name } }`` rather than ``list_locations``: both
        are reads, but the shop query costs one point and cannot be mistaken for
        the inventory query the caller actually wanted."""
        try:
            self._graphql(_HEALTH_QUERY, {})
        except Exception:
            return False
        self._auth_budget.restore()
        return True

    def on_throttle(self, exc: BaseException) -> float | None:
        return health.throttle_wait(exc)

    def list_locations(self) -> list[dict]:
        query = """
        query ListLocations {
          locations(first: 50, includeInactive: false) {
            edges {
              node {
                id
                name
                isPrimary
              }
            }
          }
        }
        """
        data = self._graphql(query, {})
        edges = (data.get("locations") or {}).get("edges", [])
        return [e["node"] for e in edges]

    def find_inventory_item_by_sku(self, sku: str) -> dict | None:
        if sku in self._item_id_cache:
            return self._item_id_cache[sku]
        query = """
        query FindVariantInventoryBySku($q: String!) {
          productVariants(first: 1, query: $q) {
            edges {
              node {
                id
                sku
                inventoryItem {
                  id
                  tracked
                }
              }
            }
          }
        }
        """
        data = self._graphql(query, {"q": f"sku:{sku}"})
        edges = (data.get("productVariants") or {}).get("edges", [])
        if not edges:
            return None
        node = edges[0]["node"]
        inv_item = node.get("inventoryItem") or {}
        res = {
            "sku": node["sku"],
            "variant_id": node["id"],
            "inventory_item_id": inv_item.get("id"),
            "tracked": inv_item.get("tracked", True),
        }
        self._item_id_cache[sku] = res
        return res

    #: The quantity names this client asks Shopify for. ``available`` is what is on the
    #: shelf; ``incoming`` is what is already bought and on its way in (inbound transfers
    #: and the storefront's own purchase orders), which is what keeps a replenishment plan
    #: from buying the same units twice. Asking for both costs the SAME single query.
    _QUANTITY_NAMES = ("available", "incoming")

    def get_inventory_quantities(self, inventory_item_id: str, location_id: str) -> dict[str, int]:
        """Every quantity Shopify reports for this item at this location.

        A name the API did not return is ABSENT from the dict, never zero: an older API
        version or a token without the inventory scope reports no ``incoming``, and
        "nobody told us" and "measured, nothing inbound" lead to different purchase
        orders. ``{}`` means the item has no level at this location at all.
        """
        names = ", ".join(f'"{n}"' for n in self._QUANTITY_NAMES)
        query = """
        query GetInventoryQuantities($id: ID!) {
          inventoryItem(id: $id) {
            inventoryLevels(first: 50) {
              edges {
                node {
                  location { id }
                  quantities(names: [%s]) {
                    name
                    quantity
                  }
                }
              }
            }
          }
        }
        """ % names
        data = self._graphql(query, {"id": inventory_item_id})
        item = data.get("inventoryItem") or {}
        levels = (item.get("inventoryLevels") or {}).get("edges", [])
        for edge in levels:
            node = edge["node"]
            if node["location"]["id"] == location_id:
                return {
                    q["name"]: int(q["quantity"])
                    for q in node.get("quantities", [])
                    if q.get("name") is not None and q.get("quantity") is not None
                }
        return {}

    def get_inventory_level(self, inventory_item_id: str, location_id: str) -> int:
        """Units on the shelf. 0 when the item has no level at this location, which is
        the same answer Shopify gives and what every prior caller already assumed."""
        return int(self.get_inventory_quantities(inventory_item_id, location_id).get("available", 0))

    def adjust_inventory(self, inventory_item_id: str, location_id: str, delta: int,
                         reason: str = "correction", *, idempotency_key: str) -> int:
        mutation = """
        mutation AdjustInventory($input: InventoryAdjustQuantitiesInput!, $idempotencyKey: String!)
        @idempotent(key: $idempotencyKey) {
          inventoryAdjustQuantities(input: $input) {
            inventoryAdjustmentGroup {
              changes {
                delta
                quantityAfterChange
              }
            }
            userErrors {
              field
              message
            }
          }
        }
        """
        input_data = {
            "reason": reason,
            "name": "available",
            "changes": [
                {
                    "inventoryItemId": inventory_item_id,
                    "locationId": location_id,
                    "delta": delta,
                }
            ],
        }
        data = self._graphql(
            mutation,
            {"input": input_data, "idempotencyKey": idempotency_key},
            is_write=True,
        )
        res = data.get("inventoryAdjustQuantities") or {}
        errors = res.get("userErrors") or []
        if errors:
            raise ShopifyInventoryError(f"Shopify rejected inventory adjustment: {errors}")
        changes = (res.get("inventoryAdjustmentGroup") or {}).get("changes", [])
        if not changes:
            raise ShopifyInventoryError(
                f"Shopify did not confirm the inventory adjustment for {inventory_item_id!r} "
                f"at {location_id!r}: no inventoryAdjustmentGroup in the response"
            )
        return int(changes[0]["quantityAfterChange"])

    def set_inventory(
        self,
        inventory_item_id: str,
        location_id: str,
        available: int,
        reason: str = "correction",
        *,
        idempotency_key: str,
        compare_quantity: int | None = None,
    ) -> int:
        mutation = """
        mutation SetInventory($input: InventorySetQuantitiesInput!, $idempotencyKey: String!)
        @idempotent(key: $idempotencyKey) {
          inventorySetQuantities(input: $input) {
            inventoryAdjustmentGroup {
              changes {
                quantityAfterChange
              }
            }
            userErrors {
              field
              message
            }
          }
        }
        """
        qty_entry: dict[str, Any] = {
            "inventoryItemId": inventory_item_id,
            "locationId": location_id,
            "quantity": available,
        }
        if compare_quantity is not None:
            qty_entry["compareQuantity"] = int(compare_quantity)
        input_data = {
            "reason": reason,
            "name": "available",
            "ignoreCompareQuantity": compare_quantity is None,
            "quantities": [qty_entry],
        }
        data = self._graphql(
            mutation,
            {"input": input_data, "idempotencyKey": idempotency_key},
            is_write=True,
        )
        res = data.get("inventorySetQuantities") or {}
        errors = res.get("userErrors") or []
        if errors:
            msg = f"Shopify rejected setting inventory: {errors}"
            if compare_quantity is not None and "compare" in str(errors).lower():
                raise ShopifyInventoryStaleError(msg)
            raise ShopifyInventoryError(msg)
        # The payload field is inventoryAdjustmentGroup, not inventorySetGroup. Echoing
        # `available` back on a missing field made a failed write look like a success.
        changes = (res.get("inventoryAdjustmentGroup") or {}).get("changes", [])
        if not changes:
            raise ShopifyInventoryError(
                f"Shopify did not confirm the inventory set for {inventory_item_id!r} "
                f"at {location_id!r}: no inventoryAdjustmentGroup in the response"
            )
        return int(changes[0]["quantityAfterChange"])


class ShopifyInventoryStore:
    """writeback system-of-record store for Shopify Inventory (addressed by SKU@location_id)."""

    def __init__(self, rpc: ShopifyInventoryRPC, location_id: str, *, ledger: object | None = None) -> None:
        self._rpc = rpc
        self._location_id = location_id
        self._audit = writeback.AuditBookkeeping(ledger)
        self._lock = threading.RLock()

    def _set_inventory_cas(
        self,
        inventory_item_id: str,
        available: int,
        *,
        idempotency_key: str,
        compare_quantity: int | None,
    ) -> int:
        fn = self._rpc.set_inventory
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        kwargs: dict[str, Any] = {"idempotency_key": idempotency_key}
        if compare_quantity is not None and (
            "compare_quantity" in params
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        ):
            kwargs["compare_quantity"] = compare_quantity
        return fn(inventory_item_id, self._location_id, available, **kwargs)

    def read(self, entity_id: str) -> dict:
        with self._lock:
            item = self._rpc.find_inventory_item_by_sku(entity_id)
            if item is None or not item.get("inventory_item_id"):
                return {}
            qty = self._rpc.get_inventory_level(item["inventory_item_id"], self._location_id)
            return {"quantity": qty}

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
            inv_items: dict[str, str] = {}
            current_by_sku: dict[str, dict] = {}
            for c in changeset.changes:
                if c.is_noop:
                    continue
                item = self._rpc.find_inventory_item_by_sku(c.entity_id)
                if item is None or not item.get("inventory_item_id"):
                    raise ShopifyInventoryError(f"unknown SKU {c.entity_id!r} in Shopify")
                inv_items[c.entity_id] = item["inventory_item_id"]
                if c.entity_id not in current_by_sku:
                    qty = self._rpc.get_inventory_level(item["inventory_item_id"], self._location_id)
                    current_by_sku[c.entity_id] = {"quantity": qty}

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
                    current_qty = int(current_by_sku[c.entity_id]["quantity"])
                    restore.append((c.entity_id, c.field, current_qty))
                    new_qty = int(c.after)
                    self._set_inventory_cas(
                        inv_items[c.entity_id],
                        new_qty,
                        idempotency_key=f"{changeset.idempotency_key}:{c.entity_id}",
                        compare_quantity=current_qty,
                    )
                    applied_vals.append((c.entity_id, c.field, new_qty))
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
                self._apply_restore(restore, idempotency_key=changeset.idempotency_key)
                raise

    def rollback(self, idempotency_key: str, *, force: bool = False) -> None:
        with self._lock:
            entry = self._audit.get(idempotency_key)
            if entry is None:
                raise KeyError(idempotency_key)
            writeback.assert_cas_rollback(entry, self.read, force=force, none_is_absent=True)
            expected_by_entity = {eid: int(written) for eid, _fld, written in entry.applied} if not force else {}
            self._apply_restore(
                entry.restore,
                idempotency_key=idempotency_key,
                compare_by_entity=expected_by_entity or None,
            )
            self._audit.forget(idempotency_key)

    def _apply_restore(
        self,
        restore: list[tuple[str, str, object]] | tuple[tuple[str, str, object], ...],
        *,
        idempotency_key: str,
        compare_by_entity: dict[str, int] | None = None,
    ) -> None:
        for entity_id, _field, original in restore:
            item = self._rpc.find_inventory_item_by_sku(entity_id)
            if item is None or not item.get("inventory_item_id"):
                raise ShopifyInventoryError(f"cannot restore: SKU {entity_id!r} no longer exists")
            compare_qty = compare_by_entity.get(entity_id) if compare_by_entity else None
            self._set_inventory_cas(
                item["inventory_item_id"],
                int(original),
                idempotency_key=f"{idempotency_key}:{entity_id}:restore",
                compare_quantity=compare_qty,
            )


class InMemoryShopifyInventory:
    """Offline stand-in for Shopify inventory management testing."""

    def __init__(
        self,
        stock: dict[str, dict[str, int]] | None = None,
        locations: list[dict] | None = None,
        incoming: dict[str, dict[str, int]] | None = None,
    ) -> None:
        self._stock: dict[str, dict[str, int]] = {sku: dict(locs) for sku, locs in (stock or {}).items()}
        # ``None`` models a storefront whose API never reports ``incoming`` (older version,
        # or a token without the scope) -- the case the consumer must declare instead of
        # reading as zero inbound. A dict, even an empty one, models an API that DOES
        # report it; a SKU absent from it has no level, which is not the same as no
        # measurement of the whole store.
        self._incoming: dict[str, dict[str, int]] | None = (
            None if incoming is None else {sku: dict(locs) for sku, locs in incoming.items()}
        )
        self._locations = locations or [{"id": "gid://shopify/Location/1", "name": "Main Warehouse", "isPrimary": True}]
        # Records every key it was told, so callers can assert the key was threaded
        # through and the parameter is not inert -- it does not emulate Shopify's
        # dedup behaviour, since every test defaults to the same "offline" key.
        self.idempotency_keys: list[str] = []
        #: Reads of the quantities query, so a test can assert the connector asks for
        #: on-hand and inbound in ONE call per item instead of two.
        self.quantity_calls = 0

    def list_locations(self) -> list[dict]:
        return list(self._locations)

    def find_inventory_item_by_sku(self, sku: str) -> dict | None:
        if sku not in self._stock:
            return None
        return {
            "sku": sku,
            "variant_id": f"gid://shopify/ProductVariant/{sku}",
            "inventory_item_id": f"gid://shopify/InventoryItem/{sku}",
            "tracked": True,
        }

    def get_inventory_level(self, inventory_item_id: str, location_id: str) -> int:
        sku = inventory_item_id.replace("gid://shopify/InventoryItem/", "")
        return self._stock.get(sku, {}).get(location_id, 0)

    def get_inventory_quantities(self, inventory_item_id: str, location_id: str) -> dict[str, int]:
        """``available`` always; ``incoming`` only when this store was built with one --
        see ``__init__``. Counts as ONE call, like the live client's single query."""
        self.quantity_calls += 1
        sku = inventory_item_id.replace("gid://shopify/InventoryItem/", "")
        out = {"available": self._stock.get(sku, {}).get(location_id, 0)}
        if self._incoming is not None:
            out["incoming"] = self._incoming.get(sku, {}).get(location_id, 0)
        return out

    def adjust_inventory(self, inventory_item_id: str, location_id: str, delta: int,
                         reason: str = "correction", *, idempotency_key: str = "offline") -> int:
        self.idempotency_keys.append(idempotency_key)
        sku = inventory_item_id.replace("gid://shopify/InventoryItem/", "")
        if sku not in self._stock:
            self._stock[sku] = {}
        curr = self._stock[sku].get(location_id, 0)
        new_val = max(0, curr + delta)
        self._stock[sku][location_id] = new_val
        return new_val

    def set_inventory(self, inventory_item_id: str, location_id: str, available: int,
                      reason: str = "correction", *, idempotency_key: str = "offline",
                      compare_quantity: int | None = None) -> int:
        self.idempotency_keys.append(idempotency_key)
        sku = inventory_item_id.replace("gid://shopify/InventoryItem/", "")
        if sku not in self._stock:
            self._stock[sku] = {}
        curr = self._stock[sku].get(location_id, 0)
        if compare_quantity is not None and curr != int(compare_quantity):
            raise ShopifyInventoryStaleError(
                f"Shopify CAS mismatch for {sku}@{location_id}: expected {compare_quantity}, found {curr}"
            )
        self._stock[sku][location_id] = available
        return available


def demo_shopify_inventory() -> InMemoryShopifyInventory:
    """Deterministic in-memory Shopify inventory store for tests and demos.

    Reports ``incoming`` (all zero: nothing inbound in the demo store) rather than
    omitting it, because a live Shopify DOES report it -- a stand-in that stayed silent
    would make every demo run carry the "could not net" warning that belongs to a
    storefront whose API cannot answer.
    """
    loc = "gid://shopify/Location/1"
    return InMemoryShopifyInventory(
        stock={
            "SKU-1": {loc: 150},
            "SKU-2": {loc: 45},
            "SKU-3": {loc: 12},
        },
        incoming={"SKU-1": {loc: 0}, "SKU-2": {loc: 0}, "SKU-3": {loc: 0}},
    )


#: Que escribe este conector en el sistema del cliente (ver ``WriteSurface``).
WRITE_SURFACE = WriteSurface(
    WRITE_APPROVAL_GATED,
    objects=(
        'inventoryLevel (adjust / set) por ubicacion',
    ),
    means=(
        'la escritura existe en el conector pero la superficie web/MCP de Kern es de solo lectura sobre Shopify por politica (dos tests lo vigilan); solo un operador con credenciales explicitas la usa.'
    ),
)
