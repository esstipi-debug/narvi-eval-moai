"""Tests for jobs/pre_commercial_job.py (Level-0 CSV pipeline, QA gate, A4 backtest, mini-Olist)."""

from __future__ import annotations

from dataclasses import replace

import pandas as pd
import pytest

from examples.run_pre_commercial import _demo_files
from jobs import pre_commercial_job as pcj
from src.pre_commercial import TOOL_KEY
from src.state.store import StateStore


def test_full_level0_csv_pipeline_and_deliverable_files(tmp_path):
    orders_p, stock_p, params = _demo_files(tmp_path / "inputs")
    store = StateStore(tmp_path / "state")
    params["store"] = store

    payload = pcj.prepare(orders_p, stock_p, params)
    report = pcj.run(payload)
    assert pcj.verify(report) == []

    buckets = {p.bucket for p in report.plays}
    assert "offensive_oos_attack" in buckets
    assert "perishable_salvage_push" in buckets
    assert "launch_blindage" in buckets
    assert "meli_presale_draft" in buckets
    assert report.ledger_balanced is True
    assert all(seg.is_margin_conserved for seg in report.reconciled_segments)

    out_dir = tmp_path / "out"
    written = pcj.write_deliverable(report, out_dir, client="DemoClient")
    for expected in (
        "commercial_plays.csv",
        "excluded_skus.csv",
        "segment_margin_reconciliation.csv",
        "meli_presale_drafts.json",
        "pre_commercial_deck.md",
        "pre_commercial_deck.xlsx",
    ):
        assert (out_dir / expected).exists(), f"missing {expected}"
    assert "plays_csv" in written


def test_ambiguous_price_unit_cost_header_rejected(tmp_path):
    orders_p = tmp_path / "orders.csv"
    stock_p = tmp_path / "stock.csv"
    pd.DataFrame([{"order_id": "O1", "order_date": "2026-10-01", "product_id": "S1", "quantity": 5, "price": 20.0}]).to_csv(
        orders_p, index=False
    )
    pd.DataFrame([{"date": "2026-10-01", "product_id": "S1", "on_hand": 10, "lead_time_days": 5}]).to_csv(
        stock_p, index=False
    )
    with pytest.raises(ValueError, match="ambiguous price/unit_cost"):
        pcj.prepare(orders_p, stock_p, {"sale_price_col": "price", "unit_cost_col": "price"})
    with pytest.raises(ValueError, match="missing required columns"):
        pcj.prepare(orders_p, stock_p)


def test_qa_gate_writes_zero_files_on_failure(tmp_path):
    orders_p, stock_p, params = _demo_files(tmp_path / "inputs")
    report = pcj.run(pcj.prepare(orders_p, stock_p, params))
    corrupted = replace(report, ledger_balanced=False)
    out_dir = tmp_path / "blocked_out"
    with pytest.raises(ValueError, match="Pre-commercial QA failed"):
        pcj.write_deliverable(corrupted, out_dir)
    assert not list(out_dir.glob("*"))


def test_state_store_decisions_outcomes_backtest_roundtrip(tmp_path):
    orders_p, stock_p, params = _demo_files(tmp_path / "inputs")
    store = StateStore(tmp_path / "client_state")
    params["store"] = store
    report = pcj.run(pcj.prepare(orders_p, stock_p, params))

    pcj.record_cycle_decisions(report, store=store, period="2026-W46")
    out_rows = [
        {
            "product_id": p.product_id,
            "tool": TOOL_KEY,
            "metric": "actual_net_margin",
            "value": p.unlockable_net_margin_usd * 0.9,
            "period": "2026-W46",
        }
        for p in report.plays
    ]
    pcj.record_cycle_outcomes(out_rows, store=store, cycle_id=report.cycle_id)
    bt = pcj.evaluate_prior_cycles(store)
    assert bt
    assert {r.product_id for r in bt}.issubset({p.product_id for p in report.plays})


def test_offline_mini_olist_replay_honest_needs_data_and_baskets(tmp_path):
    """Replay Olist-shaped CSV: flat prices stay needs_data, complements & CTS reconcile without fabricated stock."""
    orders = []
    dates = ["2026-09-07", "2026-09-14", "2026-09-21", "2026-09-28"]
    for i, d in enumerate(dates):
        for j in range(3):
            oid = f"OL-{i}-{j}"
            orders.append({
                "order_id": oid,
                "order_purchase_timestamp": d,
                "product_id": "OLIST-MATTRESS",
                "quantity": 1,
                "price": 100.0,
                "unit_cost": 60.0,
                "freight_value": 12.0,
                "customer_segment": "SP",
                "category": "bed_bath_table",
            })
            orders.append({
                "order_id": oid,
                "order_purchase_timestamp": d,
                "product_id": "OLIST-PILLOW",
                "quantity": 2,
                "price": 30.0,
                "unit_cost": 18.0,
                "freight_value": 4.0,
                "customer_segment": "SP",
                "category": "bed_bath_table",
            })
        orders.append({
            "order_id": f"OL-OTHER-{i}",
            "order_purchase_timestamp": d,
            "product_id": "OLIST-RUG",
            "quantity": 1,
            "price": 80.0,
            "unit_cost": 48.0,
            "freight_value": 10.0,
            "customer_segment": "RJ",
            "category": "furniture_decor",
        })

    orders_p, stock_p = tmp_path / "olist_orders.csv", tmp_path / "olist_stock.csv"
    pd.DataFrame(orders).to_csv(orders_p, index=False)
    # No fabricated inventory series: single baseline boundary snapshot from external ERP extract
    pd.DataFrame([
        {"date": "2026-09-28", "product_id": "OLIST-MATTRESS", "on_hand": 40.0, "lead_time_days": 7.0},
        {"date": "2026-09-28", "product_id": "OLIST-PILLOW", "on_hand": 3.0, "lead_time_days": 10.0},
        {"date": "2026-09-28", "product_id": "OLIST-RUG", "on_hand": 15.0, "lead_time_days": 7.0},
    ]).to_csv(stock_p, index=False)

    comp_p = tmp_path / "olist_comp.csv"
    pd.DataFrame([
        {"observed_at": "2026-09-28T12:00:00Z", "site": "meli.example", "competitor_sku_ref": "M-1",
         "matched_product_id": "OLIST-MATTRESS", "match_confidence": 0.95, "price_normalized": 140.0,
         "currency": "USD", "availability": "InStock", "promo_flag": False, "acquisition_tier": "L1",
         "extractor": "olist_replay", "extractor_version": "1"}
    ]).to_csv(comp_p, index=False)

    report = pcj.run(pcj.prepare(orders_p, stock_p, {"competitor_offers_path": str(comp_p), "as_of": "2026-09-29T00:00:00Z"}))
    assert pcj.verify(report) == []
    mattress_plays = [p for p in report.plays if p.product_id == "OLIST-MATTRESS"]
    assert mattress_plays
    assert all(p.elasticity_status == "needs_data" for p in mattress_plays)
    for mp in mattress_plays:
        if mp.bucket == "price_headroom_raise":
            assert mp.proposed_price is None
        if mp.top_complement_sku == "OLIST-PILLOW":
            assert mp.complement_stock_risk is True
    assert {s.segment for s in report.reconciled_segments} == {"RJ", "SP"}
    assert all(s.is_margin_conserved for s in report.reconciled_segments)


def test_campaign_fifo_aliases_missing_margin_and_markets_dir_none(tmp_path):
    orders_p, stock_p, demo_params = _demo_files(tmp_path / "inputs")
    camp_p = tmp_path / "custom_campaigns.csv"
    # Two rows for SKU-LAUNCH (with leading/trailing spaces), alias column names, no unit_margin col
    pd.DataFrame([
        {"sku": " SKU-LAUNCH ", "campaign_date": "2026-11-12", "expected_lift_pct": 0.6,
         "campaign_duration_days": 5, "prima_aereo": 4.0, "cost_center": "PaidSocial"},
        {"sku": "SKU-LAUNCH", "campaign_date": "2026-11-18", "expected_lift_pct": 0.4,
         "campaign_duration_days": 7, "prima_aereo": 5.0, "cost_center": "EmailCRM"},
        {"sku": "SKU-OOS", "campaign_date": "2026-11-15", "expected_lift_pct": 0.2},
    ]).to_csv(camp_p, index=False)

    report = pcj.run(pcj.prepare(orders_p, stock_p, {
        "campaign_calendar_path": str(camp_p),
        "own_prices_path": demo_params["own_prices_path"],
        "markets_dir": None,
        "as_of": "2026-11-10T00:00:00Z",
    }))
    assert pcj.verify(report) == []
    launches = [p for p in report.plays if p.bucket == "launch_blindage" and p.product_id == "SKU-LAUNCH"]
    assert len(launches) == 2
    assert {p.segment_or_channel for p in launches} == {"PaidSocial", "EmailCRM"}
    assert all(p.override_surcharge_usd > 0.0 for p in launches)
    assert report.ledger_balanced is True


def test_empty_and_zero_byte_csvs_rejected_and_state_path_closes_sqlite(tmp_path):
    orders_p, stock_p, demo_params = _demo_files(tmp_path / "inputs")

    empty_hdr = tmp_path / "empty_orders.csv"
    pd.DataFrame(columns=["order_id", "order_date", "product_id", "quantity", "realized_net_unit_price", "unit_cost"]).to_csv(empty_hdr, index=False)
    with pytest.raises(ValueError, match="order_lines CSV is empty"):
        pcj.prepare(empty_hdr, stock_p)

    zero_orders = tmp_path / "zero_orders.csv"
    zero_orders.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="0 bytes"):
        pcj.prepare(zero_orders, stock_p)

    empty_stock = tmp_path / "empty_stock.csv"
    pd.DataFrame(columns=["date", "product_id", "on_hand", "lead_time_days"]).to_csv(empty_stock, index=False)
    with pytest.raises(ValueError, match="daily_stock_snapshots CSV is empty"):
        pcj.prepare(orders_p, empty_stock)

    zero_opt = tmp_path / "zero_comp.csv"
    zero_opt.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="0 bytes"):
        pcj.prepare(orders_p, stock_p, {"competitor_offers_path": str(zero_opt)})

    state_root = tmp_path / "isolated_state"
    report = pcj.run(pcj.prepare(orders_p, stock_p, {
        "own_prices_path": demo_params["own_prices_path"],
        "state_client_id": "client-alpha",
        "state_path": str(state_root),
        "as_of": "2026-11-10T00:00:00Z",
    }))
    assert pcj.verify(report) == []
    assert (state_root / "client-alpha").exists()


def test_build_sku_states_preserves_explicit_zero_floats():
    from datetime import datetime, timezone

    from jobs.pre_commercial_inputs import build_sku_states, resolve_order_columns, resolve_stock_columns

    orders_df = pd.DataFrame([
        {
            "order_id": "O1", "order_date": "2026-10-01", "product_id": "S-ZERO",
            "quantity": 4.0, "realized_net_unit_price": 30.0, "unit_cost": 12.0,
        },
    ])
    orders_df["_pid"] = orders_df["product_id"]
    stock_df = pd.DataFrame([
        {
            "date": "2026-11-10", "product_id": "S-ZERO", "on_hand": 20.0,
            "lead_time_days": 5.0, "days_since_last_sale": 0.0, "disposal_cost_per_unit": 0.0,
        },
    ])
    stock_df["_pid"] = stock_df["product_id"]
    states, _ = build_sku_states(
        orders_df, stock_df, resolve_order_columns(orders_df, {}), resolve_stock_columns(stock_df, {}), {},
        datetime(2026, 11, 10, tzinfo=timezone.utc),
    )
    st = states["S-ZERO"]
    assert st.days_since_last_sale == 0.0
    assert st.disposal_cost_per_unit == 0.0
