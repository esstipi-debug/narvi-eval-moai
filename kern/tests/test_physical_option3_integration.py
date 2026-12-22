"""Integration tests for Option 3: 3D Warehouse Bridge, Webapp Showcase, CLI & scm_agent physical_audit."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from nosilo_core import llm
from nosilo_core.guided import HANDOFF, OPTIONS, passed_guided, verify_guided
from scm_agent import intent, tools
from scm_agent.orchestrator import Orchestrator
from scripts import trunk_demo
from webapp import physical_showcase, trunk_demo_bundle, trunk_demo_ui

NODE = shutil.which("node")


def test_3d_warehouse_bridge_compiles_non_fungible_zones_for_l3() -> None:
    zones_3d, meta = physical_showcase.build_3d_warehouse_bridge()
    assert meta["location_id"] == "WH-3D-1"
    assert meta["racks_count"] == 3
    assert meta["slots_count"] == 60
    assert len(zones_3d) == 3

    by_id = {z["zone_id"]: z for z in meta["zones"]}
    assert set(by_id) == {"DRY_RELEASED", "CHILLED_RELEASED", "DRY_RELEASED_HAZMAT"}
    assert by_id["DRY_RELEASED"]["free_positions"] == 15
    assert by_id["CHILLED_RELEASED"]["slot_max_weight_kg"] in ("1100", "1100.0")
    assert by_id["CHILLED_RELEASED"]["bay_max_weight_kg"] in ("4000", "4000.0")
    assert by_id["CHILLED_RELEASED"]["overflow_3pl_cost_pallet_day_e6"] == 3_000_000
    assert by_id["DRY_RELEASED_HAZMAT"]["hazmat_only"] is True
    assert by_id["DRY_RELEASED_HAZMAT"]["free_ground_positions"] == 5


def test_demo_bundle_exposes_physical_showcase_fixtures_abc_and_determinism(tmp_path: Path) -> None:
    r1, env1, vault1 = trunk_demo_bundle.build_demo_bundle(seed=20261123)
    r2, env2, vault2 = trunk_demo_bundle.build_demo_bundle(seed=20261123)
    assert r1 == r2
    assert env1 == env2
    assert len(env1) == 2

    ps = r1["physical_showcase"]
    assert ps["all_conservation_zero"] is True
    assert ps["summary_kpis"]["fixtures_count"] == 3
    assert ps["summary_kpis"]["port_demurrage_e6"] == 1_965_000_000
    assert ps["summary_kpis"]["intermodal_cliffs_detected"] == 1
    assert ps["summary_kpis"]["broker_handoffs_required"] == 2

    by_fx = {f["fixture_id"]: f for f in ps["fixtures"]}
    assert by_fx["FIXTURE-A"]["door_check_binding"] == "DOOR_APERTURE_CAP"
    assert by_fx["FIXTURE-A"]["l6_status"] == "VIOLATIONS"
    assert by_fx["FIXTURE-A"]["broker_handoff"]["required"] is True
    assert by_fx["FIXTURE-A"]["conservation_delta_e6"] == 0

    assert by_fx["FIXTURE-B"]["uses_3d_warehouse_bridge"] is True
    assert by_fx["FIXTURE-B"]["added_pallets"] == 24
    assert by_fx["FIXTURE-B"]["binding_constraint"] == "INTERMODAL_ROAD_WEIGH_OUT"
    assert by_fx["FIXTURE-B"]["port_demurrage_e6"] == 1_965_000_000
    assert by_fx["FIXTURE-B"]["hat_transporte_triggered"] is True
    assert by_fx["FIXTURE-B"]["l3_status"] == "VIOLATIONS"

    assert by_fx["FIXTURE-C"]["c1_regime"] == "SIMPLIFIED_LOW_VALUE_LE_500"
    assert by_fx["FIXTURE-C"]["c1_ad_valorem_e6"] == 0
    assert by_fx["FIXTURE-C"]["c3_dimensional_binding"] == "DIMENSIONAL_CAP"
    assert by_fx["FIXTURE-C"]["broker_handoff"]["required"] is True

    out1 = tmp_path / "run1"
    out2 = tmp_path / "run2"
    trunk_demo_bundle.write_trunk_demo_outputs(out1, r1, env1, vault=vault1)
    trunk_demo_bundle.write_trunk_demo_outputs(out2, r2, env2, vault=vault2)
    for fname in ("trunk_demo.json", "trunk_demo.md", "trunk_demo.html", "events.jsonl"):
        assert (out1 / fname).read_bytes() == (out2 / fname).read_bytes()
    html_txt = (out1 / "trunk_demo.html").read_text(encoding="utf-8")
    md_txt = (out1 / "trunk_demo.md").read_text(encoding="utf-8")
    assert "http://" not in html_txt and "https://" not in html_txt
    assert "Puente Bodega 3D" in html_txt
    assert "FIXTURE-B" in md_txt and "INTERMODAL_ROAD_WEIGH_OUT" in md_txt


@pytest.mark.skipif(NODE is None, reason="JavaScript cockpit rendering check requires node")
def test_ui_renders_physical_3d_showcase_and_orb_answers_without_breaking_tour(tmp_path: Path) -> None:
    report, _env, _v = trunk_demo_bundle.build_demo_bundle(seed=20261123)
    js_script = (
        "var window = {};\n"
        "var Element = function () {};\n"
        "var HTMLInputElement = function () {};\n"
        "var HTMLTextAreaElement = function () {};\n"
        "var navigator = {};\n"
        "var document = { getElementById: function () { return null; }, addEventListener: function () {}, querySelectorAll: function () { return []; } };\n"
        + trunk_demo_ui._ui_js_translations()
        + trunk_demo_ui._ui_js_tour()
        + trunk_demo_ui._ui_js_state()
        + trunk_demo_ui._ui_js_sunburst_geometry()
        + trunk_demo_ui._ui_js_orb_guide()
        + trunk_demo_ui._ui_js_level0_events().split("  var pendingLaws")[0]
        + "\nREPORT = "
        + json.dumps(report)
        + ";\nTOUR_STEPS = buildTourSteps(REPORT);\n"
        + "var res = {"
        + "  steps: TOUR_STEPS.length,"
        + "  orb: answerOrbQuestion('que pasa con el demurrage LFD, puente 3d y precipicio intermodal?'),"
        + "  html: renderTabNivel0(),"
        + "  branches: buildSunburstTree()"
        + "};\nprocess.stdout.write(JSON.stringify(res));\n})();\n"
    )
    js_file = tmp_path / "ui_check.js"
    js_file.write_text(js_script, encoding="utf-8")
    proc = subprocess.run([NODE, str(js_file)], capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["steps"] == 6
    assert "WH-3D-1" in payload["orb"]["text"]
    assert "1,965.00" in payload["orb"]["text"]
    assert "physical-3d-bridge-card" in payload["html"]
    assert "INTERMODAL_ROAD_WEIGH_OUT" in payload["html"]
    n0_branch = next(b for b in payload["branches"] if b["id"] == "nivel0")
    assert any(c["label"] == "Fisica 3D" for c in n0_branch["children"])


def test_cold_csv_cli_accepts_physical_input_flag(tmp_path: Path) -> None:
    stock_csv = tmp_path / "stock.csv"
    demand_csv = tmp_path / "demand.csv"
    phys_dir = tmp_path / "phys"
    phys_dir.mkdir()
    stock_csv.write_text("product_id,on_hand,daily_demand,unit_cost\nSKU-1,100,5,10\n", encoding="utf-8")
    demand_csv.write_text("date,product_id,quantity,price,unit_cost\n2026-10-01,SKU-1,50,15,10\n2026-10-10,SKU-1,50,15,10\n", encoding="utf-8")
    (phys_dir / "packaging.csv").write_text(
        "sku_id,unit_net_weight_kg,unit_gross_weight_kg,units_per_case,case_length_mm,case_width_mm,case_height_mm,case_tare_kg,ti,hi,order_qty\n"
        "SKU-1,1.0,1.05,10,400,300,250,0.4,8,4,80\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "cli_out"
    rc = trunk_demo.main([
        "--stock", str(stock_csv),
        "--demand", str(demand_csv),
        "--physical-input", str(phys_dir),
        "--out", str(out_dir),
    ])
    assert rc == 0
    rep = json.loads((out_dir / "trunk_demo.json").read_text(encoding="utf-8"))
    assert rep["physical_audit"] is not None
    assert rep["physical_audit"]["domain_statuses"]["packaging"] == "EVALUATED"
    assert rep["physical_audit"]["conservation_delta_e6"] == 0
    md_txt = (out_dir / "trunk_demo.md").read_text(encoding="utf-8")
    assert "Auditoria Forense Fisica Nivel 0" in md_txt


def test_scm_agent_routes_and_runs_physical_audit_with_broker_handoff(tmp_path: Path) -> None:
    reg = tools.build_default_registry()
    classified = intent.classify(
        "run a physical audit checking packaging spec honeycombing, ds 158 intermodal cliff and customs clock demurrage lfd",
        reg,
        llm.RulesFallback(),
    )
    assert classified.job_type == "physical_audit"

    data_dir = tmp_path / "l0_comex"
    data_dir.mkdir()
    (data_dir / "packaging.csv").write_text(
        "sku_id,unit_net_weight_kg,unit_gross_weight_kg,units_per_case,case_length_mm,case_width_mm,case_height_mm,case_tare_kg,ti,hi,order_qty\n"
        "SKU-C3,1.0,1.05,10,400,300,250,0.4,8,4,100\n",
        encoding="utf-8",
    )
    (data_dir / "comex.csv").write_text(
        "shipment_id,sku_id,mode,incoterm,currency,qty,invoice_unit_price,international_freight,international_insurance,gross_weight_kg,volume_m3,hs_code,clearance_week\n"
        "SH-DIN-1,SKU-C3,FCL,FOB,USD,100,45,600,80,1050,6.0,8471.30,1\n",
        encoding="utf-8",
    )

    orch = Orchestrator(registry=reg, provider=llm.RulesFallback(), clients_root=None)
    res = orch.run(
        "run a physical audit for this comex shipment",
        data_path=str(data_dir),
        job_type="physical_audit",
        overrides={"unknown_param_xyz": 123},
        out_dir=str(tmp_path / "out_comex"),
    )
    assert res.status == "ok", f"unexpected status={res.status} qa={res.qa_issues} clar={res.clarifications}"
    assert "unknown_param_xyz" in res.ignored_params
    assert res.report.conservation_delta_e6 == 0
    assert res.guided is not None
    assert res.guided.status == HANDOFF
    assert len(res.guided.options) >= 2
    assert any("Agente de Aduanas" in h.title for h in res.guided.handoffs)
    assert verify_guided(res.guided) == []
    assert Path(res.deliverables["json"]).exists()
    assert Path(res.deliverables["deck_report"]).exists()


def test_scm_agent_physical_audit_options_without_comex_and_degraded_garbage(tmp_path: Path) -> None:
    data_dir = tmp_path / "l0_pkg_only"
    data_dir.mkdir()
    (data_dir / "packaging.csv").write_text(
        "sku_id,unit_net_weight_kg,unit_gross_weight_kg,units_per_case,case_length_mm,case_width_mm,case_height_mm,case_tare_kg,ti,hi,order_qty\n"
        "SKU-P1,1.0,1.05,10,400,300,250,0.4,8,4,160\n",
        encoding="utf-8",
    )
    orch = Orchestrator(registry=tools.build_default_registry(), provider=llm.RulesFallback(), clients_root=None)
    res = orch.run(
        "physical audit packaging spec",
        data_path=str(data_dir),
        job_type="physical_audit",
        out_dir=str(tmp_path / "out_pkg"),
    )
    assert res.status == "ok"
    assert res.guided is not None
    assert res.guided.status == OPTIONS
    assert len(res.guided.options) >= 2
    assert passed_guided(res.guided) is True
    assert len(res.guided.residuals) >= 1

    bad = tmp_path / "wrong.csv"
    bad.write_text("foo,bar\n1,2\n", encoding="utf-8")
    res_bad = orch.run("physical audit", data_path=str(bad), job_type="physical_audit", out_dir=str(tmp_path / "out_bad"))
    assert res_bad.status in ("needs_data", "qa_failed")
