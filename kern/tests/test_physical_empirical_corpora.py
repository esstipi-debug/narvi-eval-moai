"""Empirical corpora & statutory oracle tests for ``src/physical/`` and ``src/logistics/``.

Splits cleanly into:
1. Always-offline deterministic statutory, tariff, mathematical, and anonymized
   Chile DIN replay tests (0 network, 0 external cache files).
2. Full-corpus empirical tests (P1 SNA DIN ZIP, P3 Olist, P4 Packaging Masters,
   P5 USAID SCMS + OR-Library + Mendeley EUR, P6 Industrial 3D WMS + Slotwise)
   read exclusively via ``scripts.physical_benchmark_datasets`` from
   ``default_cache_dir()`` (respecting ``KERN_BENCHMARK_CACHE_DIR``) and skipped
   cleanly via ``skipif`` when external cache files are absent.
"""

from __future__ import annotations

import csv
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from scripts.physical_benchmark_datasets import (
    default_cache_dir,
    run_suite_p1_sna_din,
    run_suite_p2_port_tariffs,
    run_suite_p3_olist,
    run_suite_p4_packaging_masters,
    run_suite_p5_scms_and_3d,
    run_suite_p6_wms_and_statutes,
)
from scripts.validacion_ciega_din import (
    BlindLeakError,
    DinOracle,
    assert_no_blind_leak,
    validate_blind_din_commercial_slice,
)
from src.logistics.hazmat import (
    HazmatItem,
    SegregationLevel,
    check_hazmat_compatibility,
    validate_manifest_hazmat,
)
from src.physical import (
    CargoLine,
    CustomsClock,
    CustomsThresholdRule,
    FxSnapshot,
    ImportShipment,
    PortFeeBracket,
    ShipmentLine,
    WeightBreakTier,
    container_20ft,
    container_40hc_reefer,
    evaluate_equipment_load,
    intermodal_effective_payload_kg,
    rate_with_deficit_weight,
    valuate_shipment,
)
from src.physical.units import e6_to_decimal

_FORMAL_DIN_RULE = CustomsThresholdRule(low_value_ad_valorem_exempt=False)


def _cache_dir() -> Path:
    return default_cache_dir()


def _missing_cache(*rel_paths: str) -> bool:
    base = _cache_dir()
    return any(not (base / rel).is_file() for rel in rel_paths)


# ── 1. Always-Offline P1: Anonymized SNA DIN Blind Replay + Dual FX + Leaks ───


def test_p1_offline_blind_din_replay_cod_seg_2_tlc_general_and_dual_fx(tmp_path: Path) -> None:
    """Authentic anonymized mass-only SNA Feb-2026 commercial vectors + dual FX & leak guard."""
    # Vector A: COD_SEG == '2' (2% theoretical CNA insurance) + general 6% + 19% IVA (NUMENCRIPTADO 23346635)
    slice_cod_seg_2 = {
        "shipment_id": "SNA-ANON-23346635",
        "mode": "COURIER",
        "incoterm": "FOB",
        "currency": "USD",
        "gross_weight_kg": "118",
        "international_freight": "590.00",
        "uninsured": True,
        "lines": [
            {
                "sku_id": "1:87082950",
                "qty": "90.7692",
                "unit_price": "102.457662",
                "hs_code": "87082950",
                "duty_rate": "0.06",
            }
        ],
    }
    oracle_cod_seg_2 = DinOracle(
        case_id="SNA-ANON-23346635",
        fob_usd=Decimal("9300.00"),
        freight_usd=Decimal("590.00"),
        insurance_usd=Decimal("186.00"),
        cif_usd=Decimal("10076.00"),
        ad_valorem_usd=Decimal("604.56"),
        iva_usd=Decimal("2029.31"),
        mode="COURIER",
        uninsured=True,
        expect_theoretical_insurance_2pct=True,
        dolar_aduanero_clp=Decimal("857.95"),
        gross_weight_kg=Decimal("118"),
    )
    res_c2 = validate_blind_din_commercial_slice(
        slice_cod_seg_2,
        oracle_cod_seg_2,
        threshold_rule=_FORMAL_DIN_RULE,
        tolerance_usd=Decimal("0.02"),
    )
    assert res_c2.verdict == "PASS"
    assert res_c2.failures == ()
    cmp_c2 = {c.metric: c for c in res_c2.comparisons}
    assert Decimal(cmp_c2["cif_usd"].delta) <= Decimal("0.02")
    assert Decimal(cmp_c2["iva_usd"].delta) <= Decimal("0.02")
    assert cmp_c2["theoretical_insurance_2pct"].passed is True
    assert res_c2.clp_summary["dolar_aduanero_clp"] == "857.95"

    # Vector B: TLC 0% Ad Valorem + actual insurance (NUMENCRIPTADO 23361693)
    slice_tlc = {
        "shipment_id": "SNA-ANON-23361693",
        "mode": "FCL",
        "incoterm": "FOB",
        "currency": "USD",
        "gross_weight_kg": "15760",
        "international_freight": "1800.00",
        "international_insurance": "125.00",
        "uninsured": False,
        "tlc_origin_certified": True,
        "lines": [
            {
                "sku_id": "1:40112000",
                "qty": "250",
                "unit_price": "128.72",
                "hs_code": "40112000",
                "duty_rate": "0",
            }
        ],
    }
    oracle_tlc = DinOracle(
        case_id="SNA-ANON-23361693",
        fob_usd=Decimal("32180.00"),
        freight_usd=Decimal("1800.00"),
        insurance_usd=Decimal("125.00"),
        cif_usd=Decimal("34105.00"),
        ad_valorem_usd=Decimal("0.00"),
        iva_usd=Decimal("6479.95"),
        mode="FCL",
        uninsured=False,
        expect_theoretical_insurance_2pct=False,
        dolar_aduanero_clp=Decimal("857.95"),
        gross_weight_kg=Decimal("15760"),
    )
    res_tlc = validate_blind_din_commercial_slice(
        slice_tlc,
        oracle_tlc,
        threshold_rule=_FORMAL_DIN_RULE,
        tolerance_usd=Decimal("0.02"),
    )
    assert res_tlc.verdict == "PASS"
    assert res_tlc.failures == ()
    cmp_tlc = {c.metric: c for c in res_tlc.comparisons}
    assert Decimal(cmp_tlc["cif_usd"].delta) <= Decimal("0.02")
    assert Decimal(cmp_tlc["iva_usd"].delta) <= Decimal("0.02")

    # Vector C: General 6% + 19% IVA multi-line mass-only FCL (NUMENCRIPTADO 23358119)
    slice_gen = {
        "shipment_id": "SNA-ANON-23358119",
        "mode": "FCL",
        "incoterm": "FOB",
        "currency": "USD",
        "international_freight": "350.00",
        "international_insurance": "60.00",
        "uninsured": False,
        "lines": [
            {
                "sku_id": "1:30051020",
                "qty": "191.3",
                "unit_price": "46.785154",
                "gross_weight_kg": "195.944586",
                "hs_code": "30051020",
                "duty_rate": "0.06",
            },
            {
                "sku_id": "2:30067000",
                "qty": "15.1615",
                "unit_price": "59.360881",
                "gross_weight_kg": "19.706100",
                "hs_code": "30067000",
                "duty_rate": "0.06",
            },
            {
                "sku_id": "3:39123100",
                "qty": "3.6385",
                "unit_price": "59.365123",
                "gross_weight_kg": "4.749314",
                "hs_code": "39123100",
                "duty_rate": "0.06",
            },
        ],
    }
    oracle_gen = DinOracle(
        case_id="SNA-ANON-23358119",
        fob_usd=Decimal("10066.00"),
        freight_usd=Decimal("350.00"),
        insurance_usd=Decimal("60.00"),
        cif_usd=Decimal("10476.00"),
        ad_valorem_usd=Decimal("628.56"),
        iva_usd=Decimal("2109.87"),
        mode="FCL",
        uninsured=False,
        expect_theoretical_insurance_2pct=False,
        dolar_aduanero_clp=Decimal("857.95"),
        gross_weight_kg=Decimal("220.4"),
    )
    res_gen = validate_blind_din_commercial_slice(
        slice_gen,
        oracle_gen,
        threshold_rule=_FORMAL_DIN_RULE,
        tolerance_usd=Decimal("0.02"),
    )
    assert res_gen.verdict == "PASS"
    assert res_gen.failures == ()
    cmp_gen = {c.metric: c for c in res_gen.comparisons}
    assert Decimal(cmp_gen["cif_usd"].delta) <= Decimal("0.02")
    assert Decimal(cmp_gen["iva_usd"].delta) <= Decimal("0.02")

    # Dual FX check: Dólar Aduanero 857.95 (taxes) vs financial spot 945.50 (inventory) + |Δ| == 0
    dual_fx = FxSnapshot("USD", "CLP", customs_rate=Decimal("857.95"), spot_rate=Decimal("945.50"))
    sh_dual = ImportShipment(
        shipment_id="SNA-DUAL-FX-23346635",
        mode="COURIER",
        incoterm="FOB",
        currency="USD",
        lines=(
            ShipmentLine(
                sku_id="1:87082950",
                qty=Decimal("90.7692"),
                invoice_unit_price_e6=102_457_662,
                gross_weight_kg=Decimal("118"),
                hs_code="87082950",
                duty_rate=Decimal("0.06"),
            ),
        ),
        international_freight_e6=590_000_000,
        uninsured=True,
        fx=dual_fx,
        threshold_rule=_FORMAL_DIN_RULE,
    )
    val_dual = valuate_shipment(sh_dual, reporting_currency="CLP")
    assert val_dual.status == "PASSED"
    assert val_dual.proration_conservation_delta_e6 == 0
    assert val_dual.theoretical_insurance_applied is True
    assert val_dual.actual_insurance_total_e6 == 0
    assert abs(e6_to_decimal(val_dual.cif_total_e6 or 0) - Decimal("10076.00")) <= Decimal("0.02")
    assert abs(e6_to_decimal(val_dual.customs_vat_cash_outflow_e6 or 0) - Decimal("2029.31") * Decimal("857.95")) <= Decimal("10")
    expected_inv_clp = (
        Decimal("9300.00") * Decimal("945.50")
        + Decimal("590.00") * Decimal("945.50")
        + Decimal("604.56") * Decimal("857.95")
    )
    assert abs(e6_to_decimal(val_dual.inventory_landed_cost_e6 or 0) - expected_inv_clp) <= Decimal("20")

    # BlindLeakError on forbidden DIN keys & CSV columns
    with pytest.raises(BlindLeakError, match="BLIND_LEAK_DETECTED"):
        validate_blind_din_commercial_slice({**slice_tlc, "CIF_USD": "34105.00"}, oracle_tlc)
    with pytest.raises(BlindLeakError, match="BLIND_LEAK_DETECTED"):
        validate_blind_din_commercial_slice(
            {**slice_tlc, "lines": [{**slice_tlc["lines"][0], "MON_178": "6479.95"}]},
            oracle_tlc,
        )

    leak_csv = tmp_path / "commercial_with_leak.csv"
    with leak_csv.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["shipment_id", "FOB", "CIF", "VALAD", "MON_178"])
        writer.writerow(["SH-1", "1000", "1200", "72", "241.68"])
    with pytest.raises(BlindLeakError, match="BLIND_LEAK_DETECTED"):
        assert_no_blind_leak(leak_csv)


# ── 2. Always-Offline P2: Chile Carrier & Port Tariff Schedules ───────────────


def test_p2_offline_chile_carrier_and_port_tariff_schedules() -> None:
    """Hapag-Lloyd Apr-2026, Maersk Jun-2025, TPS Valparaíso Oct-2026 & STI San Antonio."""
    discharge = date(2026, 4, 1)

    def _eval_days(clock: CustomsClock, days: int, *, combined: bool = False, equipment_count: int = 1) -> int:
        end_dt = discharge + timedelta(days=days - 1)
        ev = clock.evaluate(end_dt, end_dt if combined else None, equipment_count=equipment_count)
        assert ev.total_e6 is not None
        return ev.total_e6

    # Hapag-Lloyd Apr-2026 (Combined D&D, inclusive calendar days)
    hapag_20gp = CustomsClock(
        "HAPAG-20GP",
        eta_date=discharge,
        discharge_date=discharge,
        free_days_demurrage=5,
        combined_dd=True,
        inclusive_calendar_days=True,
        demurrage_brackets=(PortFeeBracket(1, 6, 105_000_000), PortFeeBracket(7, None, 135_000_000)),
    )
    hapag_40hc = CustomsClock(
        "HAPAG-40HC",
        eta_date=discharge,
        discharge_date=discharge,
        free_days_demurrage=5,
        combined_dd=True,
        inclusive_calendar_days=True,
        demurrage_brackets=(PortFeeBracket(1, 6, 125_000_000), PortFeeBracket(7, None, 155_000_000)),
    )
    hapag_rf = CustomsClock(
        "HAPAG-REEFER",
        eta_date=discharge,
        discharge_date=discharge,
        free_days_demurrage=2,
        combined_dd=True,
        inclusive_calendar_days=True,
        demurrage_brackets=(PortFeeBracket(1, 4, 200_000_000), PortFeeBracket(5, None, 260_000_000)),
    )
    assert e6_to_decimal(_eval_days(hapag_20gp, 5, combined=True)) == Decimal("0")
    assert e6_to_decimal(_eval_days(hapag_20gp, 15, combined=True)) == Decimal("1170")
    assert e6_to_decimal(_eval_days(hapag_40hc, 5, combined=True)) == Decimal("0")
    assert e6_to_decimal(_eval_days(hapag_40hc, 15, combined=True)) == Decimal("1370")
    assert e6_to_decimal(_eval_days(hapag_rf, 2, combined=True)) == Decimal("0")
    assert e6_to_decimal(_eval_days(hapag_rf, 8, combined=True)) == Decimal("1320")

    # Maersk Jun-2025 tiers
    maersk_20 = CustomsClock(
        "MAERSK-20DRY",
        eta_date=discharge,
        discharge_date=discharge,
        free_days_demurrage=5,
        combined_dd=True,
        inclusive_calendar_days=True,
        demurrage_brackets=(
            PortFeeBracket(1, 5, 110_000_000),
            PortFeeBracket(6, 16, 140_000_000),
            PortFeeBracket(17, None, 185_000_000),
        ),
    )
    maersk_40 = CustomsClock(
        "MAERSK-40DRY",
        eta_date=discharge,
        discharge_date=discharge,
        free_days_demurrage=5,
        combined_dd=True,
        inclusive_calendar_days=True,
        demurrage_brackets=(
            PortFeeBracket(1, 5, 130_000_000),
            PortFeeBracket(6, 16, 160_000_000),
            PortFeeBracket(17, None, 205_000_000),
        ),
    )
    maersk_40rf = CustomsClock(
        "MAERSK-40RF",
        eta_date=discharge,
        discharge_date=discharge,
        free_days_demurrage=3,
        combined_dd=True,
        inclusive_calendar_days=True,
        demurrage_brackets=(
            PortFeeBracket(1, 3, 210_000_000),
            PortFeeBracket(4, 18, 270_000_000),
            PortFeeBracket(19, None, 320_000_000),
        ),
    )
    assert e6_to_decimal(_eval_days(maersk_20, 12, combined=True)) == Decimal("830")
    assert e6_to_decimal(_eval_days(maersk_40, 23, combined=True)) == Decimal("2820")
    assert e6_to_decimal(_eval_days(maersk_40rf, 7, combined=True)) == Decimal("900")

    # TPS Valparaíso Oct-2026: STD 40' (D5=$961.96, D10=$1,846.74) & IMO 40' (D1=$273.74, direct discharge)
    tps_std40 = CustomsClock(
        "TPS-STD40-OCT2026",
        eta_date=discharge,
        discharge_date=discharge,
        free_days_demurrage=0,
        free_days_storage=0,
        inclusive_calendar_days=True,
        demurrage_brackets=(PortFeeBracket(1, None, 0),),
        storage_brackets=(
            PortFeeBracket(1, 1, 198_400_000),
            PortFeeBracket(2, 5, 190_890_000),
            PortFeeBracket(6, 6, 226_740_000),
            PortFeeBracket(7, None, 164_510_000),
        ),
    )
    assert e6_to_decimal(_eval_days(tps_std40, 1)) == Decimal("198.40")
    assert e6_to_decimal(_eval_days(tps_std40, 5)) == Decimal("961.96")
    assert e6_to_decimal(_eval_days(tps_std40, 10)) == Decimal("1846.74")

    tps_imo40 = CustomsClock(
        "TPS-IMO40-OCT2026",
        eta_date=discharge,
        discharge_date=discharge,
        free_days_demurrage=9999,
        free_days_storage=5,
        is_hazmat_direct_discharge=True,
        inclusive_calendar_days=True,
        demurrage_brackets=(PortFeeBracket(1, None, 0),),
        storage_brackets=(
            PortFeeBracket(1, 1, 273_740_000),
            PortFeeBracket(2, 5, 459_842_500),
            PortFeeBracket(6, 6, 618_240_000),
            PortFeeBracket(7, None, 441_880_000),
        ),
    )
    assert e6_to_decimal(_eval_days(tps_imo40, 1)) == Decimal("273.74")
    assert e6_to_decimal(_eval_days(tps_imo40, 5)) == Decimal("2113.11")
    assert e6_to_decimal(_eval_days(tps_imo40, 10)) == Decimal("4498.87")

    # STI San Antonio: 40' Dry storage Day-1 free -> Day-2 $247.77 cliff + TAR 201/202/832 Reefer
    sti_40dry = CustomsClock(
        "STI-351-40DRY",
        eta_date=discharge,
        discharge_date=discharge,
        free_days_demurrage=9999,
        free_days_storage=1,
        inclusive_calendar_days=True,
        storage_brackets=(
            PortFeeBracket(1, 1, 247_770_000),
            PortFeeBracket(2, 4, 208_563_333),
            PortFeeBracket(5, 9, 201_408_000),
        ),
    )
    assert e6_to_decimal(_eval_days(sti_40dry, 1)) == Decimal("0")
    assert e6_to_decimal(_eval_days(sti_40dry, 2)) == Decimal("247.77")
    assert abs(e6_to_decimal(_eval_days(sti_40dry, 5)) - Decimal("873.46")) <= Decimal("0.01")
    assert abs(e6_to_decimal(_eval_days(sti_40dry, 10)) - Decimal("1880.50")) <= Decimal("0.01")

    # STI TAR 201 ($43.60 fixed connect) + TAR 202 ($78.50 day-1) + TAR 832 ($79.20/day post day-1)
    sti_rf_tar201_832 = CustomsClock(
        "STI-TAR201-832",
        eta_date=discharge,
        discharge_date=discharge,
        free_days_demurrage=9999,
        is_reefer=True,
        reefer_plugin_free_days=0,
        reefer_plugin_daily_rate_e6=79_200_000,
        reefer_fixed_connect_fee_e6=43_600_000,
        inclusive_calendar_days=True,
    )
    assert e6_to_decimal(_eval_days(sti_rf_tar201_832, 3)) == Decimal("281.20")
    assert e6_to_decimal(_eval_days(sti_rf_tar201_832, 3, equipment_count=2)) == Decimal("562.40")
    ev_before_discharge = sti_rf_tar201_832.evaluate(discharge - timedelta(days=1))
    assert ev_before_discharge.total_e6 == 0

    sti_rf_day1_step = CustomsClock(
        "STI-TAR201-202-832",
        eta_date=discharge,
        discharge_date=discharge,
        free_days_demurrage=9999,
        is_reefer=True,
        reefer_plugin_free_days=1,
        reefer_plugin_daily_rate_e6=79_200_000,
        reefer_fixed_connect_fee_e6=43_600_000 + 78_500_000,
        inclusive_calendar_days=True,
    )
    assert e6_to_decimal(_eval_days(sti_rf_day1_step, 1)) == Decimal("122.10")
    assert e6_to_decimal(_eval_days(sti_rf_day1_step, 2)) == Decimal("201.30")
    assert e6_to_decimal(_eval_days(sti_rf_day1_step, 3)) == Decimal("280.50")

    # Also execute full P2 suite runner (offline tables; live STI HTML optional)
    p2_res = run_suite_p2_port_tariffs(_cache_dir())
    assert p2_res.status == "PASSED"
    assert p2_res.conservation_delta_e6 == 0


# ── 3. Always-Offline P6: Statutory Matrices, Intermodal Cliffs & IATA TACT ───


def test_p6_offline_hazmat_matrix_49cfr_and_imdg() -> None:
    """Complete 49 CFR § 177.848(d), § 177.841(e), and IMDG 7.2.4 truth vector."""
    prohibited_pairs = (
        ("1.2", "3"),
        ("1.3", "3"),
        ("1.5", "5.1"),
        ("2.3", "3"),
        ("2.3", "5.1"),
        ("6.1", "3"),
        ("6.1", "8A"),
        ("4.2", "8"),
        ("4.3", "8"),
        ("5.1", "8"),
        ("5.1", "5.2"),
    )
    for cls_a, cls_b in prohibited_pairs:
        res = check_hazmat_compatibility(cls_a, cls_b)
        assert res.segregation_level == SegregationLevel.PROHIBITED, f"{cls_a}+{cls_b} expected PROHIBITED"
        assert res.is_allowed_on_same_vehicle is False

    # 49 CFR § 177.841(e): Division 2.3 (TIH) + food-grade goods is illegal
    food_23 = validate_manifest_hazmat(
        [
            HazmatItem("GAS-23", "2.3", 5.0),
            HazmatItem("FOOD-1", "9", 10.0, is_food_grade=True),
        ]
    )
    assert food_23.is_legally_feasible is False
    assert len(food_23.food_poisoning_violations) == 1

    # Separate compartment & compatible controls
    sep = check_hazmat_compatibility("3", "8A")
    assert sep.segregation_level == SegregationLevel.SEPARATE_COMPARTMENT
    assert sep.is_allowed_on_same_vehicle is True

    same = check_hazmat_compatibility("3", "3")
    assert same.segregation_level == SegregationLevel.COMPATIBLE
    assert same.is_allowed_on_same_vehicle is True


def test_p6_offline_intermodal_cliffs_ds158_23cfr_eu96_53() -> None:
    """Exact D.S. 158 vs 23 CFR § 658.17 vs Dir 96/53/EC intermodal payload cliffs."""
    c20 = container_20ft()
    rf40 = container_40hc_reefer()
    chassis = Decimal("15000")

    eff_us, road_us, cite_us = intermodal_effective_payload_kg(c20, jurisdiction_code="us", tractor_chassis_tare_kg=chassis)
    eff_cl, road_cl, cite_cl = intermodal_effective_payload_kg(c20, jurisdiction_code="cl", tractor_chassis_tare_kg=chassis)
    eff_eu, road_eu, cite_eu = intermodal_effective_payload_kg(rf40, jurisdiction_code="eu", tractor_chassis_tare_kg=chassis)

    assert eff_us == road_us == Decimal("19007.4")
    assert "658.17" in cite_us
    assert eff_cl == road_cl == Decimal("27720")
    assert "158" in cite_cl
    assert eff_eu == road_eu == Decimal("19400")
    assert "96/53" in cite_eu

    # Just below/at cliff passes; just above cliff trips INTERMODAL_ROAD_WEIGH_OUT
    ok_us = evaluate_equipment_load(
        c20,
        [CargoLine("US-AT", Decimal("1"), Decimal("19007.4"), Decimal("15"))],
        road_jurisdiction="us",
        tractor_chassis_tare_kg=chassis,
    )
    bad_us = evaluate_equipment_load(
        c20,
        [CargoLine("US-OVER", Decimal("1"), Decimal("19007.5"), Decimal("15"))],
        road_jurisdiction="us",
        tractor_chassis_tare_kg=chassis,
    )
    assert ok_us.is_feasible is True and ok_us.intermodal_cliff_hit is False
    assert bad_us.is_feasible is False and bad_us.intermodal_cliff_hit is True
    assert bad_us.binding_constraint == "INTERMODAL_ROAD_WEIGH_OUT"

    ok_cl = evaluate_equipment_load(
        c20,
        [CargoLine("CL-AT", Decimal("1"), Decimal("27720"), Decimal("15"))],
        road_jurisdiction="cl",
        tractor_chassis_tare_kg=chassis,
    )
    bad_cl = evaluate_equipment_load(
        c20,
        [CargoLine("CL-OVER", Decimal("1"), Decimal("27721"), Decimal("15"))],
        road_jurisdiction="cl",
        tractor_chassis_tare_kg=chassis,
    )
    assert ok_cl.is_feasible is True and ok_cl.intermodal_cliff_hit is False
    assert bad_cl.is_feasible is False and bad_cl.intermodal_cliff_hit is True
    assert bad_cl.binding_constraint == "INTERMODAL_ROAD_WEIGH_OUT"

    ok_eu = evaluate_equipment_load(
        rf40,
        [CargoLine("EU-AT", Decimal("1"), Decimal("19400"), Decimal("25"), thermal_class="CHILLED")],
        road_jurisdiction="eu",
        tractor_chassis_tare_kg=chassis,
    )
    bad_eu = evaluate_equipment_load(
        rf40,
        [CargoLine("EU-OVER", Decimal("1"), Decimal("19401"), Decimal("25"), thermal_class="CHILLED")],
        road_jurisdiction="eu",
        tractor_chassis_tare_kg=chassis,
    )
    assert ok_eu.is_feasible is True and ok_eu.intermodal_cliff_hit is False
    assert bad_eu.is_feasible is False and bad_eu.intermodal_cliff_hit is True
    assert bad_eu.binding_constraint == "INTERMODAL_ROAD_WEIGH_OUT"


def test_p6_offline_iata_tact_deficit_weight_bumping() -> None:
    """Exact IATA TACT deficit-weight bumping & global monotonicity sweep."""
    tiers = (
        WeightBreakTier(Decimal("0"), 5_000_000, min_charge_e6=50_000_000),
        WeightBreakTier(Decimal("45"), 4_000_000),
        WeightBreakTier(Decimal("100"), 3_000_000),
    )

    cost_74, billed_74, rate_74 = rate_with_deficit_weight(Decimal("74.99"), tiers)
    assert cost_74 == 299_960_000
    assert billed_74 == Decimal("74.99")
    assert rate_74 == 4_000_000

    cost_75, billed_75, rate_75 = rate_with_deficit_weight(Decimal("75.01"), tiers)
    assert cost_75 == 300_000_000
    assert billed_75 == Decimal("100")
    assert rate_75 == 3_000_000

    sweep = [
        Decimal("0"),
        Decimal("5"),
        Decimal("10"),
        Decimal("35.99"),
        Decimal("36"),
        Decimal("44.99"),
        Decimal("45"),
        Decimal("74.99"),
        Decimal("75"),
        Decimal("75.01"),
        Decimal("90"),
        Decimal("99.99"),
        Decimal("100"),
        Decimal("125"),
        Decimal("200"),
    ]
    prev_cost = -1
    for w in sweep:
        cost_e6, billed_w, _ = rate_with_deficit_weight(w, tiers)
        assert billed_w >= w
        assert cost_e6 >= prev_cost
        prev_cost = cost_e6


# ── 4. Cached Full-Corpus Empirical Suites (skipif when cache absent) ─────────


@pytest.mark.skipif(
    _missing_cache("p1/importaciones-febrero-2026.zip"),
    reason="P1 SNA Feb-2026 DIN cache absent in KERN_BENCHMARK_CACHE_DIR",
)
def test_cached_p1_full_sna_din_corpus() -> None:
    res = run_suite_p1_sna_din(_cache_dir(), max_din_rows=5000)
    assert res.status == "PASSED"
    assert res.conservation_delta_e6 == 0
    corpus = res.oracles["corpus"]
    assert corpus["fob_sum_exact_dins"] >= 1500
    assert corpus["cif_exact_on_fob_match"] == corpus["fob_sum_exact_dins"]
    assert corpus["std_iva_on_fob_match"] == corpus["std_tax_base_on_fob_match"]
    assert corpus["cod_seg_2_exact_on_fob_match"] == corpus["cod_seg_2_on_fob_match"]
    assert corpus["cif_within_pre_unit_tol"] / corpus["complete_dins"] >= 0.99
    assert res.oracles["duplicate_sku_proration_passed"] is True


@pytest.mark.skipif(
    _missing_cache("p3/olist_products_dataset.csv", "p3/olist_order_items_dataset.csv"),
    reason="P3 Olist cache absent in KERN_BENCHMARK_CACHE_DIR",
)
def test_cached_p3_full_olist_corpus() -> None:
    res = run_suite_p3_olist(_cache_dir())
    assert res.status == "PASSED"
    assert res.conservation_delta_e6 == 0
    faults = res.oracles["fault_census"]
    assert faults["missing_physical"] == 2
    assert faults["non_positive_weight"] == 4
    assert faults["density_lt_min"] + faults["density_gt_max"] == 20
    orders = res.oracles["orders"]
    jensen = orders["jensen_and_odor"]
    assert jensen["jensen_violations"] == 0
    assert jensen["jensen_strict_inequalities"] >= 700
    assert orders["flagged_mean_freight_brl"] > 4 * orders["normal_mean_freight_brl"]


@pytest.mark.skipif(
    _missing_cache(
        "p4/Box_data_for_DPLP.csv",
        "p4/boxes_database_500.xlsx",
        "p4/foodmart_product.csv",
        "p4/foodmart_product_class.csv",
        "p4/stock+keeping+units.zip",
        "p4/off_sample.tsv",
    ),
    reason="P4 Packaging Masters cache absent in KERN_BENCHMARK_CACHE_DIR",
)
def test_cached_p4_full_packaging_masters_corpus() -> None:
    res = run_suite_p4_packaging_masters(_cache_dir())
    assert res.status == "PASSED"
    assert res.conservation_delta_e6 == 0
    dplp = res.oracles["dplp"]
    assert dplp["boxes_total"] == 50
    assert dplp["valid_configs_passed"] == 50
    assert dplp["ti_plus_1_falsified"] == 50
    assert dplp["hi_comp_plus_1_falsified"] == 50

    fm = res.oracles["foodmart"]
    assert fm["imperial_density_faults"] == 0
    assert fm["naive_metric_unit_omission_faults"] >= 156

    mpb = res.oracles["mixed_pallet_boxes"]
    assert mpb["boxes_total"] == 500
    assert mpb["volume_l_exact_match"] == 500
    assert mpb["non_stackable_total"] == 132
    assert mpb["non_stackable_caught"] == 132

    uci = res.oracles["uci_585"]
    assert uci["asymmetric_zero_mismatch_rows"] == 551
    assert uci["pallets_gt_1800mm"] == 5

    off = res.oracles["open_food_facts"]
    assert off["canonical_dirty_probes_flagged"] == 5
    assert off["canonical_dirty_probes_total"] == 5
    assert off["quantity_explicitly_flagged"] >= 100


@pytest.mark.skipif(
    _missing_cache(
        "p5/SCMS_Delivery_History_Dataset.csv",
        "p5/thpack1.txt",
        "p5/thpack9.txt",
        "p5/wtpack1.txt",
        "p5/mendeley_eur_pallet.zip",
    ),
    reason="P5 USAID SCMS / OR-Library / Mendeley EUR cache absent in KERN_BENCHMARK_CACHE_DIR",
)
def test_cached_p5_full_scms_orlib_and_mendeley_eur_corpus() -> None:
    res = run_suite_p5_scms_and_3d(_cache_dir())
    assert res.status == "PASSED"
    assert res.conservation_delta_e6 == 0
    scms = res.oracles["scms"]
    assert scms["dirty_weights_flagged_no_zero"] == 3952
    assert scms["dirty_freight_flagged_no_zero"] == 4126
    assert scms["ocean_intermodal_us_cliff"] >= 10

    orlib = res.oracles["orlib_thpack"]
    assert orlib["thpack9_units_ge_lb_vol"] == 47

    eur = res.oracles["mendeley_eur"]
    assert eur["orders_ge_lb_vol"] == 198
    assert eur["macosx_junk_filtered"] == 199


@pytest.mark.skipif(
    _missing_cache(
        "p6/Storage_Location.csv",
        "p6/Product.csv",
        "p6/slotting-starter-dataset.zip",
    ),
    reason="P6 Industrial 3D WMS / Slotwise cache absent in KERN_BENCHMARK_CACHE_DIR",
)
def test_cached_p6_full_industrial_wms_and_slotwise_corpus() -> None:
    res = run_suite_p6_wms_and_statutes(_cache_dir())
    assert res.status == "PASSED"
    assert res.conservation_delta_e6 == 0
    wms = res.oracles["wms_3d"]
    assert wms["slots_3d_loaded"] == 2292

    sw = res.oracles["slotwise"]
    assert sw["capacity_faults_tested"] == 24
    assert sw["capacity_faults_caught"] == 24
    assert sw["incompatible_faults_tested"] == 12
    assert sw["incompatible_faults_caught"] == 12
    assert sw["negative_controls_3d_feasible"] >= 12
