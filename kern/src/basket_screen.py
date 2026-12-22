"""Basket complement cover and intra-category cannibalization screen.

Reuses ``src.slotting_affinity.affinity_pairs`` verbatim for pairwise basket
lift and adds complement stock-cover risk + intra-category substitution screens.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np

from src.slotting_affinity import AffinityPair, affinity_pairs

STATUS_MEASURED = "measured"
STATUS_NOT_MEASURED = "not_measured"


@dataclass(frozen=True)
class BasketScreenResult:
    """Complement affinity and intra-category substitution diagnostics for one SKU."""

    product_id: str
    top_complement_sku: str | None
    complement_lift: float | None
    complement_co_count: int
    complement_days_of_cover: float | None
    complement_stock_risk: bool
    top_substitute_sku: str | None
    substitute_correlation: float | None
    substitute_co_occurrence_lift: float | None
    substitute_status: str
    cannibalization_flag: bool
    note: str


def _index_affinity_pairs(
    orders: Sequence[Sequence[str]],
) -> tuple[dict[tuple[str, str], AffinityPair], dict[str, list[tuple[str, AffinityPair]]], set[str]]:
    pairs = affinity_pairs(orders, min_co_count=1)
    by_pair: dict[tuple[str, str], AffinityPair] = {}
    by_sku: dict[str, list[tuple[str, AffinityPair]]] = {}
    for p in pairs:
        by_pair[(p.sku_a, p.sku_b)] = p
        by_sku.setdefault(p.sku_a, []).append((p.sku_b, p))
        by_sku.setdefault(p.sku_b, []).append((p.sku_a, p))
    order_skus = {str(sku) for basket in orders for sku in basket}
    return by_pair, by_sku, order_skus


def _pair_lift(by_pair: Mapping[tuple[str, str], AffinityPair], sku_1: str, sku_2: str) -> float:
    key = (sku_1, sku_2) if sku_1 < sku_2 else (sku_2, sku_1)
    pair = by_pair.get(key)
    return float(pair.lift) if pair is not None else 0.0


def _best_complement(
    partners: Sequence[tuple[str, AffinityPair]],
    days_of_cover_by_sku: Mapping[str, float],
    push_window_days: float,
    min_co_count: int,
    min_complement_lift: float,
) -> tuple[str | None, float | None, int, float | None, bool]:
    eligible = [(o, p) for o, p in partners if p.co_count >= min_co_count and p.lift > min_complement_lift]
    if not eligible:
        return None, None, 0, None, False
    best_sku, best_pair = max(eligible, key=lambda item: (item[1].lift, item[1].co_count, item[0]))
    doc_raw = days_of_cover_by_sku.get(best_sku)
    doc = float(doc_raw) if doc_raw is not None else None
    stock_risk = bool(doc is not None and math.isfinite(doc) and doc < push_window_days)
    return best_sku, float(best_pair.lift), int(best_pair.co_count), doc, stock_risk


def _peer_price_move_corr(
    sku: str,
    peer: str,
    periods: Sequence[str],
    period_sku_qty_price: Mapping[str, Mapping[str, tuple[float, float]]],
    min_price_move_periods: int,
) -> float | None:
    focal_deltas: list[float] = []
    peer_deltas: list[float] = []
    for t_prev, t_curr in zip(periods, periods[1:]):
        r0, r1 = period_sku_qty_price[t_prev], period_sku_qty_price[t_curr]
        if sku not in r0 or sku not in r1 or peer not in r0 or peer not in r1:
            continue
        q_f0, p_f0 = r0[sku]
        q_f1, p_f1 = r1[sku]
        if abs(float(p_f1) - float(p_f0)) <= 1e-9:
            continue
        focal_deltas.append(float(q_f1) - float(q_f0))
        peer_deltas.append(float(r1[peer][0]) - float(r0[peer][0]))
    if len(focal_deltas) < min_price_move_periods:
        return None
    arr_f, arr_p = np.asarray(focal_deltas, dtype=float), np.asarray(peer_deltas, dtype=float)
    if float(np.std(arr_f)) <= 1e-12 or float(np.std(arr_p)) <= 1e-12:
        return None
    corr = float(np.corrcoef(arr_f, arr_p)[0, 1])
    return corr if math.isfinite(corr) else None


def _screen_substitutes(
    sku: str,
    *,
    category_by_sku: Mapping[str, str],
    period_sku_qty_price: Mapping[str, Mapping[str, tuple[float, float]]],
    by_pair: Mapping[tuple[str, str], AffinityPair],
    max_substitute_corr: float,
    min_price_move_periods: int,
) -> tuple[str | None, float | None, float | None, str, bool, str]:
    category = str(category_by_sku.get(sku) or "").strip()
    if not category or not period_sku_qty_price:
        return None, None, None, STATUS_NOT_MEASURED, False, "no category or period price-move history"
    peers = [
        o for o, cat in category_by_sku.items()
        if o != sku and str(cat or "").strip() == category and _pair_lift(by_pair, sku, o) < 1.0
    ]
    if not peers:
        return None, None, None, STATUS_NOT_MEASURED, False, "no intra-category low-cooccurrence peers"

    periods = sorted(period_sku_qty_price)
    evaluable = [
        (peer, corr, _pair_lift(by_pair, sku, peer))
        for peer in peers
        if (corr := _peer_price_move_corr(sku, peer, periods, period_sku_qty_price, min_price_move_periods)) is not None
    ]
    if not evaluable:
        return None, None, None, STATUS_NOT_MEASURED, False, f"fewer than {min_price_move_periods} shared price-move periods"

    best_peer, best_corr, best_lift = min(evaluable, key=lambda x: (x[1], x[0]))
    if best_corr <= max_substitute_corr:
        return best_peer, best_corr, best_lift, STATUS_MEASURED, True, f"negative price-move correlation ({best_corr:.2f}) with {best_peer}"
    return None, None, None, STATUS_MEASURED, False, f"checked {len(evaluable)} peer(s); no cannibalization below {max_substitute_corr:.2f}"


def screen_portfolio_baskets(
    *,
    orders: Sequence[Sequence[str]],
    target_skus: Sequence[str] | None = None,
    days_of_cover_by_sku: Mapping[str, float] | None = None,
    push_window_days: float = 14.0,
    category_by_sku: Mapping[str, str] | None = None,
    period_sku_qty_price: Mapping[str, Mapping[str, tuple[float, float]]] | None = None,
    min_co_count: int = 2,
    min_complement_lift: float = 1.0,
    max_substitute_corr: float = -0.25,
    min_price_move_periods: int = 4,
) -> dict[str, BasketScreenResult]:
    """Evaluate complement stock risk and intra-category substitution across a SKU portfolio."""
    if push_window_days <= 0.0 or min_co_count < 1 or min_price_move_periods < 2:
        raise ValueError("push_window_days > 0, min_co_count >= 1, min_price_move_periods >= 2 required")
    doc_map, cat_map, period_map = days_of_cover_by_sku or {}, category_by_sku or {}, period_sku_qty_price or {}
    by_pair, by_sku, order_skus = _index_affinity_pairs(orders)
    universe = sorted(set(target_skus or ()) | order_skus | set(cat_map))
    results: dict[str, BasketScreenResult] = {}
    for sku in universe:
        c_sku, c_lift, c_co, c_doc, c_risk = _best_complement(
            by_sku.get(sku, ()), doc_map, push_window_days, min_co_count, min_complement_lift
        )
        s_sku, s_corr, s_lift, s_stat, c_flag, note = _screen_substitutes(
            sku, category_by_sku=cat_map, period_sku_qty_price=period_map,
            by_pair=by_pair, max_substitute_corr=max_substitute_corr, min_price_move_periods=min_price_move_periods,
        )
        results[sku] = BasketScreenResult(
            product_id=sku, top_complement_sku=c_sku, complement_lift=c_lift, complement_co_count=c_co,
            complement_days_of_cover=c_doc, complement_stock_risk=c_risk, top_substitute_sku=s_sku,
            substitute_correlation=s_corr, substitute_co_occurrence_lift=s_lift, substitute_status=s_stat,
            cannibalization_flag=c_flag, note=note,
        )
    return results
