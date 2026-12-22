"""Tests for src/basket_screen.py (complement cover risk & intra-category substitution)."""

from __future__ import annotations

import pytest

from src.basket_screen import STATUS_MEASURED, STATUS_NOT_MEASURED, screen_portfolio_baskets
from src.slotting_affinity import affinity_pairs


def test_complement_reuses_slotting_affinity_and_flags_stock_risk():
    orders = [
        ["HUB", "CABLE"],
        ["HUB", "CABLE"],
        ["HUB", "CABLE"],
        ["OTHER-1"],
        ["OTHER-2"],
        ["OTHER-3"],
    ]
    expected_pairs = {(p.sku_a, p.sku_b): p for p in affinity_pairs(orders, min_co_count=1)}
    expected_lift = expected_pairs[("CABLE", "HUB")].lift

    risky = screen_portfolio_baskets(
        orders=orders,
        target_skus=["HUB", "CABLE"],
        days_of_cover_by_sku={"HUB": 30.0, "CABLE": 5.0},
        push_window_days=14.0,
    )
    hub_r = risky["HUB"]
    assert hub_r.top_complement_sku == "CABLE"
    assert hub_r.complement_lift == pytest.approx(expected_lift)
    assert hub_r.complement_days_of_cover == pytest.approx(5.0)
    assert hub_r.complement_stock_risk is True

    healthy = screen_portfolio_baskets(
        orders=orders,
        target_skus=["HUB", "CABLE"],
        days_of_cover_by_sku={"HUB": 30.0, "CABLE": 21.0},
        push_window_days=14.0,
    )
    assert healthy["HUB"].complement_stock_risk is False


def test_intra_category_negative_correlation_flags_cannibalization():
    orders = [["SHOE-A"], ["SHOE-A"], ["SHOE-B"], ["SHOE-B"], ["SOCK-1", "SHOE-A"]]
    periods = {
        "W1": {"SHOE-A": (10.0, 100.0), "SHOE-B": (18.0, 100.0)},
        "W2": {"SHOE-A": (22.0, 75.0), "SHOE-B": (8.0, 100.0)},
        "W3": {"SHOE-A": (10.0, 100.0), "SHOE-B": (19.0, 100.0)},
        "W4": {"SHOE-A": (23.0, 75.0), "SHOE-B": (7.0, 100.0)},
        "W5": {"SHOE-A": (9.0, 100.0), "SHOE-B": (18.0, 100.0)},
        "W6": {"SHOE-A": (24.0, 75.0), "SHOE-B": (6.0, 100.0)},
    }
    res = screen_portfolio_baskets(
        orders=orders,
        target_skus=["SHOE-A", "SHOE-B"],
        category_by_sku={"SHOE-A": "Shoes", "SHOE-B": "Shoes"},
        period_sku_qty_price=periods,
        min_price_move_periods=4,
    )
    shoe_a = res["SHOE-A"]
    assert shoe_a.substitute_status == STATUS_MEASURED
    assert shoe_a.top_substitute_sku == "SHOE-B"
    assert shoe_a.substitute_correlation is not None and shoe_a.substitute_correlation < -0.25
    assert shoe_a.cannibalization_flag is True


def test_missing_category_or_price_moves_reports_not_measured():
    orders = [["SKU-1"], ["SKU-2"]]
    flat_periods = {
        f"W{k}": {"SKU-1": (10.0, 50.0), "SKU-2": (12.0, 50.0)}
        for k in range(1, 6)
    }
    res = screen_portfolio_baskets(
        orders=orders,
        target_skus=["SKU-1", "SKU-2"],
        category_by_sku={"SKU-1": "Cat"},
        period_sku_qty_price=flat_periods,
    )
    assert res["SKU-1"].substitute_status == STATUS_NOT_MEASURED
    assert res["SKU-1"].cannibalization_flag is False
    assert res["SKU-2"].substitute_status == STATUS_NOT_MEASURED
