"""Fail-first regression suite for the 5-tool negative-quantity QA gate and disclosure."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from jobs import (
    abc_xyz_job,
    ddmrp_job,
    deliverables,
    excess_obsolete_job,
    forecast_job,
    intake,
    inventory_deliverable,
    inventory_optimization,
    qa,
)
from nosilo_core import llm
from scm_agent import tool_options, tools
from scm_agent.orchestrator import STATUS_QA_FAILED, Orchestrator


def _inventory_df(n_rows: int, n_negative: int, *, net_negative_sku: bool = False) -> pd.DataFrame:
    dates = pd.date_range("2026-01-05", periods=n_rows, freq="W")
    skus = [f"SKU-{i % 2}" for i in range(n_rows)]
    qtys = [100.0] * n_rows
    for idx in range(n_negative):
        qtys[idx] = -5.0
    if net_negative_sku:
        skus[-1] = "SKU-NETNEG"
        qtys[-1] = -250.0
    return pd.DataFrame(
        {
            "date": [d.strftime("%Y-%m-%d") for d in dates],
            "product_id": skus,
            "quantity": qtys,
            "unit_cost": [10.0] * n_rows,
        }
    )


def test_inventory_optimization_blocks_material_negative_flow_in_orchestrator(tmp_path: Path) -> None:
    # 5 of 100 rows negative = 5.0% (> 2% threshold) -> must fail QA and write zero deliverables.
    csv_path = tmp_path / "inv_material_neg.csv"
    _inventory_df(100, 5).to_csv(csv_path, index=False)

    demand, quality = intake.prepare_tracked(str(csv_path))
    report = inventory_optimization.run(demand, intake_quality=quality)
    issues = qa.verify(report)
    assert issues, "material negative flow (>2%) must trigger qa.verify() failure"

    orch = Orchestrator(registry=tools.build_default_registry(), provider=llm.RulesFallback())
    res = orch.run(
        "optimize inventory policy and reorder point",
        data_path=str(csv_path),
        client="Acme",
        out_dir=tmp_path / "out",
        overrides={"holding_rate": 0.25, "service_level": 0.95},
    )
    assert res.status == STATUS_QA_FAILED
    assert res.deliverables == {}
    assert res.qa_issues


def test_inventory_optimization_discloses_immaterial_returns_without_blocking(tmp_path: Path) -> None:
    # 1 of 100 rows negative = 1.0% (<= 2% threshold), all SKUs remain net-positive.
    csv_path = tmp_path / "inv_immaterial_neg.csv"
    _inventory_df(100, 1).to_csv(csv_path, index=False)

    demand, quality = intake.prepare_tracked(str(csv_path))
    report = inventory_optimization.run(demand, intake_quality=quality)
    assert qa.verify(report) == []

    md_path = deliverables.write_report_md(report, tmp_path / "report.md", client="Acme")
    md_text = md_path.read_text(encoding="utf-8")
    assert "were not reinterpreted" in md_text

    deck = inventory_deliverable.build(report, client="Acme")
    assert any("were not reinterpreted" in ds.source or "were not reinterpreted" in ds.field for ds in deck.data_sources)

    guided = tool_options.inventory_options(report)
    assert any("were not reinterpreted" in r.description for r in guided.residuals)


def test_abc_xyz_blocks_net_negative_sku_and_material_flow_but_discloses_immaterial(tmp_path: Path) -> None:
    # Net-negative SKU (100, 100, 100, -300 -> net 0; add -100 -> net -100; plus 100/100/100/-300 case).
    rows = [
        {"product_id": "A", "quantity": 100.0, "unit_cost": 50.0},
        {"product_id": "A", "quantity": 100.0, "unit_cost": 50.0},
        {"product_id": "A", "quantity": 100.0, "unit_cost": 50.0},
        {"product_id": "A", "quantity": -350.0, "unit_cost": 50.0},
        {"product_id": "B", "quantity": 20.0, "unit_cost": 5.0},
        {"product_id": "B", "quantity": 20.0, "unit_cost": 5.0},
    ]
    csv_net = tmp_path / "abc_net_neg.csv"
    pd.DataFrame(rows).to_csv(csv_net, index=False)
    items_net = abc_xyz_job.prepare(str(csv_net), {})
    report_net = abc_xyz_job.run(items_net)
    assert abc_xyz_job.verify(report_net), "net-negative SKU must fail abc_xyz_job.verify()"

    # Immaterial returns: 1 negative of 60 rows = 1.67%, net positive.
    imm_rows = [{"product_id": "A", "quantity": 100.0, "unit_cost": 50.0} for _ in range(59)]
    imm_rows.append({"product_id": "A", "quantity": -5.0, "unit_cost": 50.0})
    csv_imm = tmp_path / "abc_imm.csv"
    pd.DataFrame(imm_rows).to_csv(csv_imm, index=False)
    items_imm = abc_xyz_job.prepare(str(csv_imm), {})
    report_imm = abc_xyz_job.run(items_imm)
    assert abc_xyz_job.verify(report_imm) == []
    deck = abc_xyz_job.build_deck(report_imm)
    assert "were not reinterpreted" in deck.residual
    opts = tool_options.abc_xyz_options(report_imm)
    assert any("were not reinterpreted" in r.description for r in opts.residuals)


def test_forecast_counts_negatives_before_clip_and_gates_or_discloses(tmp_path: Path) -> None:
    # 5 negative rows out of 30 -> 16.7% (> 2%), must fail QA instead of silently clipping to 0.
    df_mat = pd.DataFrame(
        {
            "sku": ["SKU-F1"] * 30,
            "period": list(range(30)),
            "demand": ([50.0] * 25) + ([-40.0] * 5),
        }
    )
    csv_mat = tmp_path / "fc_mat.csv"
    df_mat.to_csv(csv_mat, index=False)
    payload_mat = forecast_job.prepare(str(csv_mat), {})
    report_mat = forecast_job.run(payload_mat)
    assert forecast_job.verify(report_mat), "material negative flow must fail forecast_job.verify() before clip"

    # Immaterial: 1 negative row in 60 = 1.67%, net positive.
    df_imm = pd.DataFrame(
        {
            "sku": ["SKU-F1"] * 60,
            "period": list(range(60)),
            "demand": ([50.0] * 59) + [-2.0],
        }
    )
    csv_imm = tmp_path / "fc_imm.csv"
    df_imm.to_csv(csv_imm, index=False)
    payload_imm = forecast_job.prepare(str(csv_imm), {})
    report_imm = forecast_job.run(payload_imm)
    assert forecast_job.verify(report_imm) == []
    deck = forecast_job.build_deck(report_imm)
    assert "were not reinterpreted" in deck.residual
    opts = tool_options.forecast_options(report_imm)
    assert any("were not reinterpreted" in r.description for r in opts.residuals)


def test_excess_obsolete_rejects_any_negative_on_hand_level(tmp_path: Path) -> None:
    df = pd.DataFrame(
        {
            "product_id": ["BAD-LVL", "OK-1"],
            "on_hand": [-500.0, 100.0],
            "daily_demand": [5.0, 5.0],
            "unit_cost": [10.0, 10.0],
            "days_since_last_sale": [10, 10],
        }
    )
    csv_path = tmp_path / "eo_neg.csv"
    df.to_csv(csv_path, index=False)
    payload = excess_obsolete_job.prepare(str(csv_path), {})
    report = excess_obsolete_job.run(payload)
    issues = excess_obsolete_job.verify(report)
    assert issues, "any negative on_hand (kind=level) must fail excess_obsolete_job.verify()"


def test_ddmrp_rejects_negative_adu_dlt_and_flags_negative_on_hand_level(tmp_path: Path) -> None:
    df_bad_adu = pd.DataFrame(
        {
            "part_id": ["P-NEG"],
            "adu": [-3.0],
            "dlt": [5.0],
            "on_hand": [10.0],
        }
    )
    with pytest.raises(ValueError, match="P-NEG"):
        ddmrp_job.run(ddmrp_job.prepare_records(df_bad_adu))

    df_neg_oh = pd.DataFrame(
        {
            "part_id": ["P1"],
            "adu": [10.0],
            "dlt": [5.0],
            "on_hand": [-25.0],
        }
    )
    csv_path = tmp_path / "ddmrp_neg_oh.csv"
    df_neg_oh.to_csv(csv_path, index=False)
    payload = ddmrp_job.prepare(str(csv_path), {})
    report = ddmrp_job.run(payload)
    issues = ddmrp_job.verify(report)
    assert issues, "negative on_hand stock level in DDMRP must fail ddmrp_job.verify()"
