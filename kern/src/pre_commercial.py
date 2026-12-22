"""Pure Pre-Commercial Playbook contract, opportunity ranking, and QA invariants.

Composes upstream supply-chain, cost-to-serve, competitor-market, SLV, and
basket-interaction outputs into a finished, margin-conserving action package
for Sales & Marketing. Zero disk/network I/O; zero writeback connectors.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field, replace

from src.commercial_ledger import CommercialLedger, ReconciledSegmentMargin

TOOL_KEY = "pre_commercial_playbook"

BUCKETS: tuple[str, ...] = (
    "offensive_oos_attack",
    "price_headroom_raise",
    "margin_defense_review",
    "slv_clearance_push",
    "perishable_salvage_push",
    "seo_inventory_push",
    "launch_blindage",
    "meli_presale_draft",
)
COMPLIANCE_STATUSES: tuple[str, ...] = (
    "passed",
    "soft_warning",
    "hard_blocked",
    "not_applicable",
)
ELASTICITY_STATUSES: tuple[str, ...] = (
    "ok",
    "needs_data",
    "heuristic_disclosed",
)


@dataclass(frozen=True)
class CommercialPlay:
    """One ranked, margin- and compliance-gated Sales & Marketing directive."""

    play_id: str
    rank: int
    bucket: str
    product_id: str
    segment_or_channel: str
    recommended_action: str
    current_price: float | None
    proposed_price: float | None
    proposed_price_low: float | None
    proposed_price_high: float | None
    discount_pct: float | None
    unlockable_net_margin_usd: float
    recoverable_cash_usd: float
    slv_bau_usd: float | None
    slv_promo_usd: float | None
    slv_delta_usd: float | None
    days_of_cover: float
    on_order_before_window: float | None
    top_complement_sku: str | None
    complement_lift: float | None
    complement_stock_risk: bool
    top_substitute_sku: str | None
    cannibalization_flag: bool
    compliance_status: str
    competitor_signal: str | None
    elasticity_status: str
    n_censored_excluded: int
    identification_caveat: str
    override_surcharge_usd: float
    requires_human_signoff: bool
    evidence_trail: str
    predicted_units: float = 0.0
    predicted_revenue: float = 0.0
    predicted_stockout_days: float = 0.0


@dataclass(frozen=True)
class ExcludedPlay:
    """Any SKU filtered or blocked from the shippable commercial package."""

    product_id: str
    bucket: str
    exclusion_reason: str


@dataclass(frozen=True)
class PreCommercialReport:
    """Complete QA-gated Pre-Commercial Playbook output."""

    cycle_id: str
    as_of: str
    market: str
    plays: tuple[CommercialPlay, ...]
    excluded: tuple[ExcludedPlay, ...]
    reconciled_segments: tuple[ReconciledSegmentMargin, ...]
    ledger_balanced: bool
    ledger_total_debits: float
    ledger_total_credits: float
    total_unlockable_net_margin_usd: float
    total_recoverable_cash_usd: float
    n_by_bucket: dict[str, int] = field(default_factory=dict)
    presale_drafts: tuple[dict, ...] = ()
    prior_cycle_summary: str = ""
    coverage_notes: tuple[str, ...] = ()
    summary: str = ""
    input_sku_universe: tuple[str, ...] = ()


def _filter_and_rank_plays(
    cycle_id: str,
    candidate_plays: Sequence[CommercialPlay],
    initial_excluded: Sequence[ExcludedPlay],
    input_sku_universe: Sequence[str],
) -> tuple[tuple[CommercialPlay, ...], tuple[ExcludedPlay, ...]]:
    accepted: list[CommercialPlay] = []
    excluded = list(initial_excluded)
    for play in candidate_plays:
        if play.compliance_status == "hard_blocked":
            excluded.append(ExcludedPlay(play.product_id, play.bucket, f"compliance_hard_blocked: {play.evidence_trail}"))
            continue
        if play.bucket == "slv_clearance_push" and play.slv_delta_usd is not None and play.slv_delta_usd <= 0.0:
            excluded.append(
                ExcludedPlay(play.product_id, play.bucket, f"slv_gate_blocked (delta={play.slv_delta_usd:.2f})")
            )
            continue
        accepted.append(play)

    accepted.sort(
        key=lambda p: (
            -p.unlockable_net_margin_usd,
            -p.recoverable_cash_usd,
            p.product_id,
            p.bucket,
            p.segment_or_channel,
        )
    )
    ranked = tuple(
        replace(
            p,
            rank=idx,
            play_id=p.play_id or f"{cycle_id}:{p.bucket}:{p.product_id}:{p.segment_or_channel}",
        )
        for idx, p in enumerate(accepted, start=1)
    )

    covered = {p.product_id for p in ranked} | {e.product_id for e in excluded}
    for sku in sorted(set(input_sku_universe)):
        if sku not in covered:
            excluded.append(ExcludedPlay(sku, "portfolio", "no_actionable_commercial_trigger"))

    excluded.sort(key=lambda e: (e.product_id, e.bucket, e.exclusion_reason))
    return ranked, tuple(excluded)


def assemble_playbook(
    *,
    cycle_id: str,
    as_of: str,
    market: str,
    input_sku_universe: Sequence[str],
    candidate_plays: Sequence[CommercialPlay],
    excluded_plays: Sequence[ExcludedPlay] = (),
    reconciled_segments: Sequence[ReconciledSegmentMargin] = (),
    ledger: CommercialLedger | None = None,
    presale_drafts: Sequence[dict] = (),
    prior_cycle_summary: str = "",
    coverage_notes: Sequence[str] = (),
) -> PreCommercialReport:
    """Gate, rank opportunity-first, conserve SKU universe coverage, and assemble report."""
    plays, excluded = _filter_and_rank_plays(
        cycle_id, candidate_plays, excluded_plays, input_sku_universe
    )
    n_by_bucket = {b: sum(1 for p in plays if p.bucket == b) for b in BUCKETS}
    total_margin = float(sum(p.unlockable_net_margin_usd for p in plays))
    total_cash = float(sum(p.recoverable_cash_usd for p in plays))

    debits = float(ledger.total_debits()) if ledger is not None else 0.0
    credits = float(ledger.total_credits()) if ledger is not None else 0.0
    balanced = bool(ledger.is_balanced()) if ledger is not None else True

    summary = (
        f"Pre-Commercial Playbook [{cycle_id}, market={market}]: {len(plays)} ranked play(s) "
        f"(${total_margin:,.2f} unlockable net margin, ${total_cash:,.2f} recoverable cash); "
        f"{len(excluded)} excluded/no-trigger SKU entry(ies)."
    )
    return PreCommercialReport(
        cycle_id=cycle_id,
        as_of=as_of,
        market=market,
        plays=plays,
        excluded=excluded,
        reconciled_segments=tuple(reconciled_segments),
        ledger_balanced=balanced,
        ledger_total_debits=debits,
        ledger_total_credits=credits,
        total_unlockable_net_margin_usd=total_margin,
        total_recoverable_cash_usd=total_cash,
        n_by_bucket=n_by_bucket,
        presale_drafts=tuple(presale_drafts),
        prior_cycle_summary=prior_cycle_summary,
        coverage_notes=tuple(coverage_notes),
        summary=summary,
        input_sku_universe=tuple(sorted(set(input_sku_universe))),
    )


def _check_play_invariants(play: CommercialPlay, expected_rank: int) -> list[str]:
    issues: list[str] = []
    if play.rank != expected_rank:
        issues.append(f"{play.play_id}: expected rank {expected_rank}, got {play.rank}")
    if play.bucket not in BUCKETS:
        issues.append(f"{play.play_id}: invalid bucket {play.bucket!r}")
    if play.compliance_status not in COMPLIANCE_STATUSES:
        issues.append(f"{play.play_id}: invalid compliance_status {play.compliance_status!r}")
    if play.elasticity_status not in ELASTICITY_STATUSES:
        issues.append(f"{play.play_id}: invalid elasticity_status {play.elasticity_status!r}")

    finite_fields = (
        ("unlockable_net_margin_usd", play.unlockable_net_margin_usd),
        ("recoverable_cash_usd", play.recoverable_cash_usd),
        ("override_surcharge_usd", play.override_surcharge_usd),
        ("predicted_units", play.predicted_units),
        ("predicted_revenue", play.predicted_revenue),
        ("predicted_stockout_days", play.predicted_stockout_days),
    )
    for name, val in finite_fields:
        if not math.isfinite(val):
            issues.append(f"{play.play_id}: non-finite {name}={val!r}")
    for opt_name in (
        "current_price", "proposed_price", "proposed_price_low", "proposed_price_high",
        "discount_pct", "slv_bau_usd", "slv_promo_usd", "slv_delta_usd",
        "on_order_before_window", "complement_lift",
    ):
        val = getattr(play, opt_name)
        if val is not None and not math.isfinite(val):
            issues.append(f"{play.play_id}: non-finite {opt_name}={val!r}")
    if math.isnan(play.days_of_cover) or play.days_of_cover < 0.0:
        issues.append(f"{play.play_id}: invalid days_of_cover={play.days_of_cover!r}")

    if play.compliance_status == "hard_blocked":
        issues.append(f"{play.play_id}: hard_blocked play cannot ship")
    if play.bucket == "price_headroom_raise" and play.elasticity_status == "needs_data" and play.proposed_price is not None:
        issues.append(f"{play.play_id}: fabricated proposed_price while elasticity_status == 'needs_data'")
    if play.elasticity_status == "ok" and play.proposed_price is not None and not play.identification_caveat.strip():
        issues.append(f"{play.play_id}: elasticity-priced play missing identification_caveat")
    if play.bucket == "slv_clearance_push" and play.slv_delta_usd is not None and play.slv_delta_usd <= 0.0:
        issues.append(f"{play.play_id}: slv_clearance_push has non-positive slv_delta_usd={play.slv_delta_usd:.2f}")
    if play.bucket == "meli_presale_draft" and not play.requires_human_signoff:
        issues.append(f"{play.play_id}: meli_presale_draft must require human signoff")
    return issues


def verify_pre_commercial(report: PreCommercialReport) -> list[str]:
    """Enforce all 8 blocking QA invariants on a PreCommercialReport."""
    issues: list[str] = []
    for name, val in (
        ("total_unlockable_net_margin_usd", report.total_unlockable_net_margin_usd),
        ("total_recoverable_cash_usd", report.total_recoverable_cash_usd),
        ("ledger_total_debits", report.ledger_total_debits),
        ("ledger_total_credits", report.ledger_total_credits),
    ):
        if not math.isfinite(val):
            issues.append(f"non-finite {name}={val!r}")

    if not report.ledger_balanced or abs(report.ledger_total_debits - report.ledger_total_credits) >= 1e-6:
        issues.append(
            f"commercial ledger unbalanced (debits={report.ledger_total_debits}, credits={report.ledger_total_credits})"
        )
    for seg in report.reconciled_segments:
        if not seg.is_margin_conserved or seg.reconciliation_error >= 1e-6:
            issues.append(
                f"margin conservation broken for segment {seg.segment!r}: err={seg.reconciliation_error}"
            )

    for idx, play in enumerate(report.plays, start=1):
        issues.extend(_check_play_invariants(play, idx))

    accounted = {p.product_id for p in report.plays} | {e.product_id for e in report.excluded}
    missing_universe = sorted(set(report.input_sku_universe) - accounted)
    if missing_universe:
        issues.append(f"silent SKU drops violating universe conservation: {missing_universe}")

    return issues


def pre_commercial_passed(report: PreCommercialReport) -> bool:
    """True when zero QA invariants fail."""
    return len(verify_pre_commercial(report)) == 0
