"""One contract, every system-of-record wrapper: the invariants that make
safe-staging writeback safe, asserted against each connector rather than once
against the reference implementation.

Why this exists. ``nosilo_core/writeback.py`` documents a store surface --
``read / applied_keys / claim / release / commit / rollback`` -- and seven classes
implement it today (Odoo reorder rules, Odoo prices, SAP Business One prices,
client Excel workbooks, MercadoLibre prices, Shopify prices, Shopify inventory). Each had its own test
file asserting its own behavior in its own words. Nothing asserted that they
agree. A connector that quietly claims a key twice, or rolls back a field that
never existed by writing ``None`` instead of removing it, would pass its own
suite and still corrupt a client's system of record -- and it would do so on the
exact path (apply -> rollback) an operator reaches for when something already
went wrong.

The parametrization IS the test. A seventh connector is one entry in
:data:`STORES` away from being held to the same six invariants, which is the
cheapest possible answer to "does this abstraction actually generalize".

Scope, stated rather than implied: this covers the reference ``InMemoryStore``
plus the five connectors addressable by a single field edit (Excel, Odoo prices,
MercadoLibre prices, Shopify prices, SAP Business One prices). ``odoo.py`` and ``shopify_inventory.py``
also implement the surface but need a richer fixture (reorder rules, inventory
levels) than a price change, and keep their own suites; the final test in this
file fails if a NEW implementor appears and is silently left out of both lists.
``simulator.py`` exposes ``rollback`` alone, so it is not an implementor at all.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import pytest
from openpyxl import Workbook

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from nosilo_core import edge_policy, writeback  # noqa: E402
from nosilo_core.edge_policy import EdgePolicyStore  # noqa: E402
from nosilo_core.writeback import ABSENT, InMemoryStore  # noqa: E402
from nosilo_core.writeback_store import SqliteAuditLedger  # noqa: E402
from scm_agent.autonomy_promotion import RoutingConfigStore  # noqa: E402
from src.connectors.excel import ExcelWorkbookStore  # noqa: E402
from src.connectors.meli_prices import InMemoryMeli, MeliPriceStore  # noqa: E402
from src.connectors.odoo import InMemoryOdoo, _DraftPoStore, _ReorderRuleStore  # noqa: E402
from src.connectors.odoo_prices import OdooPriceStore  # noqa: E402
from src.connectors.sap_b1 import InMemorySapB1, SapB1PriceStore  # noqa: E402
from src.connectors.shopify_inventory import (  # noqa: E402
    InMemoryShopifyInventory,
    ShopifyInventoryClient,
    ShopifyInventoryStaleError,
    ShopifyInventoryStore,
)
from src.connectors.shopify_prices import InMemoryShopify, ShopifyPriceStore  # noqa: E402


@dataclass(frozen=True)
class StoreCase:
    """A connector, plus the two things the contract needs to exercise it: an
    entity that exists in its backend, and a field on that entity it can write."""

    name: str
    target: str
    entity_id: str
    field: str
    new_value: object
    build: Callable[[Path], object]


def _in_memory(_tmp: Path) -> InMemoryStore:
    return InMemoryStore({"SKU-1": {"price": 20.0}})


def _excel(tmp: Path) -> ExcelWorkbookStore:
    # Addressed by sheet name + cell address, not SKU + column: the workbook IS
    # the system of record, and a client's planilla has no schema to assume.
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Plan"
    sheet["A1"], sheet["B1"] = "sku", "price"
    sheet["A2"], sheet["B2"] = "SKU-1", 20.0
    path = tmp / "planilla.xlsx"
    workbook.save(path)
    return ExcelWorkbookStore(path)


def _odoo_prices(_tmp: Path) -> OdooPriceStore:
    return OdooPriceStore(
        InMemoryOdoo(
            {"product.product": {1: {"default_code": "SKU-1", "name": "Widget",
                                     "list_price": 20.0, "standard_price": 12.0}}}
        )
    )


def _meli_prices(_tmp: Path) -> MeliPriceStore:
    return MeliPriceStore(InMemoryMeli({"SKU-1": {"item_id": "MLA1", "price": 20.0}}))


def _sap_b1(_tmp: Path) -> SapB1PriceStore:
    # Price list pinned explicitly: "the price" of a B1 item is meaningless
    # without saying which list it lives on.
    return SapB1PriceStore(InMemorySapB1({"SKU-1": {1: 20.0, 2: 16.0}}), price_list=1)


def _shopify_prices(_tmp: Path) -> ShopifyPriceStore:
    return ShopifyPriceStore(
        InMemoryShopify({"SKU-1": {"variant_id": "gid://shopify/ProductVariant/1", "price": 20.0}})
    )


STORES: tuple[StoreCase, ...] = (
    StoreCase("in_memory", "reference", "SKU-1", "price", 25.0, _in_memory),
    StoreCase("excel", "excel:planilla", "Plan", "B2", 25.0, _excel),
    StoreCase("odoo_prices", "odoo:prices", "SKU-1", "price", 25.0, _odoo_prices),
    StoreCase("meli_prices", "meli:seller", "SKU-1", "price", 25.0, _meli_prices),
    StoreCase("shopify_prices", "shopify:demo-shop", "SKU-1", "price", 25.0, _shopify_prices),
    StoreCase("sap_b1", "sap_b1:list-1", "SKU-1", "price", 25.0, _sap_b1),
)


@pytest.fixture(params=STORES, ids=lambda case: case.name)
def case(request) -> StoreCase:
    return request.param


def _stage(store, case: StoreCase, value, key: str = "cs-1"):
    return writeback.stage(
        store,
        case.target,
        {case.entity_id: {case.field: value}},
        risk_tier=writeback.TIER_REVERSIBLE,
        idempotency_key=key,
        reason="connector contract test",
    )


def _apply(store, changeset, who: str = "operator"):
    return writeback.apply(store, changeset, approval=writeback.approve(changeset, who))


# -- the contract --------------------------------------------------------------


def test_read_of_an_unknown_entity_returns_empty_not_an_error(case: StoreCase, tmp_path: Path):
    """A missing SKU is an ordinary answer, not an exception. Callers branch on
    an empty dict; a connector that raises here turns a routine lookup into a
    500."""
    store = case.build(tmp_path)
    assert store.read("SKU-DOES-NOT-EXIST") == {}


def test_apply_writes_the_value_and_read_reflects_it(case: StoreCase, tmp_path: Path):
    store = case.build(tmp_path)
    changeset = _stage(store, case, case.new_value)
    # Staging alone must not have touched the backend.
    assert store.read(case.entity_id)[case.field] != case.new_value
    _apply(store, changeset)
    assert store.read(case.entity_id)[case.field] == case.new_value


def test_claiming_the_same_key_twice_is_refused(case: StoreCase, tmp_path: Path):
    """Idempotency is the whole point of the key: a retried apply -- the normal
    consequence of a timeout the caller never saw resolve -- must not write
    twice."""
    store = case.build(tmp_path)
    assert store.claim("cs-dup") is True
    assert store.claim("cs-dup") is False


def test_release_frees_a_claimed_key(case: StoreCase, tmp_path: Path):
    store = case.build(tmp_path)
    store.claim("cs-rel")
    store.release("cs-rel")
    assert store.claim("cs-rel") is True


def test_applying_the_same_changeset_twice_writes_once(case: StoreCase, tmp_path: Path):
    """A retry must be a no-op, NOT an error: the caller retrying is usually one
    whose first attempt timed out without ever learning it had succeeded. The
    contract is `idempotent_skip=True` -- raising would push that caller into
    error handling for a write that already landed correctly."""
    store = case.build(tmp_path)
    changeset = _stage(store, case, case.new_value, key="cs-once")
    first = _apply(store, changeset)
    assert first.applied is True and first.idempotent_skip is False

    second = _apply(store, changeset)
    assert second.applied is False and second.idempotent_skip is True
    assert second.audit_id == "cs-once"

    assert store.read(case.entity_id)[case.field] == case.new_value
    assert "cs-once" in store.applied_keys()


def test_rollback_restores_the_previous_value_exactly(case: StoreCase, tmp_path: Path):
    store = case.build(tmp_path)
    before = store.read(case.entity_id)[case.field]
    changeset = _stage(store, case, case.new_value, key="cs-rb")
    _apply(store, changeset)
    store.rollback("cs-rb")
    assert store.read(case.entity_id)[case.field] == before


def test_rollback_of_an_unknown_key_raises_rather_than_passing_silently(
    case: StoreCase, tmp_path: Path
):
    """A rollback that quietly does nothing is worse than one that fails: the
    operator walks away believing the change was undone."""
    store = case.build(tmp_path)
    with pytest.raises(KeyError):
        store.rollback("cs-never-applied")


# -- the reference store's own extras ------------------------------------------


def test_reference_store_removes_a_field_that_did_not_exist_before(tmp_path: Path):
    """The ABSENT sentinel path: rolling back a NEW field must delete it, not
    set it to None. Asserted only against InMemoryStore because the real
    connectors address fixed columns/attributes that always pre-exist -- there
    is no "new field" to create in a Shopify variant or a spreadsheet column
    the workbook does not have."""
    store = InMemoryStore({"SKU-1": {"price": 20.0}})
    changeset = writeback.stage(
        store,
        "reference",
        {"SKU-1": {"discount": 0.15}},
        risk_tier=writeback.TIER_REVERSIBLE,
        idempotency_key="cs-absent",
        reason="new field",
    )
    writeback.apply(store, changeset, approval=writeback.approve(changeset, "operator"))
    assert store.read("SKU-1")["discount"] == 0.15

    store.rollback("cs-absent")
    assert "discount" not in store.read("SKU-1")
    assert ABSENT is not None  # the sentinel is importable by connectors, by design


def test_every_full_surface_connector_is_covered_by_this_suite():
    """Drift guard: a new connector implementing the store surface must be added
    to STORES. Otherwise this file's promise -- 'every wrapper honors the same
    contract' -- silently becomes 'the ones someone remembered'."""
    import re

    connectors_dir = _REPO_ROOT / "src" / "connectors"
    required = {"def read", "def applied_keys", "def claim", "def release",
                "def commit", "def rollback"}
    implementors = set()
    for path in sorted(connectors_dir.glob("*.py")):
        source = path.read_text(encoding="utf-8")
        if all(re.search(rf"{m}\b", source) for m in required):
            implementors.add(path.stem)

    covered = {"excel", "odoo_prices", "meli_prices", "shopify_prices", "sap_b1"}
    # odoo.py and shopify_inventory.py expose the surface through stores that
    # need a richer fixture (reorder rules / inventory levels) than a price
    # edit; they keep their own suites. Named here so the exclusion is a
    # decision on the record, not an oversight.
    known_uncovered = {"odoo", "shopify_inventory"}
    assert implementors == covered | known_uncovered, (
        f"connector(s) implementing the store surface but absent from this file: "
        f"{sorted(implementors - covered - known_uncovered)}"
    )


def _odoo_reorder(_tmp: Path) -> _ReorderRuleStore:
    odoo = InMemoryOdoo(
        {
            "product.product": {1: {"default_code": "SKU-1", "name": "Widget", "list_price": 20.0}},
            "stock.warehouse.orderpoint": {
                10: {"product_id": 1, "product_min_qty": 20.0, "product_max_qty": 40.0, "trigger": "auto"}
            },
        }
    )
    return _ReorderRuleStore(odoo, {"SKU-1": 1})


def _odoo_draft_po(_tmp: Path) -> tuple[_DraftPoStore, InMemoryOdoo]:
    odoo = InMemoryOdoo(
        {"product.product": {1: {"default_code": "SKU-1", "name": "Widget", "list_price": 20.0}}}
    )
    return _DraftPoStore(odoo, {"SKU-1": 1}), odoo


def _shopify_inventory(_tmp: Path) -> ShopifyInventoryStore:
    return ShopifyInventoryStore(
        InMemoryShopifyInventory({"SKU-1": {"gid://shopify/Location/1": 20}}),
        "gid://shopify/Location/1",
    )


def _edge_policy(tmp: Path) -> EdgePolicyStore:
    path = tmp / "edge_policy.json"
    doc = {
        "charter": {
            "charter_id": "C1",
            "signed_by": "a.rojas",
            "version": 1,
            "max_loss": 3000,
            "min_review_seconds": 0,
            "fields": ["reorder_point"],
        },
        "envelopes": {
            "reorder_point": {
                "owner": "m.rios",
                "version": 2,
                "min_review_seconds": 20,
                "max_abs_change": None,
                "max_pct_change": 0.2,
                "max_loss": 1500,
            },
        },
    }
    path.write_text(json.dumps(doc), encoding="utf-8")
    return EdgePolicyStore(path)


def _routing_config(tmp: Path) -> RoutingConfigStore:
    path = tmp / "routing.yaml"
    path.write_text(
        "version: 1\nroutes:\n  stock_below_rop:\n    tool: inventory_optimization\n"
        "    param_builder: inventory_from_stock_event\n    autonomy_tier: T2\n",
        encoding="utf-8",
    )
    return RoutingConfigStore(path)


@dataclass(frozen=True)
class HardenedStoreCase:
    name: str
    target: str
    entity_id: str
    field: str
    val_a: Any
    val_b: Any
    build: Callable[[Path], Any]
    is_create_only: bool = False


def _sqlite_in_memory(tmp: Path) -> InMemoryStore:
    return InMemoryStore({"SKU-1": {"price": 20.0}}, ledger=SqliteAuditLedger(tmp / "contract.sqlite3"))


ALL_11_STORES: tuple[HardenedStoreCase, ...] = (
    HardenedStoreCase("in_memory", "reference", "SKU-1", "price", 25.0, 30.0, _in_memory),
    HardenedStoreCase("in_memory_sqlite", "reference", "SKU-1", "price", 25.0, 30.0, _sqlite_in_memory),
    HardenedStoreCase("excel", "excel:planilla", "Plan", "B2", 25.0, 30.0, _excel),
    HardenedStoreCase("odoo_prices", "odoo:prices", "SKU-1", "price", 25.0, 30.0, _odoo_prices),
    HardenedStoreCase("meli_prices", "meli:seller", "SKU-1", "price", 25.0, 30.0, _meli_prices),
    HardenedStoreCase("shopify_prices", "shopify:demo-shop", "SKU-1", "price", 25.0, 30.0, _shopify_prices),
    HardenedStoreCase("sap_b1", "sap_b1:list-1", "SKU-1", "price", 25.0, 30.0, _sap_b1),
    HardenedStoreCase("odoo_reorder", "odoo:reorder", "SKU-1", "product_min_qty", 25.0, 30.0, _odoo_reorder),
    HardenedStoreCase(
        "odoo_draft_po",
        "odoo:draft_po",
        "supplier:70",
        "lines",
        (("SKU-1", 5.0, 20.0),),
        (("SKU-1", 8.0, 20.0),),
        lambda tmp: _odoo_draft_po(tmp)[0],
        is_create_only=True,
    ),
    HardenedStoreCase("shopify_inventory", "shopify_inventory", "SKU-1", "quantity", 25, 30, _shopify_inventory),
    HardenedStoreCase("edge_policy", edge_policy.TARGET, "reorder_point", "max_pct_change", 0.15, 0.10, _edge_policy),
    HardenedStoreCase("routing_config", "config/routing.yaml", "stock_below_rop", "autonomy_tier", "T1", "T3", _routing_config),
)


@pytest.fixture(params=ALL_11_STORES, ids=lambda c: c.name)
def hardened_case(request) -> HardenedStoreCase:
    return request.param


def _close_store_ledger(store: Any) -> None:
    ledger = getattr(getattr(store, "_audit", None), "_ledger", None)
    if ledger is not None and hasattr(ledger, "close"):
        ledger.close()


def _build_hardened(case: HardenedStoreCase, tmp_path: Path) -> tuple[Any, InMemoryOdoo | None]:
    if case.name == "odoo_draft_po":
        store, odoo = _odoo_draft_po(tmp_path)
        return store, odoo
    return case.build(tmp_path), None


def _stage_hardened(store: Any, case: HardenedStoreCase, value: Any, key: str, *, before_override: Any = _REPO_ROOT) -> writeback.Changeset:
    if before_override is not _REPO_ROOT:
        return writeback.Changeset(
            case.target,
            (writeback.Change(case.entity_id, case.field, before_override, value),),
            writeback.TIER_REVERSIBLE,
            key,
        )
    return writeback.stage(store, case.target, {case.entity_id: {case.field: value}}, risk_tier=writeback.TIER_REVERSIBLE, idempotency_key=key)


def test_all_11_stores_enforce_fenced_claim_and_lease_revocation(hardened_case: HardenedStoreCase, tmp_path: Path):
    store, _ = _build_hardened(hardened_case, tmp_path)
    try:
        tok = store.claim_fenced("k-fence", now=100.0)
        assert isinstance(tok, int)
        assert store.claim_fenced("k-fence", now=101.0) is None
        assert store.release_fenced("k-fence", tok + 1) is False
        assert store.claim_token("k-fence") == tok

        cs = _stage_hardened(store, hardened_case, hardened_case.val_a, "k-fence")
        with pytest.raises(writeback.LeaseRevoked):
            store.commit(cs, "alice", fencing_token=tok + 1)

        assert store.release_fenced("k-fence", tok) is True
        tok2 = store.claim_fenced("k-fence", now=102.0)
        assert isinstance(tok2, int) and tok2 > tok
    finally:
        _close_store_ledger(store)


def test_all_11_stores_enforce_cas_before_and_reject_stale_writes(hardened_case: HardenedStoreCase, tmp_path: Path):
    store, _ = _build_hardened(hardened_case, tmp_path)
    try:
        if hardened_case.is_create_only:
            cs_stale = _stage_hardened(store, hardened_case, hardened_case.val_a, "k-cas-stale", before_override="stale")
            with pytest.raises(writeback.StaleChangeset):
                writeback.apply(store, cs_stale, approval=writeback.approve(cs_stale, "alice", now=10.0), now=10.0)
            return

        cs_a = _stage_hardened(store, hardened_case, hardened_case.val_a, "k-cas-a")
        cs_b = _stage_hardened(store, hardened_case, hardened_case.val_b, "k-cas-b")
        res_a = writeback.apply(store, cs_a, approval=writeback.approve(cs_a, "alice", now=10.0), now=10.0)
        assert res_a.applied is True

        with pytest.raises(writeback.StaleChangeset):
            writeback.apply(store, cs_b, approval=writeback.approve(cs_b, "bob", now=11.0), now=11.0)
        assert store.read(hardened_case.entity_id)[hardened_case.field] == hardened_case.val_a
    finally:
        _close_store_ledger(store)


def test_all_11_stores_enforce_conditional_rollback_and_force_override(hardened_case: HardenedStoreCase, tmp_path: Path):
    store, odoo = _build_hardened(hardened_case, tmp_path)
    try:
        cs_a = _stage_hardened(store, hardened_case, hardened_case.val_a, "k-rb-a")
        writeback.apply(store, cs_a, approval=writeback.approve(cs_a, "alice", now=10.0), now=10.0)

        if hardened_case.is_create_only:
            assert odoo is not None
            po_id = next(iter(store.created_pos("k-rb-a").values()))
            odoo.records("purchase.order")[po_id]["state"] = "purchase"
        else:
            cs_b = _stage_hardened(store, hardened_case, hardened_case.val_b, "k-rb-b")
            writeback.apply(store, cs_b, approval=writeback.approve(cs_b, "bob", now=11.0), now=11.0)

        with pytest.raises(writeback.RollbackConflict):
            store.rollback("k-rb-a")
        if not hardened_case.is_create_only:
            assert store.read(hardened_case.entity_id)[hardened_case.field] == hardened_case.val_b

        store.rollback("k-rb-a", force=True)
        assert "k-rb-a" not in store.applied_keys()
    finally:
        _close_store_ledger(store)


def test_all_11_stores_block_single_use_nonce_replay(hardened_case: HardenedStoreCase, tmp_path: Path):
    store, _ = _build_hardened(hardened_case, tmp_path)
    try:
        cs1 = _stage_hardened(store, hardened_case, hardened_case.val_a, "k-nonce-1")
        appr1 = writeback.approve(cs1, "alice", now=10.0, nonce="shared-nonce-xyz")
        writeback.apply(store, cs1, approval=appr1, now=10.0)
        store.rollback("k-nonce-1", force=True)

        cs2 = _stage_hardened(store, hardened_case, hardened_case.val_b, "k-nonce-2")
        appr2 = writeback.approve(cs2, "alice", now=11.0, nonce="shared-nonce-xyz")
        with pytest.raises(writeback.NonceReplayDetected):
            writeback.apply(store, cs2, approval=appr2, now=11.0)
        assert "k-nonce-2" not in store.applied_keys()
    finally:
        _close_store_ledger(store)


def test_shopify_inventory_client_sends_compare_quantity_cas():
    sent_payloads: list[dict[str, Any]] = []

    class _FakeResp:
        def __init__(self, body: dict[str, Any]) -> None:
            self._body = body
            self.headers: dict[str, str] = {}

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._body

    class _FakeHttp:
        def post(self, _url: str, *, json: dict[str, Any]) -> _FakeResp:
            sent_payloads.append(json)
            return _FakeResp(
                {"data": {"inventorySetQuantities": {"inventoryAdjustmentGroup": {"changes": [{"quantityAfterChange": 25}]}, "userErrors": []}}}
            )

    client = ShopifyInventoryClient(_FakeHttp())
    qty = client.set_inventory(
        "gid://shopify/InventoryItem/SKU-1",
        "gid://shopify/Location/1",
        25,
        idempotency_key="k-cas",
        compare_quantity=20,
    )
    assert qty == 25
    input_obj = sent_payloads[0]["variables"]["input"]
    assert input_obj["ignoreCompareQuantity"] is False
    assert input_obj["quantities"][0]["compareQuantity"] == 20

    class _MismatchHttp:
        def post(self, _url: str, *, json: dict[str, Any]) -> _FakeResp:
            return _FakeResp(
                {"data": {"inventorySetQuantities": {"inventoryAdjustmentGroup": None, "userErrors": [{"field": ["input", "quantities", "0", "compareQuantity"], "message": "Compare quantity mismatch"}]}}}
            )

    mismatch_client = ShopifyInventoryClient(_MismatchHttp())
    with pytest.raises(ShopifyInventoryStaleError):
        mismatch_client.set_inventory(
            "gid://shopify/InventoryItem/SKU-1",
            "gid://shopify/Location/1",
            25,
            idempotency_key="k-cas-2",
            compare_quantity=20,
        )


def test_ed25519_forged_long_ttl_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import base64

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from nosilo_core.approver_keys import encode_public_key

    priv = Ed25519PrivateKey.generate()
    keys_path = tmp_path / "approvers.json"
    keys_path.write_text(json.dumps({"alice": encode_public_key(priv.public_key())}), encoding="utf-8")
    monkeypatch.setenv("LINCHPIN_APPROVAL_SCHEME", "ed25519")
    monkeypatch.setenv("LINCHPIN_APPROVER_KEYS", str(keys_path))

    store = InMemoryStore({"SKU-1": {"price": 20.0}})
    cs = writeback.stage(store, "reference", {"SKU-1": {"price": 25.0}}, risk_tier=writeback.TIER_IRREVERSIBLE, idempotency_key="k-ed")
    issued, expires = 100.0, 100.0 + 3600.0
    payload = writeback.approval_payload(cs.idempotency_key, cs.content_hash, "alice", expires, issued_at=issued, nonce="n-long")
    sig = base64.b64encode(priv.sign(payload)).decode("ascii")
    forged = writeback.Approval(cs.idempotency_key, cs.content_hash, "alice", expires, sig, scheme="ed25519", issued_at=issued, nonce="n-long")
    with pytest.raises(writeback.WritebackRefused):
        writeback.apply(store, cs, approval=forged, now=110.0)
