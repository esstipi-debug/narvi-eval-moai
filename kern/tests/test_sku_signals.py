"""Tests for epistemic derived SKU signals and new event state domains."""

from __future__ import annotations

import pandas as pd
import pytest

from src.reconciliation import book_bias_pct, inventory_record_accuracy, reconcile
from src.sku_signals import (
    MeasuredSignal,
    compute_confirmed_theft,
    compute_ira_and_book_bias,
    compute_quality_signals,
    compute_unexplained_shrinkage,
    read_signals_from_state,
)
from src.state.store import StateStore
from src.state.system_state import SchemaValidationError, snapshot


def test_measured_signal_rejects_silent_zero_when_not_measured() -> None:
    with pytest.raises(ValueError, match="not_measured"):
        MeasuredSignal(
            name="confirmed_theft_rate",
            value=0.0,
            epistemic_class="not_measured",
            window_days=90,
            as_of="2026-06-01T00:00:00+00:00",
            numerator=None,
            denominator=None,
            sample_size=0,
        )


def test_reconciliation_fixes_empty_ira_and_zero_over_zero() -> None:
    assert inventory_record_accuracy([]) is None
    res = reconcile([{"product_id": "A", "system_qty": 0.0, "physical_qty": 0.0}])
    assert res[0].variance_pct == 0.0
    assert book_bias_pct(res) is None


def test_window_cutoffs_and_location_isolation_for_ira_and_bias() -> None:
    as_of = "2026-06-01T00:00:00+00:00"
    df = pd.DataFrame([
        # Exact lower boundary (90 days before): excluded (strictly > start)
        {
            "product_id": "SKU-1", "nosilo_id": "id-1", "location_id": "CD-1",
            "system_qty": 100.0, "physical_qty": 50.0,
            "counted_at": "2026-03-03T00:00:00+00:00",
        },
        # Inside window, CD-1
        {
            "product_id": "SKU-1", "nosilo_id": "id-1", "location_id": "CD-1",
            "system_qty": 100.0, "physical_qty": 90.0,
            "counted_at": "2026-05-15T00:00:00+00:00",
        },
        # Exact upper boundary, CD-1
        {
            "product_id": "SKU-1", "nosilo_id": "id-1", "location_id": "CD-1",
            "system_qty": 100.0, "physical_qty": 100.0,
            "counted_at": as_of,
        },
        # Future count: excluded
        {
            "product_id": "SKU-1", "nosilo_id": "id-1", "location_id": "CD-1",
            "system_qty": 100.0, "physical_qty": 10.0,
            "counted_at": "2026-06-02T00:00:00+00:00",
        },
        # Different location CD-2: excluded when location_id="CD-1"
        {
            "product_id": "SKU-1", "nosilo_id": "id-1", "location_id": "CD-2",
            "system_qty": 100.0, "physical_qty": 20.0,
            "counted_at": "2026-05-20T00:00:00+00:00",
        },
    ])
    res = compute_ira_and_book_bias(
        df, ["id-1", "id-missing"], as_of=as_of, window_days=90, location_id="CD-1"
    )
    ira_1, bias_1 = res["id-1"]
    assert ira_1.epistemic_class == "inferred_from_variance"
    assert ira_1.value == pytest.approx(0.5)
    assert ira_1.sample_size == 2
    assert bias_1.value == pytest.approx(-10.0 / 200.0)
    assert bias_1.numerator == pytest.approx(-10.0)
    assert bias_1.denominator == pytest.approx(200.0)

    ira_m, bias_m = res["id-missing"]
    assert ira_m.epistemic_class == "not_measured" and ira_m.value is None
    assert bias_m.epistemic_class == "not_measured" and bias_m.value is None


def test_unexplained_shrinkage_subtracts_explained_but_not_unclassified() -> None:
    as_of = "2026-06-01T00:00:00+00:00"
    counts = pd.DataFrame([
        {
            "product_id": "SKU-1", "nosilo_id": "id-1",
            "system_qty": 200.0, "physical_qty": 170.0,  # shortage = 30
            "counted_at": "2026-05-20T00:00:00+00:00",
        },
    ])
    adjs = pd.DataFrame([
        # Explained damage: -10 -> subtracted
        {
            "product_id": "SKU-1", "nosilo_id": "id-1",
            "qty_delta": -10.0, "reason_code": "DAMAGE",
            "posted_at": "2026-05-10T00:00:00+00:00",
        },
        # Unclassified adjustment: -12 -> NOT subtracted from unexplained shortage
        {
            "product_id": "SKU-1", "nosilo_id": "id-1",
            "qty_delta": -12.0, "reason_code": "UNCLASSIFIED",
            "posted_at": "2026-05-12T00:00:00+00:00",
        },
    ])
    shrink = compute_unexplained_shrinkage(
        counts, adjs, {"id-1": 1000.0, "id-zero": 0.0}, ["id-1", "id-zero"], as_of=as_of
    )
    assert shrink["id-1"].epistemic_class == "inferred_from_variance"
    assert shrink["id-1"].numerator == pytest.approx(20.0)
    assert shrink["id-1"].denominator == pytest.approx(1000.0)
    assert shrink["id-1"].value == pytest.approx(0.02)
    assert shrink["id-zero"].epistemic_class == "not_measured"
    assert shrink["id-zero"].value is None


def test_confirmed_theft_distinguishes_absent_security_log_from_measured_zero() -> None:
    as_of = "2026-06-01T00:00:00+00:00"
    throughput = {"id-1": 500.0, "id-2": 500.0}

    # No security log -> not_measured, NEVER 0.0
    no_log = compute_confirmed_theft(None, None, throughput, ["id-1", "id-2"], as_of=as_of)
    assert no_log["id-1"].epistemic_class == "not_measured"
    assert no_log["id-1"].value is None

    # Explicit security log present with theft only for id-1 (and non-theft FIRE for id-2)
    loss_log = pd.DataFrame([
        {
            "product_id": "SKU-1", "nosilo_id": "id-1",
            "qty_lost": 5.0, "confirmed_cause": "CONFIRMED_THEFT",
            "incident_at": "2026-05-10T00:00:00+00:00",
        },
        {
            "product_id": "SKU-2", "nosilo_id": "id-2",
            "qty_lost": 12.0, "confirmed_cause": "FIRE",
            "incident_at": "2026-05-11T00:00:00+00:00",
        },
    ])
    with_log = compute_confirmed_theft(loss_log, None, throughput, ["id-1", "id-2"], as_of=as_of)
    assert with_log["id-1"].epistemic_class == "observed_direct"
    assert with_log["id-1"].value == pytest.approx(5.0 / 500.0)
    assert with_log["id-2"].epistemic_class == "observed_direct"
    assert with_log["id-2"].value == pytest.approx(0.0)


def test_quality_signals_isolate_by_supplier() -> None:
    as_of = "2026-06-01T00:00:00+00:00"
    insp = pd.DataFrame([
        {
            "product_id": "SKU-1", "nosilo_id": "id-1", "supplier_id": "SUP-BAD",
            "lot_id": "L1", "inspected_qty": 100.0, "rejected_qty": 40.0,
            "inspected_at": "2026-05-01T00:00:00+00:00",
        },
        {
            "product_id": "SKU-1", "nosilo_id": "id-1", "supplier_id": "SUP-GOOD",
            "lot_id": "L2", "inspected_qty": 100.0, "rejected_qty": 0.0,
            "inspected_at": "2026-05-02T00:00:00+00:00",
        },
    ])
    bad_d, bad_lot = compute_quality_signals(insp, ["id-1"], as_of=as_of, supplier_id="SUP-BAD")["id-1"]
    good_d, good_lot = compute_quality_signals(insp, ["id-1"], as_of=as_of, supplier_id="SUP-GOOD")["id-1"]
    assert bad_d.value == pytest.approx(0.40)
    assert bad_lot.value == pytest.approx(1.0)
    assert good_d.value == pytest.approx(0.0)
    assert good_lot.value == pytest.approx(0.0)


def test_state_store_round_trip_and_domain_invariants(tmp_path) -> None:
    store = StateStore(tmp_path / "state")
    bad_adj = pd.DataFrame([{
        "product_id": "SKU-1", "qty_delta": -5.0, "reason_code": "MADE_UP",
        "posted_at": "2026-05-01T00:00:00+00:00",
    }])
    with pytest.raises(SchemaValidationError, match="reason_code"):
        snapshot("inventory_adjustments", bad_adj, "1", store=store)

    bad_qi = pd.DataFrame([{
        "product_id": "SKU-1", "lot_id": "L1",
        "inspected_qty": 10.0, "rejected_qty": 12.0,
        "inspected_at": "2026-05-01T00:00:00+00:00",
    }])
    with pytest.raises(SchemaValidationError, match="rejected_qty"):
        snapshot("quality_inspections", bad_qi, "1", store=store)

    snapshot("cycle_counts", pd.DataFrame([{
        "product_id": "SKU-1", "nosilo_id": "id-1",
        "system_qty": 100.0, "physical_qty": 90.0,
        "counted_at": "2026-05-10T00:00:00+00:00",
    }]), "1", store=store)
    snapshot("quality_inspections", pd.DataFrame([{
        "product_id": "SKU-1", "nosilo_id": "id-1", "lot_id": "L1",
        "inspected_qty": 50.0, "rejected_qty": 5.0,
        "inspected_at": "2026-05-12T00:00:00+00:00",
    }]), "1", store=store)

    signals = read_signals_from_state(
        store,
        ["id-1"],
        as_of="2026-06-01T00:00:00+00:00",
        throughput_by_key={"id-1": 200.0},
    )["id-1"]
    assert signals["ira_rate"].value == pytest.approx(0.0)
    assert signals["book_bias_pct"].value == pytest.approx(-0.10)
    assert signals["unexplained_shrinkage_rate"].value == pytest.approx(10.0 / 200.0)
    assert signals["observed_defect_rate"].value == pytest.approx(0.10)
    assert signals["observed_defect_rate"].source_cycles == ("1",)
    # loss_incidents domain never had a snapshot -> strictly not_measured
    assert signals["confirmed_theft_rate"].epistemic_class == "not_measured"
    assert signals["confirmed_theft_rate"].value is None
