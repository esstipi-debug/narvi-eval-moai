"""Level-0 Pre-Commercial Playbook job: raw CSVs -> finished Sales & Marketing package.

Thin orchestrator around ``jobs.pre_commercial_inputs``, ``jobs.pre_commercial_plays``,
and pure engines (``src.slv_gate``, ``src.basket_screen``, ``src.pre_commercial``).
Direct Python callers may supply in-memory ``store``, ``meli_rpc``, or
``service_cost_rates`` in ``params``; ``Orchestrator`` runs use JSON-safe
``state_path``, ``state_client_id``, and ``meli_demo`` parameters instead.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from jobs import abc_xyz_job
from jobs.pre_commercial_inputs import (
    SkuState,
    build_sku_states,
    build_weekly_history,
    fit_censored_elasticities,
    ingest_own_prices,
    load_payload,
    parse_competitor_offers,
    resolve_store,
)
from jobs.pre_commercial_plays import (
    build_clearance_and_perishable_plays,
    build_competitor_and_price_plays,
    build_seo_launch_cts_presale,
)
from jobs.price_intelligence import DEFAULT_MIN_MATCH_CONFIDENCE
from src.basket_screen import screen_portfolio_baskets
from src.cost_to_serve import ServiceCostRates
from src.deliverable import DEFAULT_BRANDING, Branding, DataSource, Deliverable, Finding, Kpi
from src.export import write_summary_csv
from src.pre_commercial import TOOL_KEY, PreCommercialReport, assemble_playbook, verify_pre_commercial
from src.price_optimizer import CompetitorPriceContext
from src.pricing_guardrails import DEFAULT_MARKETS_CONFIG_DIR
from src.state.record import record_decision, record_outcome
from src.state.store import StateStore
from src.state.system_state import StateSnapshot, history
from src.verify.backtest import SkuBacktestResult, match_decision_actuals, per_sku_backtest


def prepare(
    order_lines_path: str | Path,
    stock_path: str | Path,
    params: dict | None = None,
) -> dict[str, Any]:
    """Read Level-0 offline CSVs and validate non-ambiguous pricing/cost schemas."""
    return load_payload(order_lines_path, stock_path, params)


def _prepare_stage_inputs(
    payload: dict[str, Any],
    store: StateStore,
) -> dict[str, Any]:
    params, orders_df, stock_df = payload["params"], payload["orders_df"], payload["stock_df"]
    o_cols, s_cols, as_of = payload["o_cols"], payload["s_cols"], payload["as_of"]
    ingest_own_prices(payload.get("own_prices_df"), store)
    weekly_df, period_map, cat_map = build_weekly_history(orders_df, stock_df, o_cols, s_cols)
    sku_states, latest_stock_df = build_sku_states(orders_df, stock_df, o_cols, s_cols, cat_map, as_of)

    offers = parse_competitor_offers(payload.get("competitor_offers_df"))
    prelim_comp = {
        o.matched_product_id: CompetitorPriceContext(o.site, float(o.price_normalized), o.acquisition_tier, o.observed_at)
        for o in offers if o.matched_product_id and o.availability == "InStock" and o.match_confidence >= DEFAULT_MIN_MATCH_CONFIDENCE
    }
    min_margin = float(params.get("min_margin_pct", 0.10))
    fits, opt_results, censored_counts, clean_hist = fit_censored_elasticities(
        weekly_df, cat_map, sku_states, min_margin, prelim_comp
    )
    push_window = float(params.get("push_window_days", 14.0))
    baskets = screen_portfolio_baskets(
        orders=[grp["_pid"].tolist() for _, grp in orders_df.groupby(o_cols["order_id"])],
        target_skus=sorted(sku_states),
        days_of_cover_by_sku={pid: st.days_of_cover for pid, st in sku_states.items()},
        push_window_days=push_window, category_by_sku=cat_map, period_sku_qty_price=period_map,
    )
    abc_df = weekly_df.assign(_cost=[sku_states[pid].unit_cost for pid in weekly_df["product_id"]])
    classifications = list(abc_xyz_job.run(
        abc_xyz_job.aggregate_skus(abc_df, product_col="product_id", demand_col="quantity", cost_col="_cost")
    ).classifications)
    return {
        "weekly_df": weekly_df, "sku_states": sku_states, "latest_stock_df": latest_stock_df,
        "offers": offers, "fits": fits, "opt_results": opt_results, "censored_counts": censored_counts,
        "clean_hist": clean_hist, "baskets": baskets, "classifications": classifications,
        "min_margin": min_margin, "push_window": push_window,
    }


def _execute_playbook_body(
    payload: dict[str, Any],
    store: StateStore,
    persistent_store: StateStore | None,
) -> PreCommercialReport:
    params, orders_df, o_cols = payload["params"], payload["orders_df"], payload["o_cols"]
    as_of: datetime = payload["as_of"]
    market, cycle_id = payload["market"], payload["cycle_id"]
    ctx = _prepare_stage_inputs(payload, store)
    sku_states: dict[str, SkuState] = ctx["sku_states"]

    comp_plays, comp_contexts = build_competitor_and_price_plays(
        offers=ctx["offers"], classifications=ctx["classifications"], sku_states=sku_states,
        opt_results=ctx["opt_results"], baskets=ctx["baskets"], censored_counts=ctx["censored_counts"],
        as_of=as_of, push_window_days=ctx["push_window"], min_margin_pct=ctx["min_margin"],
    )
    clr_plays, clr_excl = build_clearance_and_perishable_plays(
        sku_states=sku_states, fits=ctx["fits"], clean_hist=ctx["clean_hist"], comp_contexts=comp_contexts,
        baskets=ctx["baskets"], censored_counts=ctx["censored_counts"], market=market, as_of=as_of, store=store,
        markets_dir=params.get("markets_dir") or DEFAULT_MARKETS_CONFIG_DIR,
        push_window_days=ctx["push_window"], season_horizon_days=float(params.get("season_horizon_days", 90.0)),
    )
    other_plays, reconciled, ledger, drafts, notes = build_seo_launch_cts_presale(
        orders_df=orders_df, o_cols=o_cols, weekly_df=ctx["weekly_df"], latest_stock_df=ctx["latest_stock_df"],
        campaign_df=payload.get("campaign_calendar_df"), presale_df=payload.get("presale_queries_df"),
        classifications=ctx["classifications"], sku_states=sku_states, baskets=ctx["baskets"], as_of=as_of,
        meli_rpc=params.get("meli_rpc"), rates=params.get("service_cost_rates") or ServiceCostRates(), params=params,
    )
    prior_bt = evaluate_prior_cycles(persistent_store) if persistent_store is not None else []
    prior_summary = f"Backtested {len(prior_bt)} SKU(s) from prior cycle(s)." if prior_bt else "First cycle — baseline recorded."
    return assemble_playbook(
        cycle_id=cycle_id, as_of=as_of.date().isoformat(), market=market,
        input_sku_universe=sorted(sku_states), candidate_plays=[*comp_plays, *clr_plays, *other_plays],
        excluded_plays=clr_excl, reconciled_segments=reconciled, ledger=ledger, presale_drafts=drafts,
        prior_cycle_summary=prior_summary, coverage_notes=notes,
    )


def run(payload: dict[str, Any]) -> PreCommercialReport:
    """Execute the deterministic Level-0 Pre-Commercial Playbook pipeline."""
    store, persistent_store, tmp_cleanup, owns_store = resolve_store(payload)
    try:
        return _execute_playbook_body(payload, store, persistent_store)
    finally:
        if owns_store and hasattr(store, "_conn"):
            store._conn.close()
        if tmp_cleanup is not None:
            tmp_cleanup.cleanup()


def record_cycle_decisions(
    report: PreCommercialReport, *, store: StateStore, period: str
) -> StateSnapshot:
    """Persist ranked playbook decisions into ``src.state`` for A4 backtesting."""
    rows = [
        {
            "product_id": p.product_id, "tool": TOOL_KEY, "decision": p.recommended_action,
            "period": period, "play_id": p.play_id, "bucket": p.bucket,
            "segment_or_channel": p.segment_or_channel,
            "proposed_price": p.proposed_price if p.proposed_price is not None else float("nan"),
            "predicted_units": p.predicted_units, "predicted_revenue": p.predicted_revenue,
            "predicted_net_margin": p.unlockable_net_margin_usd, "predicted_cash_recovery": p.recoverable_cash_usd,
            "predicted_stockout_days": p.predicted_stockout_days,
            "slv_delta_usd": p.slv_delta_usd if p.slv_delta_usd is not None else 0.0,
            "executed_by_sales": "pending",
        }
        for p in report.plays
    ]
    return record_decision(store, report.cycle_id, rows)


def record_cycle_outcomes(
    rows: Sequence[dict[str, Any]], *, store: StateStore, cycle_id: str
) -> StateSnapshot:
    """Persist realized cycle outcomes into ``src.state``."""
    return record_outcome(store, cycle_id, list(rows))


def evaluate_prior_cycles(
    store: StateStore,
    *,
    decision_value_column: str = "predicted_net_margin",
    metric: str = "actual_net_margin",
    window: int | None = None,
) -> list[SkuBacktestResult]:
    """Match persisted decisions against realized outcomes via ``src.verify.backtest``."""
    dec_snaps = history("decisions", window=window, store=store)
    out_snaps = history("outcomes", window=window, store=store)
    matched = match_decision_actuals(dec_snaps, out_snaps, decision_value_column=decision_value_column, metric=metric)
    return per_sku_backtest(matched)


def verify(report: PreCommercialReport) -> list[str]:
    """QA gate: empty list = passed."""
    return verify_pre_commercial(report)


def build_deck(
    report: PreCommercialReport,
    *,
    client: str = "Client",
    prepared: str = "",
    lang: str = "es",
    branding: Branding | None = None,
    citations: tuple[str, ...] = (),
) -> Deliverable:
    """Assemble the 5-section opportunity-first Sales & Marketing Deliverable."""
    off_n = report.n_by_bucket.get("offensive_oos_attack", 0) + report.n_by_bucket.get("price_headroom_raise", 0)
    off_m = sum(p.unlockable_net_margin_usd for p in report.plays if p.bucket in ("offensive_oos_attack", "price_headroom_raise"))
    clr_n = report.n_by_bucket.get("slv_clearance_push", 0) + report.n_by_bucket.get("perishable_salvage_push", 0)
    lch_n = report.n_by_bucket.get("launch_blindage", 0) + report.n_by_bucket.get("meli_presale_draft", 0)
    findings = (
        Finding(f"1. Offensive & Pricing Plays ({off_n})", f"${off_m:,.2f} unlockable margin."),
        Finding(f"2. Cost-to-Serve Reconciliation ({len(report.reconciled_segments)} segments)",
                f"Ledger balanced={report.ledger_balanced}; total override debits=${report.ledger_total_debits:,.2f}."),
        Finding(f"3. SLV-Gated Clearance & Perishables ({clr_n})",
                f"${report.total_recoverable_cash_usd:,.2f} cash recoverable without breaking SLV/Omnibus."),
        Finding(f"4. Launch Blindage & MELI Presales ({lch_n})",
                f"{len(report.presale_drafts)} MercadoLibre preventa draft(s) ready for human signoff."),
        Finding("5. Prior-Cycle A4 Scorecard", report.prior_cycle_summary or "No prior cycle recorded."),
    )
    kpis = (
        Kpi("Ranked Plays", str(len(report.plays))),
        Kpi("Unlockable Net Margin", f"${report.total_unlockable_net_margin_usd:,.2f}"),
        Kpi("Recoverable Cash", f"${report.total_recoverable_cash_usd:,.2f}"),
        Kpi("Excluded SKUs", str(len(report.excluded))),
    )
    recs = tuple(f"#{p.rank} [{p.bucket}] {p.product_id}: {p.recommended_action}" for p in report.plays[:5])
    return Deliverable(
        title="Pre-Commercial Playbook (Supply Chain -> Sales & Marketing)", client=client, summary=report.summary,
        findings=findings, kpis=kpis,
        data_sources=(DataSource("Order lines, Stock snapshots, Own & Competitor prices", "Level-0 CSV intake", report.as_of),),
        recommendations=recs, citations=citations, confidence=0.85 if report.plays else 0.5,
        residual="All price changes, below-floor clearances, and MELI presale drafts require human approval; zero writeback occurred.",
        prepared=prepared, lang=lang, branding=branding if branding is not None else DEFAULT_BRANDING,
    )


def _write_csv(rows: list[dict[str, Any]], path: Path, columns: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        pd.DataFrame(columns=columns).to_csv(path, index=False)
        return path
    return write_summary_csv([{c: r.get(c) for c in columns} for r in rows], path)


def write_deliverable(
    report: PreCommercialReport,
    out_dir: str | Path,
    *,
    client: str = "Client",
    prepared: str = "",
    lang: str = "es",
    branding: Branding | None = None,
    citations: tuple[str, ...] = (),
) -> dict[str, Path]:
    """Two-phase QA-gated write: raises ValueError and writes zero files on any QA failure."""
    issues = verify(report)
    if issues:
        raise ValueError(f"Pre-commercial QA failed ({len(issues)} issue(s)): {'; '.join(issues)}")

    d = Path(out_dir)
    d.mkdir(parents=True, exist_ok=True)
    play_cols = [
        "play_id", "rank", "bucket", "product_id", "segment_or_channel", "recommended_action",
        "current_price", "proposed_price", "proposed_price_low", "proposed_price_high",
        "discount_pct", "unlockable_net_margin_usd", "recoverable_cash_usd", "slv_bau_usd", "slv_promo_usd",
        "slv_delta_usd", "days_of_cover", "on_order_before_window", "top_complement_sku", "complement_lift",
        "complement_stock_risk", "top_substitute_sku", "cannibalization_flag", "compliance_status",
        "competitor_signal", "elasticity_status", "n_censored_excluded", "identification_caveat",
        "override_surcharge_usd", "requires_human_signoff", "evidence_trail",
    ]
    excl_cols = ["product_id", "bucket", "exclusion_reason"]
    seg_cols = ["segment", "revenue", "standard_net_to_serve", "total_commercial_surcharges",
                "audited_net_to_serve", "audited_net_margin_pct", "is_margin_conserved", "reconciliation_error"]
    out: dict[str, Path] = {
        "plays_csv": _write_csv([{c: getattr(p, c) for c in play_cols} for p in report.plays], d / "commercial_plays.csv", play_cols),
        "excluded_csv": _write_csv([{c: getattr(e, c) for c in excl_cols} for e in report.excluded], d / "excluded_skus.csv", excl_cols),
        "segments_csv": _write_csv([{c: getattr(s, c) for c in seg_cols} for s in report.reconciled_segments], d / "segment_margin_reconciliation.csv", seg_cols),
    }
    if report.presale_drafts:
        draft_path = d / "meli_presale_drafts.json"
        draft_path.write_text(json.dumps(list(report.presale_drafts), indent=2), encoding="utf-8")
        out["presale_drafts"] = draft_path

    deck = build_deck(report, client=client, prepared=prepared, lang=lang, branding=branding, citations=citations)
    md_path, xlsx_path = d / "pre_commercial_deck.md", deck.to_excel(d / "pre_commercial_deck.xlsx")
    md_path.write_text(deck.to_markdown(), encoding="utf-8")
    out["deck_md"], out["deck_xlsx"] = md_path, xlsx_path
    return out
