"""Phase 1 tests: canonical SKU + SKU_SITE, bitemporality, SoA dual role, dirty ERP dumps, and 50k scale."""

from __future__ import annotations

import sqlite3
import time
import tracemalloc
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from nosilo_core.access import (
    ALLOW,
    BUCKET,
    DROP,
    INTERNAL,
    RESTRICTED,
    Capability,
    PolicyEngine,
    Principal,
    Rule,
)
from nosilo_core.entities import (
    LINK_HISTORICAL_ALIAS,
    REASON_KEY_COLLISION,
    REASON_NOT_OWNER,
    SourceRef,
    SqliteEntityStore,
)
from src.alerting import detect_events
from src.entities import (
    LOCATION,
    SKU,
    SKU_SITE,
    SOURCE_EXCEL,
    SOURCE_ODOO,
    SOURCE_SECURITY,
    build_scm_registry,
    observe_attributes,
    observe_sku_site,
    scm_policy,
    sku_attributes,
)
from src.sku_projection import (
    ROLE_TO_INT,
    effective_on_hand_from_bias,
    gross_order_for_yield,
    project_sku_view,
    project_to_legacy_stock_rows,
)
from src.sku_signals import (
    compute_confirmed_theft,
    compute_quality_signals,
    compute_unexplained_shrinkage,
    read_signals_from_state,
)
from src.state.store import StateStore


@pytest.fixture()
def store() -> SqliteEntityStore:
    made = SqliteEntityStore(build_scm_registry(), ":memory:")
    yield made
    made.close()


# ---- 1. Composite keys & contextual SKU_SITE ---------------------------------


def test_composite_key_isolates_sku_site_roles_under_same_sku(store: SqliteEntityStore) -> None:
    sku_id = observe_attributes(
        store, SKU.name, system=SOURCE_ODOO, source_entity="product.product", source_id="10",
        attributes=sku_attributes("BRG-6205", title="Bearing 6205", unit_cost=12.5),
    ).nosilo_id
    cd_id = observe_attributes(
        store, LOCATION.name, system=SOURCE_ODOO, source_entity="stock.location", source_id="L1",
        attributes={"location_code": "CD-CENTRAL", "name": "CD Comercial"},
    ).nosilo_id
    plant_id = observe_attributes(
        store, LOCATION.name, system=SOURCE_ODOO, source_entity="stock.location", source_id="L2",
        attributes={"location_code": "PLANTA-1", "name": "Planta Sur"},
    ).nosilo_id

    site_fg = observe_sku_site(
        store, sku_id, cd_id, system=SOURCE_ODOO, operational_role="FG", criticality_tier="E"
    )
    site_mro = observe_sku_site(
        store, sku_id, plant_id, system=SOURCE_ODOO, operational_role="MRO",
        criticality_tier="V", downtime_cost_per_hour=2500.0,
    )

    assert site_fg.nosilo_id != site_mro.nosilo_id
    assert len(store.entities_of_type(SKU_SITE.name)) == 2
    assert store.current(site_fg.nosilo_id).attributes["operational_role"] == "FG"
    assert store.current(site_mro.nosilo_id).attributes["operational_role"] == "MRO"

    view_cd = project_sku_view(store, as_of="2026-12-31T00:00:00+00:00", location_nosilo_id=cd_id)
    view_plant = project_sku_view(store, as_of="2026-12-31T00:00:00+00:00", location_nosilo_id=plant_id)
    idx_cd = view_cd.index.resolve_idx("BRG-6205")
    idx_pl = view_plant.index.resolve_idx("BRG-6205")
    assert idx_cd is not None and idx_pl is not None
    assert view_cd.operational_role[idx_cd] == ROLE_TO_INT["FG"]
    assert view_plant.operational_role[idx_pl] == ROLE_TO_INT["MRO"]


# ---- 2. Recoding, historical aliases & persisted conflicts -------------------


def test_recoding_preserves_identity_links_alias_and_persists_stale_conflict(store: SqliteEntityStore) -> None:
    t1 = "2026-01-01T00:00:00+00:00"
    t2 = "2026-06-01T00:00:00+00:00"
    t3 = "2026-07-01T00:00:00+00:00"

    v1 = observe_attributes(
        store, SKU.name, system=SOURCE_ODOO, source_entity="product.product", source_id="42",
        attributes=sku_attributes("SKU-100", title="Valvula", unit_cost=10.0),
        valid_from=t1, recorded_at=t1,
    )
    v2 = observe_attributes(
        store, SKU.name, system=SOURCE_ODOO, source_entity="product.product", source_id="42",
        attributes=sku_attributes("SKU-100-N", title="Valvula", unit_cost=10.0),
        valid_from=t2, recorded_at=t2,
    )
    assert v2.nosilo_id == v1.nosilo_id
    assert store.historical_aliases(SKU.name, "sku_code") == {"SKU-100": v1.nosilo_id}

    stale_excel = observe_attributes(
        store, SKU.name, system=SOURCE_EXCEL, source_entity="sheet", source_id="row-7",
        attributes={"sku_code": "SKU-100", "title": "Valvula Legacy"},
        valid_from=t3, recorded_at=t3,
    )
    assert stale_excel.nosilo_id == v1.nosilo_id
    assert stale_excel.link_method == LINK_HISTORICAL_ALIAS
    assert any(c.field == "sku_code" and c.reason == REASON_NOT_OWNER for c in stale_excel.conflicts)
    assert store.current(v1.nosilo_id).attributes["sku_code"] == "SKU-100-N"

    persisted = store.conflicts(nosilo_id=v1.nosilo_id)
    assert any(c.field == "sku_code" and c.reason == REASON_NOT_OWNER for c in persisted)

    view = project_sku_view(store, as_of=t3)
    assert view.index.resolve_idx("SKU-100") == view.index.resolve_idx("SKU-100-N")


def test_natural_key_collision_refuses_silent_merge_and_steal(store: SqliteEntityStore) -> None:
    # Valid GS1 EAN-13 codes
    gtin_a = "4006381333931"
    gtin_b = "5901234123457"

    ent_a = observe_attributes(
        store, SKU.name, system=SOURCE_ODOO, source_entity="product.product", source_id="101",
        attributes=sku_attributes("DUP-01", gtin=gtin_a, title="Item Alpha", unit_cost=5.0),
    )
    ent_b = observe_attributes(
        store, SKU.name, system=SOURCE_ODOO, source_entity="product.product", source_id="102",
        attributes=sku_attributes("DUP-01", gtin=gtin_b, title="Item Beta", unit_cost=8.0),
    )

    assert ent_b.nosilo_id != ent_a.nosilo_id
    assert [c.reason for c in ent_b.conflicts] == [REASON_KEY_COLLISION]
    assert store.current(ent_a.nosilo_id).attributes["sku_code"] == "DUP-01"
    assert "sku_code" not in store.current(ent_b.nosilo_id).attributes
    assert store.current(ent_b.nosilo_id).attributes["gtin"] == gtin_b
    assert any(c.reason == REASON_KEY_COLLISION for c in store.conflicts(entity_type=SKU.name))


# ---- 3. Governed read() access checks ----------------------------------------


def test_governed_read_drops_theft_and_buckets_cost_below_clearance(tmp_path) -> None:
    policy = PolicyEngine(scm_policy("v1", rules=(Rule(effect=ALLOW, actions=frozenset({"entity.read"})),)))
    store = SqliteEntityStore(build_scm_registry(), tmp_path / "gov.sqlite3", tenant="acme", policy=policy)
    sku_id = observe_attributes(
        store, SKU.name, system=SOURCE_ODOO, source_entity="product.product", source_id="1",
        attributes=sku_attributes("SEC-1", title="Router", unit_cost=120.0),
    ).nosilo_id
    loc_id = observe_attributes(
        store, LOCATION.name, system=SOURCE_ODOO, source_entity="stock.location", source_id="W1",
        attributes={"location_code": "CD-1", "name": "Main"},
    ).nosilo_id
    site_res = store.observe(
        SKU_SITE.name,
        SourceRef(SOURCE_SECURITY, "audit", "s1"),
        {
            "sku_nosilo_id": sku_id,
            "location_nosilo_id": loc_id,
            "operational_role": "FG",
            "downtime_cost_per_hour": Decimal("500.00"),
            "confirmed_theft_rate": 0.04,
        },
    )

    reader = Principal(id="p1", kind="human", tenant="acme", roles=frozenset({"planner"}))
    internal_cap = Capability(tenant="acme", max_sensitivity=INTERNAL)
    restricted_cap = Capability(tenant="acme", max_sensitivity=RESTRICTED)

    sku_read = store.read(sku_id, principal=reader, purpose="planning", capability=internal_cap)
    assert sku_read.allowed
    assert sku_read.withheld["unit_cost"] == BUCKET
    assert sku_read.values["unit_cost"] != Decimal("120.0")

    site_internal = store.read(site_res.nosilo_id, principal=reader, purpose="planning", capability=internal_cap)
    assert site_internal.allowed
    assert "confirmed_theft_rate" not in site_internal.values
    assert site_internal.withheld["confirmed_theft_rate"] == DROP
    assert site_internal.withheld["downtime_cost_per_hour"] == BUCKET

    site_sec = store.read(site_res.nosilo_id, principal=reader, purpose="audit", capability=restricted_cap)
    assert site_sec.values["confirmed_theft_rate"] == 0.04
    store.close()


# ---- 4. Bulk read equivalence ------------------------------------------------


def test_as_of_bulk_matches_per_entity_as_of(store: SqliteEntityStore) -> None:
    t1 = "2026-01-01T00:00:00+00:00"
    t2 = "2026-03-01T00:00:00+00:00"
    id1 = observe_attributes(
        store, SKU.name, system=SOURCE_ODOO, source_entity="p", source_id="1",
        attributes=sku_attributes("S1", unit_cost=10.0), valid_from=t1, recorded_at=t1,
    ).nosilo_id
    id2 = observe_attributes(
        store, SKU.name, system=SOURCE_ODOO, source_entity="p", source_id="2",
        attributes=sku_attributes("S2", unit_cost=20.0), valid_from=t1, recorded_at=t1,
    ).nosilo_id
    observe_attributes(
        store, SKU.name, system=SOURCE_ODOO, source_entity="p", source_id="1",
        attributes=sku_attributes("S1", unit_cost=15.0), valid_from=t2, recorded_at=t2,
    )

    for probe in ("2026-02-01T00:00:00+00:00", "2026-04-01T00:00:00+00:00"):
        bulk = {v.nosilo_id: v for v in store.as_of_bulk(SKU.name, valid_at=probe, known_at=probe)}
        assert set(bulk) == {id1, id2}
        for nid in (id1, id2):
            single = store.as_of(nid, valid_at=probe, known_at=probe)
            assert single is not None
            assert bulk[nid].version == single.version
            assert bulk[nid].attributes == single.attributes
    assert {v.nosilo_id: v.version for v in store.current_bulk(SKU.name)} == {id1: 2, id2: 1}


# ---- 5. Hypothesis invariants ------------------------------------------------


@given(
    n_skus=st.integers(min_value=1, max_value=12),
    costs=st.lists(st.floats(min_value=1.0, max_value=200.0, allow_nan=False, allow_infinity=False), min_size=12, max_size=12),
)
@settings(max_examples=20)
def test_hypothesis_epistemic_honesty_with_empty_event_store(tmp_path_factory, n_skus: int, costs: list[float]) -> None:
    tmp_path = tmp_path_factory.mktemp("hyp_honest")
    ent_store = SqliteEntityStore(build_scm_registry(), ":memory:")
    st_store = StateStore(tmp_path / "state")
    t0 = "2026-01-01T00:00:00+00:00"
    nids = []
    for i in range(n_skus):
        res = observe_attributes(
            ent_store, SKU.name, system=SOURCE_ODOO, source_entity="p", source_id=str(i),
            attributes=sku_attributes(f"SKU-{i}", unit_cost=round(costs[i], 2)),
            valid_from=t0, recorded_at=t0,
        )
        nids.append(res.nosilo_id)

    signals = read_signals_from_state(st_store, nids, as_of=t0)
    view = project_sku_view(ent_store, as_of=t0, signals_by_id=signals)
    for nid in nids:
        for sig in signals[nid].values():
            assert sig.epistemic_class == "not_measured"
            assert sig.value is None
    assert not np.any(view.has_ira)
    assert not np.any(view.has_book_bias)
    assert not np.any(view.has_shrinkage)
    assert not np.any(view.has_confirmed_theft)
    assert not np.any(view.has_defect_rate)
    assert np.all(np.isnan(view.book_bias_pct))
    ent_store.close()


@given(
    old_code=st.text(alphabet="ABCDEF0123456789", min_size=3, max_size=8),
    new_suffix=st.text(alphabet="XYZ0123456789", min_size=2, max_size=5),
    old_cost=st.floats(min_value=1.0, max_value=100.0, allow_nan=False, allow_infinity=False),
    new_cost=st.floats(min_value=101.0, max_value=200.0, allow_nan=False, allow_infinity=False),
)
@settings(max_examples=20)
def test_hypothesis_bitemporal_replay_stable_after_recode(
    old_code: str, new_suffix: str, old_cost: float, new_cost: float
) -> None:
    new_code = f"{old_code}-{new_suffix}"
    t1 = "2026-01-01T00:00:00+00:00"
    t2 = "2026-06-01T00:00:00+00:00"
    store = SqliteEntityStore(build_scm_registry(), ":memory:")
    r1 = observe_attributes(
        store, SKU.name, system=SOURCE_ODOO, source_entity="p", source_id="1",
        attributes=sku_attributes(old_code, unit_cost=round(old_cost, 2)),
        valid_from=t1, recorded_at=t1,
    )
    snap_before = store.as_of(r1.nosilo_id, valid_at=t1, known_at=t1)
    r2 = observe_attributes(
        store, SKU.name, system=SOURCE_ODOO, source_entity="p", source_id="1",
        attributes=sku_attributes(new_code, unit_cost=round(new_cost, 2)),
        valid_from=t2, recorded_at=t2,
    )
    snap_after = store.as_of(r1.nosilo_id, valid_at=t1, known_at=t1)
    assert r2.nosilo_id == r1.nosilo_id
    assert snap_before == snap_after
    assert snap_after is not None and snap_after.attributes["sku_code"] == old_code
    store.close()


@given(
    oh=st.lists(st.floats(min_value=0.0, max_value=500.0, allow_nan=False, allow_infinity=False), min_size=5, max_size=5),
    rop=st.lists(st.floats(min_value=1.0, max_value=200.0, allow_nan=False, allow_infinity=False), min_size=5, max_size=5),
    add=st.lists(st.floats(min_value=0.0, max_value=50.0, allow_nan=False, allow_infinity=False), min_size=5, max_size=5),
)
@settings(max_examples=20)
def test_hypothesis_dual_role_matches_legacy_detect_events(oh: list[float], rop: list[float], add: list[float]) -> None:
    store = SqliteEntityStore(build_scm_registry(), ":memory:")
    t0 = "2026-01-01T00:00:00+00:00"
    for i in range(5):
        observe_attributes(
            store, SKU.name, system=SOURCE_ODOO, source_entity="p", source_id=str(i),
            attributes=sku_attributes(f"SKU-{i}", unit_cost=10.0),
            valid_from=t0, recorded_at=t0,
        )
    view = project_sku_view(store, as_of=t0)
    # Match order in view.index
    code_to_pos = {f"SKU-{i}": i for i in range(5)}
    perm = [code_to_pos[c] for c in view.index.sku_codes]
    oh_arr = [oh[p] for p in perm]
    rop_arr = [rop[p] for p in perm]
    add_arr = [add[p] for p in perm]

    legacy_rows = [
        {"product_id": view.index.sku_codes[i], "on_hand": oh_arr[i], "reorder_point": rop_arr[i], "avg_daily_demand": add_arr[i]}
        for i in range(5)
    ]
    projected_rows = project_to_legacy_stock_rows(
        view, oh_arr, rop_arr, add_arr, adjust_phantom_inventory=False
    )
    assert detect_events(projected_rows) == detect_events(legacy_rows)
    store.close()


# ---- 6. Six dirty Level 0 ERP dump pathologies -------------------------------


def test_six_dirty_level0_erp_dump_pathologies(store: SqliteEntityStore) -> None:
    as_of = "2026-06-01T00:00:00+00:00"

    # (1) Mid-year recode sharing ERP PK
    id_rec = observe_attributes(
        store, SKU.name, system=SOURCE_ODOO, source_entity="p", source_id="ERP-1",
        attributes=sku_attributes("OLD-100", unit_cost=10.0), valid_from="2026-01-01T00:00:00+00:00",
        recorded_at="2026-01-01T00:00:00+00:00",
    ).nosilo_id
    id_rec2 = observe_attributes(
        store, SKU.name, system=SOURCE_ODOO, source_entity="p", source_id="ERP-1",
        attributes=sku_attributes("NEW-100", unit_cost=10.0), valid_from="2026-04-01T00:00:00+00:00",
        recorded_at="2026-04-01T00:00:00+00:00",
    ).nosilo_id
    assert id_rec == id_rec2
    assert store.historical_aliases(SKU.name, "sku_code")["OLD-100"] == id_rec

    # (2) Two physical SKUs with duplicate sku_code & distinct GTINs
    d1 = observe_attributes(
        store, SKU.name, system=SOURCE_ODOO, source_entity="p", source_id="ERP-2",
        attributes=sku_attributes("SHARED-CODE", gtin="4006381333931", title="A"),
    )
    d2 = observe_attributes(
        store, SKU.name, system=SOURCE_ODOO, source_entity="p", source_id="ERP-3",
        attributes=sku_attributes("SHARED-CODE", gtin="5901234123457", title="B"),
    )
    assert d1.nosilo_id != d2.nosilo_id
    assert any(c.reason == REASON_KEY_COLLISION for c in d2.conflicts)

    # (3) Same SKU as FG at CD and MRO at Plant
    cd = observe_attributes(
        store, LOCATION.name, system=SOURCE_ODOO, source_entity="loc", source_id="CD",
        attributes={"location_code": "CD"},
    ).nosilo_id
    pl = observe_attributes(
        store, LOCATION.name, system=SOURCE_ODOO, source_entity="loc", source_id="PL",
        attributes={"location_code": "PL"},
    ).nosilo_id
    s_cd = observe_sku_site(store, id_rec, cd, system=SOURCE_ODOO, operational_role="FG")
    s_pl = observe_sku_site(store, id_rec, pl, system=SOURCE_ODOO, operational_role="MRO")
    assert s_cd.nosilo_id != s_pl.nosilo_id

    # (4) Massive negative adjustments with UNCLASSIFIED reason never labeled theft
    counts_df = pd.DataFrame([{
        "product_id": "NEW-100", "nosilo_id": id_rec, "system_qty": 100.0, "physical_qty": 70.0,
        "counted_at": "2026-05-15T00:00:00+00:00",
    }])
    adjs_df = pd.DataFrame([{
        "product_id": "NEW-100", "nosilo_id": id_rec, "qty_delta": -30.0,
        "reason_code": "UNCLASSIFIED", "posted_at": "2026-05-10T00:00:00+00:00",
    }])
    shrink = compute_unexplained_shrinkage(counts_df, adjs_df, {id_rec: 300.0}, [id_rec], as_of=as_of)
    theft = compute_confirmed_theft(None, adjs_df, {id_rec: 300.0}, [id_rec], as_of=as_of)
    assert shrink[id_rec].epistemic_class == "inferred_from_variance"
    assert shrink[id_rec].value == pytest.approx(30.0 / 300.0)
    assert theft[id_rec].epistemic_class == "not_measured"
    assert theft[id_rec].value is None

    # (5) Mass migration created_at must NOT populate first_production_date
    attrs_no_prod = sku_attributes("MIG-1", title="Migrated", unit_cost=4.0)
    assert "first_production_date" not in attrs_no_prod
    mig = observe_attributes(
        store, SKU.name, system=SOURCE_ODOO, source_entity="p", source_id="ERP-4",
        attributes=attrs_no_prod, recorded_at="2026-01-01T00:00:00+00:00",
    )
    assert "first_production_date" not in store.current(mig.nosilo_id).attributes

    # (6) Supplier-scoped defect rate (40% vs 0%)
    insp = pd.DataFrame([
        {
            "product_id": "NEW-100", "nosilo_id": id_rec, "supplier_id": "SUP-A",
            "lot_id": "L1", "inspected_qty": 100.0, "rejected_qty": 40.0,
            "inspected_at": "2026-05-01T00:00:00+00:00",
        },
        {
            "product_id": "NEW-100", "nosilo_id": id_rec, "supplier_id": "SUP-B",
            "lot_id": "L2", "inspected_qty": 100.0, "rejected_qty": 0.0,
            "inspected_at": "2026-05-02T00:00:00+00:00",
        },
    ])
    q_a = compute_quality_signals(insp, [id_rec], as_of=as_of, supplier_id="SUP-A")[id_rec][0]
    q_b = compute_quality_signals(insp, [id_rec], as_of=as_of, supplier_id="SUP-B")[id_rec][0]
    assert q_a.value == pytest.approx(0.40)
    assert q_b.value == pytest.approx(0.0)


# ---- 7. Causal helpers & 50,000-SKU SoA scale benchmark ----------------------


def test_causal_coupling_helpers_respect_sample_size_and_cap() -> None:
    oh = effective_on_hand_from_bias(
        np.array([100.0, 100.0]),
        np.array([-0.20, -0.20]),
        np.array([True, True]),
        np.array([1, 3], dtype=np.int32),
        min_samples=2,
    )
    assert oh[0] == pytest.approx(100.0)  # too few samples -> untouched
    assert oh[1] == pytest.approx(80.0)

    gross, esc = gross_order_for_yield(
        np.array([90.0, 100.0]),
        np.array([0.10, 0.70]),
        np.array([True, True]),
        np.array([2, 3], dtype=np.int32),
        min_samples=2,
        max_defect_cap=0.50,
    )
    assert gross[0] == pytest.approx(100.0)
    assert not esc[0]
    assert gross[1] == pytest.approx(100.0)  # capped: escalated instead of blowing up
    assert esc[1]


def test_scale_benchmark_50k_skus_soa_projection(tmp_path) -> None:
    db_path = tmp_path / "skus_50k.sqlite3"
    n_skus = 50_000
    t0 = "2026-01-01T00:00:00+00:00"

    # Seed 50k canonical SKU rows on disk efficiently using the exact entity schema
    boot = SqliteEntityStore(build_scm_registry(), db_path)
    boot.close()

    conn = sqlite3.connect(db_path)
    src_json_tpl = '{"sku_code":{"recorded_at":"2026-01-01T00:00:00+00:00","source":["odoo","product.product","%d"],"trust":1.0,"value":"SKU-%05d"},"unit_cost":{"recorded_at":"2026-01-01T00:00:00+00:00","source":["odoo","product.product","%d"],"trust":1.0,"value":{"__decimal__":"12.50"}}}'
    with conn:
        conn.executemany(
            "INSERT INTO entity (tenant, nosilo_id, entity_type, created_at) VALUES (?,?,?,?)",
            (("default", f"id-{i:05d}", "sku", t0) for i in range(n_skus)),
        )
        conn.executemany(
            "INSERT INTO entity_version (version_id, tenant, nosilo_id, entity_type, version, fields_json, valid_from, recorded_at, change_reason) VALUES (?,?,?,?,?,?,?,?,?)",
            (("v-" + str(i), "default", f"id-{i:05d}", "sku", 1, src_json_tpl % (i, i, i), t0, t0, "") for i in range(n_skus)),
        )
        conn.executemany(
            "INSERT INTO entity_natural_key (tenant, entity_type, key_name, key_value, nosilo_id) VALUES (?,?,?,?,?)",
            (("default", "sku", "sku_code", f"SKU-{i:05d}", f"id-{i:05d}") for i in range(n_skus)),
        )
    conn.close()

    disk_store = SqliteEntityStore(build_scm_registry(), db_path)
    tracemalloc.start()
    t_start = time.perf_counter()
    view = project_sku_view(disk_store, as_of="2026-06-01T00:00:00+00:00")
    elapsed = time.perf_counter() - t_start
    _current_bytes, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    disk_store.close()

    peak_mb = peak_bytes / (1024.0 * 1024.0)
    print(f"\n[50k SoA projection] elapsed={elapsed:.3f}s peak_traced_mb={peak_mb:.1f}MB")
    assert len(view.index.nosilo_ids) == n_skus
    assert view.index.resolve_idx("SKU-49999") is not None
    assert elapsed < 5.0
    assert peak_mb < 150.0
