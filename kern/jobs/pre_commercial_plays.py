"""Play builders composing Kern engines for the Pre-Commercial Playbook."""

from __future__ import annotations

from collections import deque
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd

from jobs import (
    cost_to_serve_job,
    forecast_job,
    launch_readiness_job,
    meli_presale_job,
    price_priority,
    seo_priority,
)
from jobs.pre_commercial_inputs import SkuState
from jobs.price_intelligence import DEFAULT_MIN_MATCH_CONFIDENCE, PriceIntelReport, RowOutcome
from src.basket_screen import BasketScreenResult
from src.classification import SkuClassification
from src.columns import pick_column
from src.commercial_ledger import (
    CommercialLedger,
    OverrideTransaction,
    ReconciledSegmentMargin,
    reconcile_with_cost_to_serve,
)
from src.connectors.meli_catalog import MeliCatalogRPC
from src.cost_to_serve import ServiceCostRates
from src.elasticity_batch import SkuElasticityFit
from src.excess_obsolete import SkuStock
from src.liquidation import SALVAGE, announces_discount, plan_liquidation
from src.liquidation_calendar import build_liquidation_calendar
from src.meli_presale import PRESALE_READY
from src.pre_commercial import CommercialPlay, ExcludedPlay
from src.price_optimizer import IDENTIFICATION_CAVEAT, STATUS_OK, CompetitorPriceContext, PriceOptimizationResult
from src.pricing_guardrails import DiscountComplianceError, validate_discount_reference
from src.pricing_intel.events import detect_market_signal_events
from src.pricing_intel.models import CompetitorOffer
from src.push_radar import InventoryItemProfile, evaluate_push_opportunities
from src.slv_gate import evaluate_slv_gate

_CAMPAIGN_PRODUCT_COLS = ("product_id", "sku", "SKU", "item", "Product", "product")
_CAMPAIGN_LAUNCH_COLS = ("launch_date", "launch", "campaign_date", "go_live", "start_date")
_CAMPAIGN_MARGIN_COLS = ("unit_margin", "margin", "margen_unitario")
_CAMPAIGN_EXPEDITE_COLS = ("expedite_surcharge", "prima_aereo", "air_surcharge")
_CAMPAIGN_COST_CENTER_COLS = ("requester_cost_center", "cost_center", "commercial_cost_center", "requester")


def make_play(
    *,
    bucket: str,
    st: SkuState,
    action: str,
    basket: BasketScreenResult | None,
    unlockable_net_margin_usd: float = 0.0,
    recoverable_cash_usd: float = 0.0,
    proposed_price: float | None = None,
    proposed_price_low: float | None = None,
    proposed_price_high: float | None = None,
    discount_pct: float | None = None,
    slv_bau_usd: float | None = None,
    slv_promo_usd: float | None = None,
    slv_delta_usd: float | None = None,
    compliance_status: str = "not_applicable",
    competitor_signal: str | None = None,
    elasticity_status: str = "needs_data",
    n_censored_excluded: int = 0,
    identification_caveat: str = "",
    override_surcharge_usd: float = 0.0,
    requires_human_signoff: bool = True,
    evidence_trail: str = "",
    segment_or_channel: str = "_all",
    predicted_units: float = 0.0,
    predicted_revenue: float = 0.0,
    predicted_stockout_days: float = 0.0,
) -> CommercialPlay:
    return CommercialPlay(
        play_id="", rank=0, bucket=bucket, product_id=st.product_id, segment_or_channel=segment_or_channel,
        recommended_action=action, current_price=st.current_price, proposed_price=proposed_price,
        proposed_price_low=proposed_price_low, proposed_price_high=proposed_price_high, discount_pct=discount_pct,
        unlockable_net_margin_usd=unlockable_net_margin_usd, recoverable_cash_usd=recoverable_cash_usd,
        slv_bau_usd=slv_bau_usd, slv_promo_usd=slv_promo_usd, slv_delta_usd=slv_delta_usd,
        days_of_cover=st.days_of_cover, on_order_before_window=st.on_order,
        top_complement_sku=basket.top_complement_sku if basket else None,
        complement_lift=basket.complement_lift if basket else None,
        complement_stock_risk=basket.complement_stock_risk if basket else False,
        top_substitute_sku=basket.top_substitute_sku if basket else None,
        cannibalization_flag=basket.cannibalization_flag if basket else False,
        compliance_status=compliance_status, competitor_signal=competitor_signal, elasticity_status=elasticity_status,
        n_censored_excluded=n_censored_excluded, identification_caveat=identification_caveat,
        override_surcharge_usd=override_surcharge_usd, requires_human_signoff=requires_human_signoff,
        evidence_trail=evidence_trail, predicted_units=predicted_units, predicted_revenue=predicted_revenue,
        predicted_stockout_days=predicted_stockout_days,
    )


def _scan_competitor_signals(offers: list[CompetitorOffer]) -> tuple[dict[str, str], dict[str, CompetitorOffer], dict[str, CompetitorPriceContext], list[CompetitorOffer]]:
    prev_by_pair: dict[tuple[str, str], CompetitorOffer] = {}
    oos_skus: dict[str, str] = {}
    latest_by_pid: dict[str, CompetitorOffer] = {}
    for offer in offers:
        key = (offer.site, offer.competitor_sku_ref)
        for ev in detect_market_signal_events(offer, prev_by_pair.get(key)):
            if ev.type == "competitor_oos" and offer.matched_product_id and offer.match_confidence >= DEFAULT_MIN_MATCH_CONFIDENCE:
                oos_skus[offer.matched_product_id] = offer.site
        prev_by_pair[key] = offer
        if offer.matched_product_id and offer.match_confidence >= DEFAULT_MIN_MATCH_CONFIDENCE:
            latest_by_pid[offer.matched_product_id] = offer
    comp_contexts, eligible = {}, []
    for offer in latest_by_pid.values():
        if offer.availability == "InStock" and offer.matched_product_id:
            eligible.append(offer)
            comp_contexts[offer.matched_product_id] = CompetitorPriceContext(offer.site, float(offer.price_normalized), offer.acquisition_tier, offer.observed_at)
    return oos_skus, latest_by_pid, comp_contexts, eligible


def _build_price_intel_report(
    eligible: list[CompetitorOffer],
    latest_by_pid: dict[str, CompetitorOffer],
    sku_states: dict[str, SkuState],
    as_of: datetime,
) -> PriceIntelReport:
    our_prices = {pid: Decimal(str(st.current_price)) for pid, st in sku_states.items() if st.current_price}
    rows = tuple(RowOutcome(pid, o.site, o.competitor_sku_ref, "accepted", "ok", o) for pid, o in latest_by_pid.items())
    return PriceIntelReport(
        n_products=len(sku_states), n_products_covered=len({o.matched_product_id for o in eligible}),
        coverage_pct=0.0, offers=tuple(eligible), our_prices=our_prices, rows=rows,
        quarantine_rate=0.0, avg_freshness_hours=0.0, sla_hours=240.0, tier_mix={}, stale_events=(), now=as_of, summary="Level-0",
    )


def _price_priority_plays(
    *,
    eligible: list[CompetitorOffer],
    latest_by_pid: dict[str, CompetitorOffer],
    classifications: list[SkuClassification],
    sku_states: dict[str, SkuState],
    opt_results: dict[str, PriceOptimizationResult],
    baskets: dict[str, BasketScreenResult],
    censored_counts: dict[str, int],
    as_of: datetime,
    push_window_days: float,
    min_margin_pct: float,
) -> list[CommercialPlay]:
    intel_report = _build_price_intel_report(eligible, latest_by_pid, sku_states, as_of)
    pp = price_priority.run({
        "classifications": classifications,
        "price_positions": price_priority._price_positions_from_report(intel_report),
        "landed_costs": {pid: st.unit_cost for pid, st in sku_states.items() if st.unit_cost > 0},
        "min_margin_pct": min_margin_pct,
    })
    plays: list[CommercialPlay] = []
    for act in pp.actions:
        st = sku_states.get(act.product_id)
        if not st or not st.current_price:
            continue
        opt = opt_results.get(act.product_id)
        has_ok = opt is not None and opt.status == STATUS_OK and opt.proposed_price is not None
        if act.action == price_priority.OPORTUNIDAD_SUBIR:
            prop_p = opt.proposed_price if has_ok else None
            delta_m = max(0.0, (prop_p - st.current_price) * st.daily_demand * push_window_days) if prop_p is not None else 0.0
            plays.append(make_play(
                bucket="price_headroom_raise", st=st, action=act.reason, basket=baskets.get(st.product_id),
                unlockable_net_margin_usd=delta_m, proposed_price=prop_p,
                proposed_price_low=opt.proposed_price_low if has_ok else None,
                proposed_price_high=opt.proposed_price_high if has_ok else None,
                competitor_signal="price_move", elasticity_status="ok" if has_ok else "needs_data",
                n_censored_excluded=censored_counts.get(st.product_id, 0),
                identification_caveat=IDENTIFICATION_CAVEAT if has_ok else "", evidence_trail=act.reason,
                predicted_units=st.daily_demand * push_window_days,
                predicted_revenue=(prop_p or st.current_price) * st.daily_demand * push_window_days,
            ))
        elif act.action == price_priority.REVISAR_MARGEN:
            plays.append(make_play(
                bucket="margin_defense_review", st=st, action=act.reason, basket=baskets.get(st.product_id),
                competitor_signal="below_floor", elasticity_status="ok" if has_ok else "needs_data",
                n_censored_excluded=censored_counts.get(st.product_id, 0), evidence_trail=act.reason,
            ))
    return plays


def build_competitor_and_price_plays(
    *, offers: list[CompetitorOffer], classifications: list[SkuClassification], sku_states: dict[str, SkuState],
    opt_results: dict[str, PriceOptimizationResult], baskets: dict[str, BasketScreenResult],
    censored_counts: dict[str, int], as_of: datetime, push_window_days: float, min_margin_pct: float,
) -> tuple[list[CommercialPlay], dict[str, CompetitorPriceContext]]:
    if not offers:
        return [], {}
    oos_skus, latest_by_pid, comp_contexts, eligible = _scan_competitor_signals(offers)
    plays: list[CommercialPlay] = []
    for pid, site in sorted(oos_skus.items()):
        st = sku_states.get(pid)
        if st and st.on_hand > 0 and st.days_of_cover >= push_window_days and st.current_price:
            est_u = min(st.on_hand, st.daily_demand * push_window_days * 0.25)
            plays.append(make_play(
                bucket="offensive_oos_attack", st=st,
                action=f"Capture demand while competitor {site} is OutOfStock; prioritize channel visibility.",
                basket=baskets.get(pid), unlockable_net_margin_usd=max(0.0, est_u * (st.current_price - st.unit_cost)),
                competitor_signal="competitor_oos",
                elasticity_status="ok" if pid in opt_results and opt_results[pid].status == STATUS_OK else "needs_data",
                n_censored_excluded=censored_counts.get(pid, 0), requires_human_signoff=False,
                evidence_trail=f"competitor_oos at {site} (DoC={st.days_of_cover:.1f}d >= {push_window_days:.0f}d)",
                predicted_units=est_u, predicted_revenue=est_u * st.current_price,
            ))
    plays.extend(_price_priority_plays(
        eligible=eligible, latest_by_pid=latest_by_pid, classifications=classifications, sku_states=sku_states,
        opt_results=opt_results, baskets=baskets, censored_counts=censored_counts, as_of=as_of,
        push_window_days=push_window_days, min_margin_pct=min_margin_pct,
    ))
    return plays, comp_contexts


def _non_perishable_clearance_plays(
    *, sku_states: dict[str, SkuState], fits: dict[str, SkuElasticityFit],
    clean_hist: dict[str, tuple[list[float], list[float]]], comp_contexts: dict[str, CompetitorPriceContext],
    baskets: dict[str, BasketScreenResult], censored_counts: dict[str, int],
    market: str, as_of: datetime, store: Any, markets_dir: Path | str,
    push_window_days: float, season_horizon_days: float,
) -> tuple[list[CommercialPlay], list[ExcludedPlay]]:
    non_perish = [SkuStock(st.product_id, st.on_hand, st.daily_demand, st.unit_cost, st.days_since_last_sale) for st in sku_states.values() if st.shelf_life_days is None]
    if not non_perish:
        return [], []
    cal = build_liquidation_calendar(
        plan_liquidation(non_perish, clean_hist or None), market=market, as_of=as_of, store=store,
        markets_dir=markets_dir, price_history=clean_hist or None, competitor_contexts=comp_contexts or None,
    )
    plays, excluded = [], []
    for step in cal.steps:
        st = sku_states[step.product_id]
        if not step.included:
            excluded.append(ExcludedPlay(step.product_id, "slv_clearance_push", step.exclusion_reason or "excluded"))
            continue
        if step.clearance_price is None or not st.current_price:
            continue
        fit = fits.get(step.product_id)
        eps = fit.shrunk_elasticity if fit and fit.identified else None
        slv = evaluate_slv_gate(
            sku=step.product_id, on_hand=st.on_hand, daily_bau_demand=max(0.0, st.daily_demand),
            current_price=st.current_price, promo_price=max(0.01, step.clearance_price), unit_cost=st.unit_cost,
            promo_window_days=push_window_days, elasticity=eps,
            disposal_cost_per_unit=st.disposal_cost_per_unit if step.classification == "dead" else 0.0,
            season_horizon_days=season_horizon_days, days_to_end_date=st.days_to_end_date,
            is_dead_stock=(step.classification == "dead"),
        )
        if not slv.passed or slv.slv_delta_usd <= 0.0:
            excluded.append(ExcludedPlay(step.product_id, "slv_clearance_push", slv.reason))
            continue
        e_stat = "ok" if (step.method != SALVAGE and fit and fit.identified) else "heuristic_disclosed"
        plays.append(make_play(
            bucket="slv_clearance_push", st=st, action=f"Clear {step.units_to_clear:.0f}u via {step.method} at {step.clearance_price:.2f}.",
            basket=baskets.get(step.product_id), unlockable_net_margin_usd=max(0.0, slv.slv_delta_usd),
            recoverable_cash_usd=step.recovered_value, proposed_price=step.clearance_price,
            discount_pct=(1.0 - step.clearance_price / st.current_price) if announces_discount(step.method) else None,
            slv_bau_usd=slv.slv_bau_usd, slv_promo_usd=slv.slv_promo_usd, slv_delta_usd=slv.slv_delta_usd,
            compliance_status="passed" if step.compliance and step.compliance.passed else "not_applicable",
            competitor_signal="at_or_above_floor" if step.competitor_check and step.competitor_check.at_or_above_floor else None,
            elasticity_status=e_stat, n_censored_excluded=censored_counts.get(step.product_id, 0),
            identification_caveat=IDENTIFICATION_CAVEAT if e_stat == "ok" else "",
            evidence_trail=f"{slv.reason} | {slv.caveat}", predicted_units=step.units_to_clear, predicted_revenue=step.recovered_value,
        ))
    return plays, excluded


def _perishable_push_plays(
    *, sku_states: dict[str, SkuState], fits: dict[str, SkuElasticityFit], baskets: dict[str, BasketScreenResult],
    censored_counts: dict[str, int], market: str, as_of: datetime, store: Any, markets_dir: Path | str,
    push_window_days: float, season_horizon_days: float,
) -> list[CommercialPlay]:
    profiles = [
        InventoryItemProfile(
            sku=st.product_id, on_hand=st.on_hand, daily_demand=st.daily_demand, current_price=st.current_price,
            unit_cost=st.unit_cost, shelf_life_days=st.shelf_life_days, channel_gating_pct=st.channel_gating_pct,
            transit_lead_time_days=st.transit_lead_time_days, disposal_cost_per_unit=st.disposal_cost_per_unit,
            price_elasticity=abs(fits[st.product_id].shrunk_elasticity) if st.product_id in fits and fits[st.product_id].identified and fits[st.product_id].shrunk_elasticity is not None and fits[st.product_id].shrunk_elasticity < 0 else 1.5,
        )
        for st in sku_states.values() if st.shelf_life_days is not None and st.current_price and st.daily_demand > 0 and st.on_hand > 0
    ]
    plays: list[CommercialPlay] = []
    for opp in evaluate_push_opportunities(profiles):
        if opp.trigger != "PERISHABLE_SPOILAGE_RISK":
            continue
        st = sku_states[opp.sku]
        try:
            val = validate_discount_reference(
                product_id=opp.sku, new_price=opp.recommended_clearance_price,
                stated_discount_pct=round(opp.recommended_discount_pct * 100.0, 2),
                market=market, as_of=as_of, store=store, markets_dir=markets_dir,
            )
            c_stat, trail = ("passed" if val.passed else "soft_warning"), "; ".join(val.evidence_trail)
        except DiscountComplianceError as exc:
            c_stat, trail = "hard_blocked", "; ".join(exc.validation.evidence_trail)
        fit = fits.get(opp.sku)
        has_ok = bool(fit and fit.identified and fit.ci_excludes_zero and fit.ci_high is not None and fit.ci_high < -1.0)
        slv = evaluate_slv_gate(
            sku=opp.sku, on_hand=st.on_hand, daily_bau_demand=st.daily_demand, current_price=st.current_price or 1.0,
            promo_price=max(0.01, opp.recommended_clearance_price), unit_cost=st.unit_cost, promo_window_days=push_window_days,
            elasticity=-abs(fit.shrunk_elasticity) if fit and fit.shrunk_elasticity else -1.5,
            disposal_cost_per_unit=st.disposal_cost_per_unit, season_horizon_days=season_horizon_days,
            shelf_life_days=st.shelf_life_days, channel_gating_pct=st.channel_gating_pct, transit_lead_time_days=st.transit_lead_time_days,
        )
        plays.append(make_play(
            bucket="perishable_salvage_push", st=st, action=f"Push perishable stock: {opp.rationale}",
            basket=baskets.get(opp.sku), unlockable_net_margin_usd=max(0.0, slv.slv_delta_usd),
            recoverable_cash_usd=opp.net_cash_benefit, proposed_price=opp.recommended_clearance_price,
            discount_pct=opp.recommended_discount_pct, slv_bau_usd=slv.slv_bau_usd, slv_promo_usd=slv.slv_promo_usd,
            slv_delta_usd=slv.slv_delta_usd, compliance_status=c_stat,
            elasticity_status="ok" if has_ok else "heuristic_disclosed", n_censored_excluded=censored_counts.get(opp.sku, 0),
            identification_caveat=IDENTIFICATION_CAVEAT if has_ok else "", evidence_trail=f"{opp.rationale} | {trail}",
            predicted_units=opp.expected_units_cleared, predicted_revenue=opp.expected_units_cleared * opp.recommended_clearance_price,
        ))
    return plays


def build_clearance_and_perishable_plays(**kwargs: Any) -> tuple[list[CommercialPlay], list[ExcludedPlay]]:
    clr_plays, clr_excl = _non_perishable_clearance_plays(**kwargs)
    per_plays = _perishable_push_plays(
        sku_states=kwargs["sku_states"], fits=kwargs["fits"], baskets=kwargs["baskets"],
        censored_counts=kwargs["censored_counts"], market=kwargs["market"], as_of=kwargs["as_of"],
        store=kwargs["store"], markets_dir=kwargs["markets_dir"],
        push_window_days=kwargs["push_window_days"], season_horizon_days=kwargs["season_horizon_days"],
    )
    return [*clr_plays, *per_plays], clr_excl


def _build_seo_plays(
    *,
    weekly_df: pd.DataFrame,
    classifications: list[SkuClassification],
    sku_states: dict[str, SkuState],
    baskets: dict[str, BasketScreenResult],
) -> tuple[list[CommercialPlay], list[str]]:
    plays: list[CommercialPlay] = []
    notes: list[str] = []
    series_map = {str(pid): grp.sort_values("week")["quantity"].astype(float).tolist() for pid, grp in weekly_df.groupby("product_id") if len(grp) >= 2}
    forecasts = list(forecast_job.run(series_map).skus) if series_map else []
    seo_rep = seo_priority.run({
        "classifications": classifications,
        "stocks": [SkuStock(st.product_id, st.on_hand, st.daily_demand, st.unit_cost, st.days_since_last_sale) for st in sku_states.values()],
        "forecasts": forecasts,
    })
    for sa in seo_rep.actions:
        if sa.action == seo_priority.PUSH and sa.product_id in sku_states:
            st = sku_states[sa.product_id]
            plays.append(make_play(
                bucket="seo_inventory_push", st=st, action=f"Boost storefront/content investment: {sa.reason}",
                basket=baskets.get(st.product_id),
                unlockable_net_margin_usd=max(0.0, st.daily_demand * 14.0 * max(0.0, (st.current_price or 0.0) - st.unit_cost) * 0.1),
                requires_human_signoff=False, evidence_trail=sa.reason,
            ))
    if seo_rep.n_cut:
        notes.append(f"seo_priority flagged {seo_rep.n_cut} dead SKU(s) for human-signed 301/deindex review.")
    return plays, notes


def _normalize_campaign_df(
    campaign_df: pd.DataFrame, sku_states: dict[str, SkuState]
) -> tuple[pd.DataFrame, str | None, dict[str, str]]:
    cdf = campaign_df.copy()
    prod_col = pick_column(cdf, None, _CAMPAIGN_PRODUCT_COLS)
    if prod_col is not None:
        cdf[prod_col] = cdf[prod_col].astype(str).str.strip()
        if pick_column(cdf, None, _CAMPAIGN_MARGIN_COLS) is None:
            cdf["unit_margin"] = [
                max(0.0, st.current_price - st.unit_cost)
                if ((st := sku_states.get(str(pid))) is not None and st.current_price is not None)
                else float("nan")
                for pid in cdf[prod_col]
            ]
    col_opts: dict[str, str] = {}
    if launch_col := pick_column(cdf, None, _CAMPAIGN_LAUNCH_COLS):
        col_opts["launch_col"] = launch_col
    if exp_col := pick_column(cdf, None, _CAMPAIGN_EXPEDITE_COLS):
        col_opts["expedite_surcharge_col"] = exp_col
    return cdf, pick_column(cdf, None, _CAMPAIGN_COST_CENTER_COLS), col_opts


def _resolve_override_surcharge(line: Any, inp: Any) -> float:
    raw = getattr(line, "commercial_override_surcharge", None)
    if raw is not None:
        return float(raw)
    opt_u = line.sim_optimal_expedite_units
    exp_s = inp.expedite_surcharge if inp is not None else None
    if opt_u is not None and exp_s is not None and opt_u > 0.0 and exp_s > 0.0:
        return float(opt_u) * float(exp_s)
    return 0.0


def _build_launch_blindage_plays(
    *,
    campaign_df: pd.DataFrame | None,
    latest_stock_df: pd.DataFrame,
    sku_states: dict[str, SkuState],
    baskets: dict[str, BasketScreenResult],
    as_of: datetime,
) -> tuple[list[CommercialPlay], CommercialLedger]:
    ledger = CommercialLedger()
    if campaign_df is None or campaign_df.empty:
        return [], ledger
    cdf, cc_col, col_opts = _normalize_campaign_df(campaign_df, sku_states)
    lr_payload = launch_readiness_job.prepare_records(
        cdf, latest_stock_df, {"as_of_date": as_of.date().isoformat(), **col_opts}
    )
    lr_report = launch_readiness_job.run(lr_payload)
    raw_ccs = [
        str(val).strip() if cc_col and pd.notna(val := row[cc_col]) and str(val).strip() else None
        for _, row in cdf.iterrows()
    ]
    fifo: dict[tuple[str, str], deque[tuple[Any, str | None]]] = {}
    for rec, cc in zip(lr_payload["records"], raw_ccs):
        fifo.setdefault((rec.product_id, rec.launch_date.isoformat()), deque()).append((rec, cc))

    plays: list[CommercialPlay] = []
    for idx, line in enumerate(lr_report.lines):
        queue = fifo.get((line.product_id, line.launch_date))
        inp, req_cc = queue.popleft() if queue else (None, None)
        surcharge = _resolve_override_surcharge(line, inp)
        if surcharge > 0.0:
            ledger.record_override(OverrideTransaction(
                transaction_id=f"PC-{idx}-{line.product_id}", timestamp_iso=as_of.isoformat(), sku=line.product_id,
                units=max(1.0, float(line.sim_optimal_expedite_units or 1.0)),
                requester_cost_center=req_cc or "MKTG_CAMPAIGN", operational_credit_center="LOGISTICS_FREIGHT_EXPEDITE",
                standard_freight_cost=0.0, expedited_freight_cost=surcharge, justification="launch_readiness_expedite_override",
            ))
        if line.product_id in sku_states:
            plays.append(make_play(
                bucket="launch_blindage", st=sku_states[line.product_id], action=f"[{line.verdict.upper()}] {line.reason}",
                basket=baskets.get(line.product_id), override_surcharge_usd=surcharge,
                requires_human_signoff=(line.verdict != "green"), evidence_trail=line.reason,
                segment_or_channel=req_cc or "_all", predicted_stockout_days=float(line.exposure_gap_days or 0.0),
            ))
    return plays, ledger


def _reconcile_segment_cts(
    orders_df: pd.DataFrame,
    o_cols: dict[str, str | None],
    rates: ServiceCostRates,
    ledger: CommercialLedger,
) -> tuple[ReconciledSegmentMargin, ...]:
    odf = orders_df.copy()
    seg_col = o_cols["segment"] or "_seg"
    if not o_cols["segment"]:
        odf["_seg"] = "_all"
    odf["_rev_line"] = pd.to_numeric(odf[o_cols["quantity"]]).astype(float) * pd.to_numeric(odf[o_cols["sale_price"]]).astype(float)
    odf["_cogs_line"] = pd.to_numeric(odf[o_cols["quantity"]]).astype(float) * pd.to_numeric(odf[o_cols["unit_cost"]]).astype(float)
    acts = cost_to_serve_job.aggregate_segments(
        odf, segment_col=seg_col, revenue_col="_rev_line", qty_col=o_cols["quantity"],
        order_col=o_cols["order_id"], cogs_col="_cogs_line", returns_col=o_cols["returns"], freight_col=o_cols["freight"],
    )
    cost_to_serve_job.run(acts, rates=rates)
    return tuple(reconcile_with_cost_to_serve(act, rates, ledger, act.segment) for act in acts)


def _build_presale_draft_plays(
    *,
    presale_df: pd.DataFrame | None,
    meli_rpc: MeliCatalogRPC | None,
    sku_states: dict[str, SkuState],
    baskets: dict[str, BasketScreenResult],
    params: dict[str, Any],
) -> tuple[list[CommercialPlay], tuple[dict, ...]]:
    plays: list[CommercialPlay] = []
    drafts: list[dict] = []
    if presale_df is None or presale_df.empty or meli_rpc is None:
        return plays, ()
    queries = meli_presale_job._queries_from_frame(presale_df, params)
    if not queries:
        return plays, ()
    mp = meli_presale_job.run(queries, meli_rpc, demo=bool(params.get("meli_demo", False)))
    for cand in mp.scan.candidates:
        if cand.status == PRESALE_READY and cand.draft is not None:
            drafts.append(cand.draft)
            pid = cand.query.sku or (cand.product.product_id if cand.product else "MELI-DRAFT")
            st = sku_states.get(pid) or SkuState(
                pid, 0.0, 0.0, 0.0, 0.0, cand.query.price, float(cand.query.manufacturing_days),
                None, None, None, 0.0, 0.0, 0.0, None, None,
            )
            plays.append(make_play(
                bucket="meli_presale_draft", st=st,
                action=f"Review & publish MercadoLibre preventa draft ({cand.query.manufacturing_days}d lead).",
                basket=baskets.get(pid), proposed_price=cand.query.price, requires_human_signoff=True, evidence_trail=cand.reason,
            ))
    return plays, tuple(drafts)


def build_seo_launch_cts_presale(
    *, orders_df: pd.DataFrame, o_cols: dict[str, str | None], weekly_df: pd.DataFrame, latest_stock_df: pd.DataFrame,
    campaign_df: pd.DataFrame | None, presale_df: pd.DataFrame | None, classifications: list[SkuClassification],
    sku_states: dict[str, SkuState], baskets: dict[str, BasketScreenResult], as_of: datetime,
    meli_rpc: MeliCatalogRPC | None, rates: ServiceCostRates, params: dict[str, Any],
) -> tuple[list[CommercialPlay], tuple[ReconciledSegmentMargin, ...], CommercialLedger, tuple[dict, ...], list[str]]:
    seo_plays, notes = _build_seo_plays(
        weekly_df=weekly_df, classifications=classifications, sku_states=sku_states, baskets=baskets,
    )
    launch_plays, ledger = _build_launch_blindage_plays(
        campaign_df=campaign_df, latest_stock_df=latest_stock_df, sku_states=sku_states, baskets=baskets, as_of=as_of,
    )
    reconciled = _reconcile_segment_cts(orders_df, o_cols, rates, ledger)
    presale_plays, drafts = _build_presale_draft_plays(
        presale_df=presale_df, meli_rpc=meli_rpc, sku_states=sku_states, baskets=baskets, params=params,
    )
    return [*seo_plays, *launch_plays, *presale_plays], reconciled, ledger, drafts, notes
