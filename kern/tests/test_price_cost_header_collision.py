"""Fail-first tests for fail-closed disambiguation of unit_cost vs selling price headers."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from jobs import intake, intake_scan_job, pricing
from nosilo_core import llm
from scm_agent import tools
from scm_agent.orchestrator import Orchestrator


@pytest.mark.parametrize("ambig_col", ["precio", "precio_unitario", "unit_price", "preco"])
def test_detect_columns_refuses_ambiguous_money_header_without_override(ambig_col: str) -> None:
    df = pd.DataFrame(
        {
            "date": ["2026-01-05"],
            "sku": ["SKU-1"],
            "qty": [10],
            ambig_col: [25.0],
        }
    )
    m = intake.detect_columns(df)
    assert "unit_cost" not in m.mapping
    assert "price" not in m.mapping
    assert ambig_col in m.ambiguous_money_columns


def test_detect_columns_allows_explicit_override_on_ambiguous_header() -> None:
    df = pd.DataFrame(
        {
            "date": ["2026-01-05"],
            "sku": ["SKU-1"],
            "qty": [10],
            "precio": [25.0],
        }
    )
    m = intake.detect_columns(df, overrides={"unit_cost": "precio"})
    assert m.mapping["unit_cost"] == "precio"
    assert m.ambiguous_money_columns == ()


def test_detect_columns_never_maps_selling_price_headers_to_unit_cost() -> None:
    for sell_col in ("sell_price", "price", "precio_venta", "pvp"):
        df = pd.DataFrame({"date": ["2026-01-05"], "sku": ["SKU-1"], "qty": [10], sell_col: [30.0]})
        m = intake.detect_columns(
            df,
            required=("date", "product_id", "quantity"),
            optional=("unit_cost", "price"),
        )
        assert "unit_cost" not in m.mapping
        assert m.mapping.get("price") == sell_col


def test_intake_scan_maps_selling_price_to_price_and_blocks_ambiguous_precio(tmp_path: Path) -> None:
    d_sell = tmp_path / "sell"
    d_sell.mkdir()
    pd.DataFrame(
        {
            "date": ["2026-01-05"] * 10,
            "sku": [f"SKU-{i}" for i in range(10)],
            "qty": [12] * 10,
            "precio_venta": [19.5] * 10,
        }
    ).to_csv(d_sell / "ventas.csv", index=False)

    scan_sell = intake_scan_job.run(intake_scan_job.prepare(str(d_sell)))
    verdicts_sell = {v.tool_key: v for v in scan_sell.verdicts}
    assert verdicts_sell["pricing"].state in ("verde", "amarillo")
    assert "price" not in verdicts_sell["pricing"].missing_required

    d_amb = tmp_path / "ambig"
    d_amb.mkdir()
    pd.DataFrame(
        {
            "date": ["2026-01-05"] * 10,
            "sku": [f"SKU-{i}" for i in range(10)],
            "qty": [12] * 10,
            "precio": [19.5] * 10,
        }
    ).to_csv(d_amb / "ventas.csv", index=False)
    scan_amb = intake_scan_job.run(intake_scan_job.prepare(str(d_amb)))
    verdicts_amb = {v.tool_key: v for v in scan_amb.verdicts}
    assert verdicts_amb["pricing"].state == "rojo"
    assert "price" in verdicts_amb["pricing"].missing_required


def test_prepare_pricing_accepts_selling_price_and_rejects_ambiguous_precio_fail_closed(tmp_path: Path) -> None:
    csv_amb = tmp_path / "amb_pricing.csv"
    pd.DataFrame(
        {
            "date": ["2026-01-05", "2026-01-12", "2026-01-19", "2026-01-26"],
            "sku": ["A", "A", "A", "A"],
            "qty": [100, 90, 80, 70],
            "precio": [10.0, 11.0, 12.0, 13.0],
        }
    ).to_csv(csv_amb, index=False)

    with pytest.raises(ValueError, match="ambiguous|column_overrides|precio"):
        pricing.prepare_pricing(csv_amb)

    df_override = pricing.prepare_pricing(csv_amb, overrides={"price": "precio"})
    assert len(df_override) == 4

    csv_sell = tmp_path / "sell_pricing.csv"
    pd.DataFrame(
        {
            "date": ["2026-01-05", "2026-01-12", "2026-01-19", "2026-01-26"],
            "sku": ["A", "A", "A", "A"],
            "qty": [100, 90, 80, 70],
            "precio_venta": [10.0, 11.0, 12.0, 13.0],
            "costo_unitario": [4.0, 4.0, 4.0, 4.0],
        }
    ).to_csv(csv_sell, index=False)
    df_sell = pricing.prepare_pricing(csv_sell)
    assert "price" in df_sell.columns and "cost" in df_sell.columns

    orch = Orchestrator(registry=tools.build_default_registry(), provider=llm.RulesFallback())
    res = orch.run(
        "optimize price for maximum margin",
        data_path=str(csv_amb),
        client="Acme",
        out_dir=tmp_path / "out",
        overrides={"column_overrides": {"price": "precio"}},
    )
    assert res.status == "ok" and res.tool == "pricing"
