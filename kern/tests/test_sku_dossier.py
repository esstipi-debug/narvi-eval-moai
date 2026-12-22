"""Phase 2 tests: replenishment cadence, governed SKU dossier, and offline job."""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal

import pandas as pd
import pytest

from jobs import sku_dossier_job
from jobs.inventory_optimization import run as run_inventory
from nosilo_core.access import ALLOW, BUCKET, DROP, INTERNAL, RESTRICTED, Capability, PolicyEngine, Principal, Rule
from nosilo_core.entities import SourceRef, SqliteEntityStore
from src.classification import classify_portfolio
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
from src.sku_dossier import (
    ORTHOGONAL_AXES,
    build_sku_dossier,
    dossier_to_dict,
    render_dossier_markdown,
)
from src.sku_signals import compute_observed_replenishment_cadence
from src.state.store import StateStore
from src.state.system_state import snapshot


def _weekly_demand_frame(
    sku: str, quantities: list[float], *, unit_cost: float = 10.0, offset_weeks: int = 0
) -> pd.DataFrame:
    start = date(2025, 1, 6) + timedelta(weeks=offset_weeks)
    return pd.DataFrame([
        {
            "date": (start + timedelta(weeks=i)).isoformat(),
            "product_id": sku,
            "quantity": q,
            "unit_cost": unit_cost,
            "lead_time_days": 14.0,
        }
        for i, q in enumerate(quantities)
    ])


# ---- 1. Replenishment cadence on SkuRecommendation ---------------------------


def test_inventory_optimization_exposes_replenishment_cadence_and_none_for_unsized() -> None:
    df = pd.concat([
        # Regular smooth SKU -> (s, Q)
        _weekly_demand_frame("REG-1", [20.0, 22.0, 18.0, 21.0] * 4, unit_cost=10.0),
        # Intermittent SKU -> (R, S)
        _weekly_demand_frame("INT-1", [0.0, 0.0, 15.0, 0.0] * 4, unit_cost=10.0),
        # Brand-new recent SKU (last 3 weeks of 16-week span) -> provisional_cover
        _weekly_demand_frame("PROV-1", [10.0, 12.0, 11.0], unit_cost=10.0, offset_weeks=13),
        # Single-period recent SKU (week 15) -> insufficient_history
        _weekly_demand_frame("NEW-1", [10.0], unit_cost=10.0, offset_weeks=15),
    ], ignore_index=True)

    report = run_inventory(df, periods_per_year=52.0)
    by_sku = {r.product_id: r for r in report.recommendations}

    reg = by_sku["REG-1"]
    assert reg.policy_kind == "(s, Q)"
    assert reg.orders_per_year is not None and reg.orders_per_year > 0
    assert reg.replenishment_interval_days is not None
    assert reg.orders_per_year * reg.replenishment_interval_days == pytest.approx(365.0)

    inter = by_sku["INT-1"]
    assert inter.policy_kind == "(R, S)"
    assert inter.orders_per_year == pytest.approx(52.0)
    assert inter.replenishment_interval_days == pytest.approx(365.0 / 52.0)

    prov_sku = by_sku["PROV-1"]
    assert prov_sku.policy_kind == "provisional_cover"
    assert prov_sku.orders_per_year is None
    assert prov_sku.replenishment_interval_days is None

    new_sku = by_sku["NEW-1"]
    assert new_sku.policy_kind == "insufficient_history"
    assert new_sku.orders_per_year is None
    assert new_sku.replenishment_interval_days is None


def test_observed_replenishment_cadence_requires_two_distinct_dates() -> None:
    as_of = "2026-06-01T00:00:00+00:00"
    g0, o0 = compute_observed_replenishment_cadence(None, as_of=as_of)
    assert g0.epistemic_class == "not_measured" and g0.value is None
    assert o0.epistemic_class == "not_measured" and o0.value is None

    g1, o1 = compute_observed_replenishment_cadence(["2026-05-01"], as_of=as_of)
    assert g1.epistemic_class == "not_measured" and g1.value is None

    g2, o2 = compute_observed_replenishment_cadence(
        ["2026-03-01", "2026-03-15", "2026-03-29"], as_of=as_of
    )
    assert g2.epistemic_class == "observed_direct"
    assert g2.value == pytest.approx(14.0)
    assert o2.value == pytest.approx(365.0 / 14.0)


# ---- 2. Full SKU dossier + recoding + conflicts + orthogonal health ----------


def test_build_sku_dossier_composes_all_layers_and_orthogonal_axes(tmp_path) -> None:
    t1 = "2026-01-01T00:00:00+00:00"
    t2 = "2026-04-01T00:00:00+00:00"
    as_of = "2026-06-01T00:00:00+00:00"

    ent_store = SqliteEntityStore(build_scm_registry(), tmp_path / "entities.sqlite3")
    sku_res = observe_attributes(
        ent_store, SKU.name, system=SOURCE_ODOO, source_entity="product.product", source_id="42",
        attributes=sku_attributes(
            "OLD-BRG", gtin="4006381333931", title="Bearing 6205", unit_cost=25.0,
            taxonomy_code="31171504", base_uom="EA", first_production_date="2020-01-15",
        ),
        valid_from=t1, recorded_at=t1,
    )
    observe_attributes(
        ent_store, SKU.name, system=SOURCE_ODOO, source_entity="product.product", source_id="42",
        attributes=sku_attributes("NEW-BRG", title="Bearing 6205", unit_cost=25.0),
        valid_from=t2, recorded_at=t2,
    )
    # Stale excel write creates persisted conflict
    observe_attributes(
        ent_store, SKU.name, system=SOURCE_EXCEL, source_entity="sheet", source_id="r1",
        attributes={"sku_code": "OLD-BRG"}, valid_from=as_of, recorded_at=as_of,
    )
    loc_id = observe_attributes(
        ent_store, LOCATION.name, system=SOURCE_ODOO, source_entity="stock.location", source_id="PL1",
        attributes={"location_code": "PLANTA-1", "name": "Planta Sur"},
        valid_from=t1, recorded_at=t1,
    ).nosilo_id
    observe_sku_site(
        ent_store, sku_res.nosilo_id, loc_id, system=SOURCE_ODOO,
        valid_from=t1, recorded_at=t1,
        operational_role="MRO", criticality_tier="V", downtime_cost_per_hour=1200.0,
    )

    st_store = StateStore(tmp_path / "state")
    snapshot("cycle_counts", pd.DataFrame([{
        "product_id": "NEW-BRG", "nosilo_id": sku_res.nosilo_id, "location_id": loc_id,
        "system_qty": 100.0, "physical_qty": 98.0, "counted_at": "2026-05-15T00:00:00+00:00",
    }]), "1", store=st_store)
    snapshot("quality_inspections", pd.DataFrame([{
        "product_id": "NEW-BRG", "nosilo_id": sku_res.nosilo_id, "location_id": loc_id,
        "lot_id": "L-1", "inspected_qty": 100.0, "rejected_qty": 1.0,
        "inspected_at": "2026-05-18T00:00:00+00:00",
    }]), "1", store=st_store)

    demand_series = [10.0, 40.0, 20.0, 5.0] * 4
    demand_df = _weekly_demand_frame("NEW-BRG", demand_series, unit_cost=25.0)
    inv_report = run_inventory(demand_df, periods_per_year=52.0, on_hand_by_sku={"NEW-BRG": 300.0})
    rec = inv_report.recommendations[0]
    cls = classify_portfolio([{"product_id": "NEW-BRG", "unit_cost": 25.0, "demand": demand_series}])[0]

    dossier = build_sku_dossier(
        "OLD-BRG",  # lookup by historical alias!
        as_of=as_of,
        entity_store=ent_store,
        state_store=st_store,
        location_nosilo_id=loc_id,
        demand_history=demand_series,
        recommendation=rec,
        classification=cls,
        stock_snapshot={"on_hand": 300.0, "daily_demand": 2.5},
        order_dates=["2026-04-01", "2026-04-29", "2026-05-27"],
        financial_inputs={"cogs": 12000.0, "avg_inventory_value": 3000.0, "gross_margin": 4500.0},
    )

    assert dossier.nosilo_id == sku_res.nosilo_id
    assert dossier.sku_code == "NEW-BRG"
    assert dossier.historical_aliases == ("OLD-BRG",)
    assert len(dossier.open_conflicts) == 1
    assert dossier.site_context["operational_role"] == "MRO"
    assert dossier.seasonality is not None and dossier.seasonality.has_seasonality is True
    assert dossier.replenishment["observed_replenishment_interval_days"] == pytest.approx(28.0)
    assert dossier.financials["inventory_turns"] == pytest.approx(4.0)
    assert tuple(ax.axis for ax in dossier.health_axes) == ORTHOGONAL_AXES
    assert sku_dossier_job.verify(dossier) == []

    payload = dossier_to_dict(dossier)
    dumped = json.dumps(payload, allow_nan=False)
    assert "NEW-BRG" in dumped
    md = render_dossier_markdown(dossier)
    assert "# Ficha Técnica de SKU: `NEW-BRG`" in md
    assert "Salud Ortogonal del SKU (5 Ejes)" in md
    ent_store.close()


# ---- 3. Governance: INTERNAL drops theft & buckets cost ----------------------


def test_governed_dossier_drops_theft_and_buckets_cost_below_clearance(tmp_path) -> None:
    policy = PolicyEngine(scm_policy("v1", rules=(Rule(effect=ALLOW, actions=frozenset({"entity.read"})),)))
    ent_store = SqliteEntityStore(build_scm_registry(), tmp_path / "gov.sqlite3", tenant="acme", policy=policy)
    as_of = "2026-06-01T00:00:00+00:00"

    sku_id = observe_attributes(
        ent_store, SKU.name, system=SOURCE_ODOO, source_entity="p", source_id="1",
        attributes=sku_attributes("GOV-1", title="Switch", unit_cost=125.0),
        valid_from=as_of, recorded_at=as_of,
    ).nosilo_id
    loc_id = observe_attributes(
        ent_store, LOCATION.name, system=SOURCE_ODOO, source_entity="l", source_id="W1",
        attributes={"location_code": "CD-1"}, valid_from=as_of, recorded_at=as_of,
    ).nosilo_id
    ent_store.observe(
        SKU_SITE.name,
        SourceRef(SOURCE_SECURITY, "sec", "1"),
        {
            "sku_nosilo_id": sku_id,
            "location_nosilo_id": loc_id,
            "operational_role": "FG",
            "downtime_cost_per_hour": Decimal("400"),
            "confirmed_theft_rate": 0.03,
        },
        valid_from=as_of, recorded_at=as_of,
    )

    st_store = StateStore(tmp_path / "state")
    snapshot("loss_incidents", pd.DataFrame([{
        "product_id": "GOV-1", "nosilo_id": sku_id, "location_id": loc_id,
        "qty_lost": 6.0, "confirmed_cause": "CONFIRMED_THEFT",
        "incident_at": "2026-05-10T00:00:00+00:00",
    }]), "1", store=st_store)

    planner = Principal(id="u1", kind="human", tenant="acme", roles=frozenset({"planner"}))
    internal_cap = Capability(tenant="acme", max_sensitivity=INTERNAL)
    restricted_cap = Capability(tenant="acme", max_sensitivity=RESTRICTED)

    d_int = build_sku_dossier(
        "GOV-1",
        as_of=as_of,
        entity_store=ent_store,
        state_store=st_store,
        location_nosilo_id=loc_id,
        principal=planner,
        capability=internal_cap,
        demand_history=[20.0] * 10,
        stock_snapshot={"on_hand": 100.0, "daily_demand": 2.0},
    )
    assert d_int.withheld["unit_cost"] == BUCKET
    assert d_int.withheld["confirmed_theft_rate"] == DROP
    assert "confirmed_theft_rate" not in d_int.signals
    assert "confirmed_theft_rate" not in render_dossier_markdown(d_int)
    assert "125" not in json.dumps(dossier_to_dict(d_int), allow_nan=False)
    assert sku_dossier_job.verify(d_int) == []

    d_sec = build_sku_dossier(
        "GOV-1",
        as_of=as_of,
        entity_store=ent_store,
        state_store=st_store,
        location_nosilo_id=loc_id,
        principal=planner,
        capability=restricted_cap,
        demand_history=[20.0] * 10,
        stock_snapshot={"on_hand": 100.0, "daily_demand": 2.0},
    )
    assert "confirmed_theft_rate" in d_sec.signals
    assert d_sec.signals["confirmed_theft_rate"].value == pytest.approx(6.0 / 200.0)
    assert sku_dossier_job.verify(d_sec) == []
    ent_store.close()


# ---- 4. Honest degradation on minimal inputs ---------------------------------


def test_minimal_dossier_degrades_to_not_measured_with_zero_invented_numbers(tmp_path) -> None:
    ent_store = SqliteEntityStore(build_scm_registry(), tmp_path / "min.sqlite3")
    t0 = "2026-01-01T00:00:00+00:00"
    observe_attributes(
        ent_store, SKU.name, system=SOURCE_ODOO, source_entity="p", source_id="1",
        attributes=sku_attributes("MIN-1", title="Minimal"),
        valid_from=t0, recorded_at=t0,
    )
    dossier = build_sku_dossier("MIN-1", as_of="2026-06-01T00:00:00+00:00", entity_store=ent_store)
    assert all(ax.status == "not_measured" for ax in dossier.health_axes)
    assert "demand_history" in dossier.missing_inputs
    assert "stock_snapshot" in dossier.missing_inputs
    assert sku_dossier_job.verify(dossier) == []
    ent_store.close()


# ---- 5. End-to-end Level 0 offline job with recoded multi-CSV history --------


def test_sku_dossier_job_end_to_end_stitches_recoded_csv_history(tmp_path) -> None:
    t1 = "2025-01-01T00:00:00+00:00"
    t2 = "2025-04-01T00:00:00+00:00"
    as_of = "2025-06-01T00:00:00+00:00"

    ent_store = SqliteEntityStore(build_scm_registry(), tmp_path / "entities.sqlite3")
    observe_attributes(
        ent_store, SKU.name, system=SOURCE_ODOO, source_entity="p", source_id="42",
        attributes=sku_attributes("LEGACY-9", title="Bomba", unit_cost=30.0),
        valid_from=t1, recorded_at=t1,
    )
    observe_attributes(
        ent_store, SKU.name, system=SOURCE_ODOO, source_entity="p", source_id="42",
        attributes=sku_attributes("CURR-9", title="Bomba", unit_cost=30.0),
        valid_from=t2, recorded_at=t2,
    )

    start = date(2025, 1, 6)
    demand_rows = []
    for i in range(16):
        code = "LEGACY-9" if i < 8 else "CURR-9"
        demand_rows.append({
            "date": (start + timedelta(weeks=i)).isoformat(),
            "product_id": code,
            "quantity": 10.0 + (i % 4) * 5.0,
            "unit_cost": 30.0,
            "lead_time_days": 14.0,
        })
    demand_csv = tmp_path / "demand.csv"
    pd.DataFrame(demand_rows).to_csv(demand_csv, index=False)

    stock_csv = tmp_path / "stock.csv"
    pd.DataFrame([{"product_id": "CURR-9", "on_hand": 45.0, "daily_demand": 2.5}]).to_csv(stock_csv, index=False)

    counts_csv = tmp_path / "counts.csv"
    pd.DataFrame([
        {"product_id": "LEGACY-9", "system_qty": 50.0, "physical_qty": 48.0, "counted_at": "2025-03-15"},
        {"product_id": "CURR-9", "system_qty": 50.0, "physical_qty": 45.0, "counted_at": "2025-05-15"},
    ]).to_csv(counts_csv, index=False)

    orders_csv = tmp_path / "orders.csv"
    pd.DataFrame([
        {"product_id": "LEGACY-9", "order_date": "2025-02-01"},
        {"product_id": "CURR-9", "order_date": "2025-03-03"},
        {"product_id": "CURR-9", "order_date": "2025-04-02"},
    ]).to_csv(orders_csv, index=False)

    inputs = sku_dossier_job.prepare(
        "CURR-9",
        demand_path=demand_csv,
        stock_path=stock_csv,
        counts_path=counts_csv,
        orders_path=orders_csv,
        entity_store=ent_store,
        as_of=as_of,
    )
    dossier = sku_dossier_job.run(inputs)
    assert sku_dossier_job.verify(dossier) == []
    assert dossier.demand_profile["n_periods"] == 16
    assert dossier.replenishment["orders_per_year"] is not None
    assert dossier.replenishment["observed_replenishment_interval_days"] == pytest.approx(30.0)
    assert dossier.signals["book_bias_pct"].sample_size == 2

    out_files = sku_dossier_job.write_deliverable(dossier, tmp_path / "out")
    assert out_files["json"].exists()
    assert out_files["markdown"].exists()
    parsed = json.loads(out_files["json"].read_text(encoding="utf-8"))
    assert parsed["sku_code"] == "CURR-9"
    ent_store.close()
