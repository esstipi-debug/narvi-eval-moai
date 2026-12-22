"""Integration tests connecting live governed SkuDossier records to ScmOntology."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from jobs.inventory_optimization import run as run_inventory  # noqa: E402
from nosilo_core.access import ALLOW, BUCKET, DROP, INTERNAL, Capability, PolicyEngine, Principal, Rule  # noqa: E402
from nosilo_core.entities import SourceRef, SqliteEntityStore  # noqa: E402
from scm_agent.orchestrator import Orchestrator  # noqa: E402
from scm_agent.sku_ontology_bridge import (  # noqa: E402
    analyze_sku_dossier,
    render_enriched_dossier_markdown,
)
from scripts import query_scm_ontology  # noqa: E402
from src.entities import (  # noqa: E402
    LOCATION,
    SKU,
    SKU_SITE,
    SOURCE_ODOO,
    SOURCE_SECURITY,
    build_scm_registry,  # noqa: E402
    observe_attributes,
    scm_policy,
    sku_attributes,
)
from src.sku_dossier import build_sku_dossier  # noqa: E402
from src.state.store import StateStore  # noqa: E402
from src.state.system_state import snapshot  # noqa: E402


def _weekly_demand(sku: str, quantities: list[float], *, unit_cost: float = 15.0) -> pd.DataFrame:
    return pd.DataFrame([
        {
            "date": f"2026-01-{i + 1:02d}",
            "product_id": sku,
            "quantity": q,
            "unit_cost": unit_cost,
            "lead_time_days": 14.0,
        }
        for i, q in enumerate(quantities)
    ])


def test_unmeasured_ira_triggers_epistemic_assumption_warning() -> None:
    series = [20.0, 22.0, 19.0, 21.0] * 4
    df = _weekly_demand("SKU-NO-COUNT", series)
    rec = run_inventory(df, periods_per_year=52.0, on_hand_by_sku={"SKU-NO-COUNT": 60.0}).recommendations[0]
    dossier = build_sku_dossier(
        "SKU-NO-COUNT",
        as_of="2026-06-01T00:00:00+00:00",
        demand_history=series,
        recommendation=rec,
        stock_snapshot={"on_hand": 60.0, "daily_demand": 3.0},
    )

    overlay = analyze_sku_dossier(dossier)
    model_ids = {m_id for m_id, _ in overlay.active_models}
    assert "knowledge::reorder_point" in model_ids
    assert "knowledge::safety_stock" in model_ids
    assert "knowledge::economic_order_quantity" in model_ids

    unverified = [u for u in overlay.unverified_assumptions if u.assumed_id == "knowledge::inventory_record_accuracy"]
    assert unverified and all(u.status == "not_measured" for u in unverified)

    narvi_ids = {b.narvi_id for _, b in overlay.narvi_warnings}
    assert {"LAW_1", "LAW_5", "RECONCILIATION"} <= narvi_ids
    assert any(to.other_id == "knowledge::working_capital" for _, to in overlay.tradeoffs)


def test_violated_ira_lumpy_stockout_triggers_full_diagnosis(tmp_path) -> None:
    st_store = StateStore(tmp_path / "state_violated")
    snapshot(
        "cycle_counts",
        pd.DataFrame([
            {
                "product_id": "SKU-LUMPY",
                "system_qty": 100.0,
                "physical_qty": 80.0,
                "counted_at": "2026-05-15T00:00:00+00:00",
            },
        ]),
        "1",
        store=st_store,
    )

    lumpy_series = [0.0, 0.0, 45.0, 0.0, 0.0, 0.0, 2.0, 0.0, 0.0, 0.0, 60.0, 0.0]
    df = _weekly_demand("SKU-LUMPY", lumpy_series)
    rec = run_inventory(df, periods_per_year=52.0, on_hand_by_sku={"SKU-LUMPY": 1.0}).recommendations[0]
    dossier = build_sku_dossier(
        "SKU-LUMPY",
        as_of="2026-06-01T00:00:00+00:00",
        state_store=st_store,
        demand_history=lumpy_series,
        recommendation=rec,
        stock_snapshot={"on_hand": 1.0, "reorder_point": 25.0, "daily_demand": 2.0},
    )

    overlay = analyze_sku_dossier(dossier)
    path_ids = {d.pathology_id for d in overlay.active_pathologies}
    assert {"knowledge::stockout", "knowledge::intermittent_demand", "knowledge::forecast_error"} <= path_ids

    mitigators = {m for d in overlay.active_pathologies for m in d.mitigated_by}
    assert "knowledge::crostons_method" in mitigators or "knowledge::sbc_classification" in mitigators

    violated_ira = [
        u for u in overlay.unverified_assumptions
        if u.assumed_id == "knowledge::inventory_record_accuracy" and u.status == "violated"
    ]
    assert violated_ira

    narvi_ids = {b.narvi_id for _, b in overlay.narvi_warnings}
    assert "LAW_5" in narvi_ids


def test_governed_dossier_never_leaks_dropped_fields(tmp_path) -> None:
    policy = PolicyEngine(scm_policy("v1", rules=(Rule(effect=ALLOW, actions=frozenset({"entity.read"})),)))
    ent_store = SqliteEntityStore(build_scm_registry(), tmp_path / "gov_ont.sqlite3", tenant="acme", policy=policy)
    as_of = "2026-06-01T00:00:00+00:00"

    sku_id = observe_attributes(
        ent_store, SKU.name, system=SOURCE_ODOO, source_entity="p", source_id="1",
        attributes=sku_attributes("GOV-ONT-1", title="Valve", unit_cost=987.65),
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
            "confirmed_theft_rate": 0.04,
        },
        valid_from=as_of, recorded_at=as_of,
    )

    st_store = StateStore(tmp_path / "state_gov")
    snapshot(
        "loss_incidents",
        pd.DataFrame([
            {
                "product_id": "GOV-ONT-1",
                "nosilo_id": sku_id,
                "location_id": loc_id,
                "qty_lost": 8.0,
                "confirmed_cause": "CONFIRMED_THEFT",
                "incident_at": "2026-05-10T00:00:00+00:00",
            }
        ]),
        "1",
        store=st_store,
    )

    planner = Principal(id="u1", kind="human", tenant="acme", roles=frozenset({"planner"}))
    internal_cap = Capability(tenant="acme", max_sensitivity=INTERNAL)
    dossier = build_sku_dossier(
        "GOV-ONT-1",
        as_of=as_of,
        entity_store=ent_store,
        state_store=st_store,
        location_nosilo_id=loc_id,
        principal=planner,
        capability=internal_cap,
        demand_history=[20.0] * 12,
        stock_snapshot={"on_hand": 100.0, "daily_demand": 2.0, "reorder_point": 30.0},
    )
    assert dossier.withheld["unit_cost"] == BUCKET
    assert dossier.withheld["confirmed_theft_rate"] == DROP

    overlay = analyze_sku_dossier(dossier)
    payload_str = json.dumps(overlay.to_dict(), allow_nan=False)
    md = render_enriched_dossier_markdown(dossier, overlay)
    assert "987.65" not in payload_str and "987.65" not in md
    assert "confirmed_theft" not in payload_str and "confirmed_theft" not in md
    assert "## Lectura Ontológica (SCM × NARVI)" in md
    ent_store.close()


def test_perishable_dead_stock_activates_cold_chain_and_perishables_module(tmp_path) -> None:
    ent_store = SqliteEntityStore(build_scm_registry(), tmp_path / "perish.sqlite3")
    as_of = "2026-06-01T00:00:00+00:00"
    observe_attributes(
        ent_store, SKU.name, system=SOURCE_ODOO, source_entity="p", source_id="9",
        attributes=sku_attributes("COLD-9", title="Vaccine Vial Cold Chain", unit_cost=40.0),
        valid_from=as_of, recorded_at=as_of,
    )
    series = [10.0] * 12
    df = _weekly_demand("COLD-9", series, unit_cost=40.0)
    rec = run_inventory(df, periods_per_year=52.0, on_hand_by_sku={"COLD-9": 500.0}).recommendations[0]
    dossier = build_sku_dossier(
        "COLD-9",
        as_of=as_of,
        entity_store=ent_store,
        demand_history=series,
        recommendation=rec,
        stock_snapshot={"on_hand": 500.0, "daily_demand": 0.5, "days_since_last_sale": 240.0},
    )
    overlay = analyze_sku_dossier(dossier)
    path_ids = {d.pathology_id for d in overlay.active_pathologies}
    assert {
        "knowledge::expected_overstock",
        "knowledge::expired_stockpile_inventory",
        "knowledge::spoilage_and_spill",
    } <= path_ids
    assert "src/perishables.py" in overlay.kern_modules
    assert any(b.narvi_id == "DOM_HEALTH" for _, b in overlay.narvi_warnings)
    ent_store.close()


def test_orchestrator_diagnose_sku_dossier_and_cli_brief(capsys) -> None:
    series = [15.0, 18.0, 14.0, 16.0] * 4
    df = _weekly_demand("ORCH-1", series)
    rec = run_inventory(df, periods_per_year=52.0, on_hand_by_sku={"ORCH-1": 40.0}).recommendations[0]
    dossier = build_sku_dossier(
        "ORCH-1",
        as_of="2026-06-01T00:00:00+00:00",
        demand_history=series,
        recommendation=rec,
        stock_snapshot={"on_hand": 40.0, "daily_demand": 2.0},
    )

    orch = Orchestrator()
    overlay = orch.diagnose_sku_dossier(dossier)
    assert overlay.sku_code == "ORCH-1"
    assert overlay.unverified_assumptions

    rc = query_scm_ontology.main(["--brief", "intermittent spares with low IRA"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "Brief Ontological Context" in out
    assert "Matched concepts:" in out
