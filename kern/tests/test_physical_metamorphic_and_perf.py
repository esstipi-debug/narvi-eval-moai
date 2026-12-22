"""Metamorphic, regression, ablation, and performance/memory tests for Kern physical layer."""

from __future__ import annotations

import copy
import csv
import random
import time
import tracemalloc
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from jobs import physical_audit_job as paj
from jobs.physical_intake import (
    discover_level0_bundle,
    parse_comex_shipment_rows,
    parse_date_flexible,
    parse_length_to_mm,
    parse_packaging_rows,
    parse_storage_zone_rows,
    parse_strict_decimal,
    parse_transport_rows,
    parse_weight_to_kg,
)
from scripts.validacion_ciega_din import (
    BlindLeakError,
    DinOracle,
    assert_no_blind_leak,
    validate_blind_din_commercial_slice,
)
from src.logistics.temperature import ThermalClass
from src.physical import (
    CargoLine,
    CustomsThresholdRule,
    DimensionsMm,
    FxSnapshot,
    ImportShipment,
    MoneyE6,
    ShipmentLine,
    SkuZoneDemand,
    SlotPool,
    StorageZone,
    ZoneCompatibilityKey,
    container_40hc_reefer,
    evaluate_equipment_load,
    evaluate_zone_capacity,
    parcel_courier,
    prorate_hamilton_e6,
    valuate_shipment,
)
from src.physical.units import e6_to_decimal, to_decimal

_REPO_ROOT = Path(__file__).resolve().parents[1]
_ONLINE_RETAIL_I = _REPO_ROOT / "data" / "kaggle" / "online_retail_I.xlsx"
_ALL_SEVEN_INCOTERMS: tuple[str, ...] = ("EXW", "FCA", "FOB", "CFR", "CIF", "DAP", "DDP")


def _write_csv(path: Path, fieldnames: list[str], rows: list[dict[str, object]]) -> Path:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({col: row.get(col, "") for col in fieldnames})
    return path


def _split_e6(total_e6: int, n_lines: int) -> list[int]:
    base = total_e6 // n_lines
    rem = total_e6 - base * n_lines
    return [base + (1 if idx < rem else 0) for idx in range(n_lines)]


# ── 1. Incoterm invariance (all 7), VAT isolation, unknown/negative, dup SKU, mass-only ──


@settings(max_examples=120, deadline=None)
@given(
    n_skus=st.integers(1, 5),
    fob_base_usd=st.integers(600, 12_000),
    freight_usd=st.integers(100, 3_000),
    ins_usd=st.integers(20, 400),
    pre_usd=st.integers(30, 350),
    inland_dest_usd=st.integers(50, 800),
    ddp_duties_usd=st.integers(40, 700),
    vat_pct=st.integers(0, 25),
)
def test_hypothesis_all_seven_incoterms_invariance_and_vat_isolation(
    n_skus: int,
    fob_base_usd: int,
    freight_usd: int,
    ins_usd: int,
    pre_usd: int,
    inland_dest_usd: int,
    ddp_duties_usd: int,
    vat_pct: int,
) -> None:
    fob_e6 = fob_base_usd * 1_000_000
    f_e6 = freight_usd * 1_000_000
    i_e6 = ins_usd * 1_000_000
    p_e6 = pre_usd * 1_000_000
    d_e6 = inland_dest_usd * 1_000_000
    ddp_e6 = ddp_duties_usd * 1_000_000

    def _build_shipment(term: str, vat_rate: Decimal) -> ImportShipment:
        if term in ("EXW", "FCA"):
            invoice_total = fob_e6 - p_e6
        elif term == "FOB":
            invoice_total = fob_e6
        elif term == "CFR":
            invoice_total = fob_e6 + f_e6
        elif term == "CIF":
            invoice_total = fob_e6 + f_e6 + i_e6
        elif term == "DAP":
            invoice_total = fob_e6 + f_e6 + i_e6 + d_e6
        else:
            invoice_total = fob_e6 + f_e6 + i_e6 + d_e6 + ddp_e6

        unit_prices = _split_e6(invoice_total, n_skus)
        lines = tuple(
            ShipmentLine(
                sku_id=f"SKU-{idx}",
                qty=Decimal("1"),
                invoice_unit_price_e6=unit_prices[idx],
                gross_weight_kg=Decimal(120 + idx * 35),
                volume_m3=Decimal("0.4") + Decimal(idx) * Decimal("0.15"),
                hs_code="8471.30",
            )
            for idx in range(n_skus)
        )
        return ImportShipment(
            shipment_id=f"SH-{term}",
            mode="FCL",
            incoterm=term,
            currency="USD",
            lines=lines,
            international_freight_e6=f_e6,
            international_insurance_e6=i_e6,
            origin_precarriage_e6=p_e6 if term in ("EXW", "FCA") else 0,
            post_import_inland_deduction_e6=d_e6 if term in ("DAP", "DDP") else 0,
            post_import_duties_included_e6=ddp_e6 if term == "DDP" else 0,
            threshold_rule=CustomsThresholdRule(
                default_ad_valorem_rate=Decimal("0.06"),
                customs_vat_rate=vat_rate,
            ),
        )

    vals = {term: valuate_shipment(_build_shipment(term, Decimal("0.19"))) for term in _ALL_SEVEN_INCOTERMS}
    ref = vals["FOB"]
    assert ref.status == "PASSED"
    for term, val in vals.items():
        assert val.status == "PASSED", term
        assert val.proration_conservation_delta_e6 == 0, term
        assert val.fob_total_e6 == ref.fob_total_e6, term
        assert val.cif_total_e6 == ref.cif_total_e6, term
        assert val.ad_valorem_total_e6 == ref.ad_valorem_total_e6, term
        assert val.customs_vat_cash_outflow_e6 == ref.customs_vat_cash_outflow_e6, term
        assert val.inventory_landed_cost_e6 == ref.inventory_landed_cost_e6, term

    alt_vat = valuate_shipment(_build_shipment("FOB", Decimal(vat_pct) / Decimal("100")))
    assert alt_vat.inventory_landed_cost_e6 == ref.inventory_landed_cost_e6
    if vat_pct != 19:
        assert alt_vat.customs_vat_cash_outflow_e6 != ref.customs_vat_cash_outflow_e6


def test_seven_incoterms_intake_roundtrip_and_vat_isolation() -> None:
    fob = Decimal("10000")
    freight = Decimal("1200")
    ins = Decimal("150")
    pre = Decimal("250")
    inland = Decimal("400")
    duties = Decimal("600")
    inv_totals = {
        "EXW": fob - pre,
        "FCA": fob - pre,
        "FOB": fob,
        "CFR": fob + freight,
        "CIF": fob + freight + ins,
        "DAP": fob + freight + ins + inland,
        "DDP": fob + freight + ins + inland + duties,
    }
    rows = [
        {
            "shipment_id": f"SH-{term}",
            "mode": "FCL",
            "incoterm": term,
            "currency": "USD",
            "international_freight": str(freight),
            "international_insurance": str(ins),
            "origin_precarriage": str(pre) if term in ("EXW", "FCA") else "0",
            "post_import_inland": str(inland) if term in ("DAP", "DDP") else "0",
            "post_import_duties": str(duties) if term == "DDP" else "0",
            "sku_id": "SKU-INC-1",
            "qty": "10",
            "unit_price": str(inv_totals[term] / Decimal("10")),
            "gross_weight_kg": "2000",
            "volume_m3": "12",
            "hs_code": "8471.30",
        }
        for term in _ALL_SEVEN_INCOTERMS
    ]
    res = parse_comex_shipment_rows(rows)
    assert res.row_issues == ()
    vals = {cx.shipment.shipment_id: valuate_shipment(cx.shipment) for cx in res.shipments}
    ref = vals["SH-FOB"]
    for term in _ALL_SEVEN_INCOTERMS:
        v = vals[f"SH-{term}"]
        assert v.status == "PASSED"
        assert v.proration_conservation_delta_e6 == 0
        assert v.fob_total_e6 == ref.fob_total_e6 == 10_000_000_000
        assert v.cif_total_e6 == ref.cif_total_e6 == 11_350_000_000
        assert v.ad_valorem_total_e6 == ref.ad_valorem_total_e6
        assert v.customs_vat_cash_outflow_e6 == ref.customs_vat_cash_outflow_e6
        assert v.inventory_landed_cost_e6 == ref.inventory_landed_cost_e6


@pytest.mark.parametrize("bad_incoterm", ["DDU", "N/A - From RDC", "UNKNOWN_TERM"])
def test_unknown_incoterm_never_collapses_to_fob(bad_incoterm: str) -> None:
    line = ShipmentLine("SKU-1", Decimal("10"), 100_000_000, gross_weight_kg=Decimal("500"))
    sh = ImportShipment(
        "SH-UNK",
        "FCL",
        bad_incoterm,
        "USD",
        (line,),
        international_freight_e6=200_000_000,
        international_insurance_e6=20_000_000,
    )
    val = valuate_shipment(sh)
    assert val.status == "NOT_EVALUABLE"
    assert "unknown_incoterm" in val.missing_columns
    assert val.fob_total_e6 is None

    res = parse_comex_shipment_rows([
        {
            "shipment_id": "SH-UNK-CSV",
            "mode": "FCL",
            "incoterm": bad_incoterm,
            "currency": "USD",
            "international_freight": "200",
            "international_insurance": "20",
            "sku_id": "SKU-1",
            "qty": "10",
            "unit_price": "100",
            "gross_weight_kg": "500",
        }
    ])
    assert len(res.shipments) == 1
    v_csv = valuate_shipment(res.shipments[0].shipment)
    assert v_csv.status == "NOT_EVALUABLE"
    assert "unknown_incoterm" in v_csv.missing_columns


def test_inverted_cif_lt_freight_plus_insurance_returns_not_evaluable() -> None:
    line = ShipmentLine("SKU-INV", Decimal("1"), 500_000_000, gross_weight_kg=Decimal("1000"))
    sh = ImportShipment(
        "SH-INV",
        "FCL",
        "CIF",
        "USD",
        (line,),
        international_freight_e6=400_000_000,
        international_insurance_e6=200_000_000,
    )
    val = valuate_shipment(sh)
    assert val.status == "NOT_EVALUABLE"
    assert "inconsistent_cif_vs_freight_insurance" in val.missing_columns
    assert val.fob_total_e6 is None

    res = parse_comex_shipment_rows([
        {
            "shipment_id": "SH-INV-CSV",
            "mode": "FCL",
            "incoterm": "CIF",
            "currency": "USD",
            "international_freight": "400",
            "international_insurance": "200",
            "sku_id": "SKU-INV",
            "qty": "1",
            "unit_price": "500",
            "gross_weight_kg": "1000",
        }
    ])
    v_csv = valuate_shipment(res.shipments[0].shipment)
    assert v_csv.status == "NOT_EVALUABLE"
    assert "inconsistent_cif_vs_freight_insurance" in v_csv.missing_columns


def test_duplicate_sku_lines_and_mass_only_fcl_air_succeed() -> None:
    dup_lines = (
        ShipmentLine("SKU-DUP", Decimal("3"), 100_000_000, gross_weight_kg=Decimal("300"), hs_code="8471.30"),
        ShipmentLine("SKU-DUP", Decimal("7"), 50_000_000, gross_weight_kg=Decimal("700"), hs_code="8471.30"),
    )
    for mode in ("FCL", "AIR"):
        sh = ImportShipment(
            f"SH-DUP-{mode}",
            mode,
            "FOB",
            "USD",
            dup_lines,
            international_freight_e6=1_000_000_000,
            international_insurance_e6=50_000_000,
        )
        val = valuate_shipment(sh)
        assert val.status == "PASSED"
        assert val.proration_conservation_delta_e6 == 0
        assert [ln.sku_id for ln in val.lines] == ["SKU-DUP", "SKU-DUP"]
        assert val.fob_total_e6 == 650_000_000
        assert sum(ln.freight_e6 for ln in val.lines) == 1_000_000_000

    # Roundtrip via intake with duplicate sku_id and mass-only FCL/AIR
    res = parse_comex_shipment_rows([
        {
            "shipment_id": "SH-DUP-INTAKE",
            "mode": "FCL",
            "incoterm": "FOB",
            "currency": "USD",
            "international_freight": "1000",
            "international_insurance": "50",
            "sku_id": "SKU-DUP",
            "qty": "3",
            "unit_price": "100",
            "gross_weight_kg": "300",
            "hs_code": "8471.30",
        },
        {
            "shipment_id": "SH-DUP-INTAKE",
            "mode": "FCL",
            "incoterm": "FOB",
            "currency": "USD",
            "sku_id": "SKU-DUP",
            "qty": "7",
            "unit_price": "50",
            "gross_weight_kg": "700",
            "hs_code": "8471.30",
        },
    ])
    v_int = valuate_shipment(res.shipments[0].shipment)
    assert v_int.status == "PASSED"
    assert v_int.proration_conservation_delta_e6 == 0
    assert len(v_int.lines) == 2

    # Missing both gross_weight_kg and volume_m3 must still fail honestly
    sh_no_weight = ImportShipment(
        "SH-NOWT",
        "FCL",
        "FOB",
        "USD",
        (ShipmentLine("SKU-NW", Decimal("1"), 100_000_000),),
        international_freight_e6=100_000_000,
        uninsured=True,
    )
    v_nw = valuate_shipment(sh_no_weight)
    assert v_nw.status == "NOT_EVALUABLE"
    assert "line_gross_weight_kg" in v_nw.missing_columns


# ── 2. Unit rescaling (cm/mm/m, g/kg/t, in/lb), decimal_sep, parse_date_flexible ──


def test_unit_rescaling_preserves_specs_projections_loads_and_sha256(tmp_path: Path) -> None:
    # Exact metric + imperial equivalence: 20 in = 508 mm, 10 in = 254 mm, 100 lb = 45.359237 kg
    variants = {
        "mm_kg": (
            [
                "sku_id", "unit_net_weight_kg", "unit_gross_weight_kg", "units_per_case",
                "case_length_mm", "case_width_mm", "case_height_mm", "ti", "hi", "order_qty",
            ],
            [
                {
                    "sku_id": "SKU-RESC",
                    "unit_net_weight_kg": "45.359237",
                    "unit_gross_weight_kg": "45.359237",
                    "units_per_case": "1",
                    "case_length_mm": "508",
                    "case_width_mm": "254",
                    "case_height_mm": "254",
                    "ti": "4",
                    "hi": "5",
                    "order_qty": "20",
                }
            ],
            ["load_id", "equipment_type", "sku_id", "qty", "gross_weight_kg", "volume_m3",
             "piece_length_mm", "piece_width_mm", "piece_height_mm"],
            [
                {
                    "load_id": "L-RESC",
                    "equipment_type": "40hc",
                    "sku_id": "SKU-RESC",
                    "qty": "20",
                    "gross_weight_kg": "951.18474",
                    "volume_m3": "1.6",
                    "piece_length_mm": "508",
                    "piece_width_mm": "254",
                    "piece_height_mm": "254",
                }
            ],
        ),
        "cm_g": (
            [
                "sku_id", "net_weight_g", "gross_weight_g", "units_per_case",
                "case_length_cm", "case_width_cm", "case_height_cm", "ti", "hi", "order_qty",
            ],
            [
                {
                    "sku_id": "SKU-RESC",
                    "net_weight_g": "45359.237",
                    "gross_weight_g": "45359.237",
                    "units_per_case": "1",
                    "case_length_cm": "50.8",
                    "case_width_cm": "25.4",
                    "case_height_cm": "25.4",
                    "ti": "4",
                    "hi": "5",
                    "order_qty": "20",
                }
            ],
            ["load_id", "equipment_type", "sku_id", "qty", "gross_weight_kg", "volume_m3",
             "piece_length_cm", "piece_width_cm", "piece_height_cm"],
            [
                {
                    "load_id": "L-RESC",
                    "equipment_type": "40hc",
                    "sku_id": "SKU-RESC",
                    "qty": "20",
                    "gross_weight_kg": "951184.74 g",
                    "volume_m3": "1.6",
                    "piece_length_cm": "50.8",
                    "piece_width_cm": "25.4",
                    "piece_height_cm": "25.4",
                }
            ],
        ),
        "m_t_inline": (
            [
                "sku_id", "unit_net_weight_kg", "unit_gross_weight_kg", "units_per_case",
                "case_length_m", "case_width_m", "case_height_m", "ti", "hi", "order_qty",
            ],
            [
                {
                    "sku_id": "SKU-RESC",
                    "unit_net_weight_kg": "0.045359237 t",
                    "unit_gross_weight_kg": "0.045359237 t",
                    "units_per_case": "1",
                    "case_length_m": "0.508",
                    "case_width_m": "0.254",
                    "case_height_m": "0.254",
                    "ti": "4",
                    "hi": "5",
                    "order_qty": "20",
                }
            ],
            ["load_id", "equipment_type", "sku_id", "qty", "peso_bruto_t", "volume_m3",
             "piece_length_mm", "piece_width_mm", "piece_height_mm"],
            [
                {
                    "load_id": "L-RESC",
                    "equipment_type": "40hc",
                    "sku_id": "SKU-RESC",
                    "qty": "20",
                    "peso_bruto_t": "0.95118474",
                    "volume_m3": "1.6",
                    "piece_length_mm": "0.508 m",
                    "piece_width_mm": "0.254 m",
                    "piece_height_mm": "0.254 m",
                }
            ],
        ),
        "in_lb": (
            [
                "sku_id", "unit_net_weight_kg", "unit_gross_weight_kg", "units_per_case",
                "case_length_in", "case_width_in", "case_height_in", "ti", "hi", "order_qty",
            ],
            [
                {
                    "sku_id": "SKU-RESC",
                    "unit_net_weight_kg": "100 lb",
                    "unit_gross_weight_kg": "100 lb",
                    "units_per_case": "1",
                    "case_length_in": "20",
                    "case_width_in": "10",
                    "case_height_in": "10",
                    "ti": "4",
                    "hi": "5",
                    "order_qty": "20",
                }
            ],
            ["load_id", "equipment_type", "sku_id", "qty", "gross_weight_kg", "volume_m3",
             "piece_length_mm", "piece_width_mm", "piece_height_mm"],
            [
                {
                    "load_id": "L-RESC",
                    "equipment_type": "40hc",
                    "sku_id": "SKU-RESC",
                    "qty": "20",
                    "gross_weight_kg": "951.18474",
                    "volume_m3": "1.6",
                    "piece_length_mm": "20 in",
                    "piece_width_mm": "10 in",
                    "piece_height_mm": "10 in",
                }
            ],
        ),
    }

    reports: dict[str, paj.PhysicalAuditReport] = {}
    loads: dict[str, object] = {}
    for name, (p_cols, p_rows, t_cols, t_rows) in variants.items():
        d = tmp_path / name
        d.mkdir()
        _write_csv(d / "packaging.csv", p_cols, p_rows)
        _write_csv(d / "transport.csv", t_cols, t_rows)
        bundle = discover_level0_bundle(d)
        rep = paj.run(bundle)
        assert paj.verify(rep) == []
        assert rep.conservation_delta_e6 == 0
        reports[name] = rep
        loads[name] = parse_transport_rows(bundle.transport_rows, packaging_by_sku=rep.packaging_specs).loads

    ref_rep = reports["mm_kg"]
    for name, rep in reports.items():
        assert rep.packaging_specs == ref_rep.packaging_specs, name
        assert rep.packaging_projections == ref_rep.packaging_projections, name
        assert rep.transport_evaluations == ref_rep.transport_evaluations, name
        assert loads[name] == loads["mm_kg"], name
        assert rep.sha256_report == ref_rep.sha256_report, name

    assert parse_length_to_mm("10 in") == (Decimal("254.0"), None)
    assert parse_weight_to_kg("10 lb") == (Decimal("4.53592370"), None)


def test_decimal_sep_and_parse_date_flexible_regressions() -> None:
    assert parse_strict_decimal("12,500") == (None, "AMBIGUOUS_NUMBER")
    assert parse_strict_decimal("1.234") == (None, "AMBIGUOUS_NUMBER")
    assert parse_strict_decimal("12,500", decimal_sep=",") == (Decimal("12.500"), None)
    assert parse_strict_decimal("1.234", decimal_sep=",") == (Decimal("1234"), None)
    assert parse_strict_decimal("1.234", decimal_sep=".") == (Decimal("1.234"), None)
    assert parse_strict_decimal("12,500", decimal_sep=".") == (Decimal("12500"), None)

    assert parse_date_flexible("2-Jun-06") == (date(2006, 6, 2), None)
    assert parse_date_flexible("04/05/2026") == (None, "AMBIGUOUS_DATE")
    assert parse_date_flexible("04/05/2026", date_format="DDMMYYYY", zero_sentinel_missing=True) == (
        None,
        "AMBIGUOUS_DATE",
    )
    assert parse_date_flexible("02062006", date_format="DDMMYYYY", zero_sentinel_missing=True) == (
        date(2006, 6, 2),
        None,
    )
    assert parse_date_flexible("00000000", date_format="DDMMYYYY", zero_sentinel_missing=True) == (None, None)
    assert parse_date_flexible("00000000") == (None, "MALFORMED_DATE")

    cmx_res = parse_comex_shipment_rows(
        [
            {
                "shipment_id": "CL-DEC-1",
                "mode": "FCL",
                "incoterm": "FOB",
                "currency": "USD",
                "international_freight": "1.234",
                "international_insurance": "12,500",
                "eta_date": "01022026",
                "discharge_date": "02022026",
                "gate_out_date": "00000000",
                "sku_id": "SKU-CL",
                "qty": "10",
                "unit_price": "12,500",
                "gross_weight_kg": "1.234",
            }
        ],
        params={"decimal_sep": ",", "date_format": "DDMMYYYY", "zero_sentinel_missing": True},
    )
    assert len(cmx_res.shipments) == 1
    sh = cmx_res.shipments[0].shipment
    assert sh.international_freight_e6 == 1_234_000_000
    assert sh.international_insurance_e6 == 12_500_000
    assert sh.lines[0].gross_weight_kg == Decimal("1234")
    assert sh.customs_clock is not None and sh.customs_clock.discharge_date == date(2026, 2, 2)
    assert cmx_res.shipments[0].gate_out_date is None


# ── 3. Header alias permutation & cosmetic noise ──


def test_header_alias_permutation_and_cosmetic_noise_invariance(tmp_path: Path) -> None:
    base_dir = tmp_path / "en_clean"
    noisy_dir = tmp_path / "es_noisy_permuted"
    base_dir.mkdir()
    noisy_dir.mkdir()

    pkg_en = {
        "sku_id": "SKU-H1",
        "unit_net_weight_kg": "0.9",
        "unit_gross_weight_kg": "1.0",
        "units_per_case": "10",
        "case_length_mm": "400",
        "case_width_mm": "300",
        "case_height_mm": "250",
        "ti": "10",
        "hi": "4",
        "thermal_class": "CHILLED",
        "order_qty": "80",
    }
    zone_en = {
        "location_id": "CD-1",
        "zone_id": "Z-CH",
        "thermal_class": "CHILLED",
        "hold_status": "RELEASED",
        "total_pallet_positions": "20",
        "used_pallet_positions": "2",
        "slot_envelope_m3": "1.8",
        "slot_max_weight_kg": "1000",
        "levels": "4",
    }
    tr_en = {
        "load_id": "LOAD-1",
        "equipment_type": "40hc",
        "road_jurisdiction": "cl",
        "sku_id": "SKU-H1",
        "qty": "80",
    }
    cmx_en = {
        "shipment_id": "SH-H1",
        "mode": "FCL",
        "incoterm": "FOB",
        "currency": "USD",
        "international_freight": "1500",
        "uninsured": "true",
        "sku_id": "SKU-H1",
        "qty": "80",
        "unit_price": "25",
        "gross_weight_kg": "80",
        "hs_code": "8471.30",
    }

    _write_csv(base_dir / "packaging.csv", list(pkg_en.keys()), [pkg_en])
    _write_csv(base_dir / "storage_zones.csv", list(zone_en.keys()), [zone_en])
    _write_csv(base_dir / "transport.csv", list(tr_en.keys()), [tr_en])
    _write_csv(base_dir / "comex.csv", list(cmx_en.keys()), [cmx_en])

    pkg_es_map = {
        "sku_id": "  Código-Producto ",
        "unit_net_weight_kg": " Peso-Neto-Kg ",
        "unit_gross_weight_kg": " PESO_BRUTO_UNITARIO_KG ",
        "units_per_case": " Unidades-Por-Caja ",
        "case_length_mm": " Largo-Caja-Mm ",
        "case_width_mm": " ANCHO CAJA MM ",
        "case_height_mm": " Alto-Caja-Mm ",
        "ti": " Cajas-Por-Camada ",
        "hi": " Capas-Por-Pallet ",
        "thermal_class": " Régimen-Térmico ",
        "order_qty": " Cantidad ",
    }
    zone_es_map = {
        "location_id": " Bodega ",
        "zone_id": " Zona-ID ",
        "thermal_class": " Régimen-Térmico ",
        "hold_status": " Estado-Calidad ",
        "total_pallet_positions": " Posiciones-Totales ",
        "used_pallet_positions": " POSICIONES-USADAS ",
        "slot_envelope_m3": " M3-Posición ",
        "slot_max_weight_kg": " Peso-Máx-Posición-Kg ",
        "levels": " Niveles ",
    }
    tr_es_map = {
        "load_id": " Orden-Carga ",
        "equipment_type": " Tipo-Equipo ",
        "road_jurisdiction": " Jurisdicción-Vial ",
        "sku_id": " Código-Producto ",
        "qty": " Unidades ",
    }
    cmx_es_map = {
        "shipment_id": " Operación-Id ",
        "mode": " Vía-Transporte ",
        "incoterm": " Cláusula ",
        "currency": " Divisa ",
        "international_freight": " Flete-Internacional ",
        "uninsured": " Sin-Seguro ",
        "sku_id": " Código-Producto ",
        "qty": " Cantidad ",
        "unit_price": " Precio-Unitario-FOB ",
        "gross_weight_kg": " Peso-Bruto-Kg ",
        "hs_code": " Partida-Arancelaria ",
    }

    rng = random.Random(20261127)
    for fname, raw_row, alias_map in (
        ("packaging.csv", pkg_en, pkg_es_map),
        ("storage_zones.csv", zone_en, zone_es_map),
        ("transport.csv", tr_en, tr_es_map),
        ("comex.csv", cmx_en, cmx_es_map),
    ):
        cols = [alias_map[k] for k in raw_row]
        rng.shuffle(cols)
        remapped = {alias_map[k]: v for k, v in raw_row.items()}
        if fname == "packaging.csv":
            remapped[alias_map["thermal_class"]] = "Refrigerado"
        elif fname == "storage_zones.csv":
            remapped[alias_map["thermal_class"]] = "Refrigerado"
            remapped[alias_map["hold_status"]] = "Liberado"
        elif fname == "comex.csv":
            remapped[alias_map["uninsured"]] = "sí"
        _write_csv(noisy_dir / fname, cols, [remapped])

    r_base = paj.run(paj.prepare(base_dir))
    r_noisy = paj.run(paj.prepare(noisy_dir))
    assert paj.verify(r_base) == []
    assert paj.verify(r_noisy) == []
    assert r_base.conservation_delta_e6 == 0
    assert r_noisy.conservation_delta_e6 == 0
    assert r_base.packaging_specs == r_noisy.packaging_specs
    assert r_base.packaging_projections == r_noisy.packaging_projections
    assert r_base.zone_evaluation == r_noisy.zone_evaluation
    assert r_base.transport_evaluations == r_noisy.transport_evaluations
    assert r_base.comex_valuations == r_noisy.comex_valuations
    assert r_base.sha256_report == r_noisy.sha256_report


# ── 4. Row shuffling invariance (dense + sparse) + conflicting group headers ──


def test_row_shuffling_invariance_dense_and_sparse_across_all_four_domains() -> None:
    pkg_rows = [
        {
            "sku_id": "SKU-S1",
            "unit_net_weight_kg": "1.0",
            "unit_gross_weight_kg": "1.1",
            "units_per_case": "10",
            "case_length_mm": "400",
            "case_width_mm": "300",
            "case_height_mm": "250",
            "ti": "10",
            "hi": "4",
            "lot_qty": "150",
        },
        {
            "sku_id": "SKU-S1",
            "unit_net_weight_kg": "1.0",
            "unit_gross_weight_kg": "1.1",
            "units_per_case": "10",
            "case_length_mm": "400",
            "case_width_mm": "300",
            "case_height_mm": "250",
            "ti": "10",
            "hi": "4",
            "lot_qty": "250",
        },
        {
            "sku_id": "SKU-S2",
            "unit_net_weight_kg": "2.0",
            "unit_gross_weight_kg": "2.2",
            "units_per_case": "5",
            "case_length_mm": "300",
            "case_width_mm": "200",
            "case_height_mm": "200",
            "ti": "12",
            "hi": "4",
            "order_qty": "100",
        },
    ]
    zone_rows = [
        {
            "location_id": "CD-1",
            "zone_id": "Z-A",
            "pool_id": "P-A1",
            "thermal_class": "DRY",
            "hold_status": "RELEASED",
            "total_pallet_positions": "20",
            "used_pallet_positions": "5",
            "slot_envelope_m3": "1.8",
            "slot_max_weight_kg": "1000",
        },
        {
            "location_id": "CD-1",
            "zone_id": "Z-A",
            "pool_id": "P-A2",
            "thermal_class": "DRY",
            "hold_status": "RELEASED",
            "total_pallet_positions": "10",
            "used_pallet_positions": "2",
            "slot_envelope_m3": "1.8",
            "slot_max_weight_kg": "1000",
        },
        {
            "location_id": "CD-1",
            "zone_id": "Z-B",
            "pool_id": "P-B1",
            "thermal_class": "CHILLED",
            "hold_status": "RELEASED",
            "total_pallet_positions": "15",
            "used_pallet_positions": "3",
            "slot_envelope_m3": "1.6",
            "slot_max_weight_kg": "900",
        },
    ]
    # Sparse group headers: header fields sit ONLY on a non-first row!
    tr_sparse = [
        {"load_id": "LD-1", "equipment_type": "", "road_jurisdiction": "", "sku_id": "SKU-S1", "qty": "100", "gross_weight_kg": "137", "volume_m3": "1.2"},
        {"load_id": "LD-1", "equipment_type": "40hc", "road_jurisdiction": "cl", "sku_id": "SKU-S2", "qty": "50", "gross_weight_kg": "119", "volume_m3": "0.8"},
        {"load_id": "LD-2", "equipment_type": "20ft", "road_jurisdiction": "us", "sku_id": "SKU-S2", "qty": "40", "gross_weight_kg": "95", "volume_m3": "0.6"},
    ]
    cmx_sparse = [
        {
            "shipment_id": "SH-1",
            "mode": "",
            "incoterm": "",
            "currency": "",
            "international_freight": "",
            "international_insurance": "",
            "sku_id": "SKU-S1",
            "qty": "100",
            "unit_price": "17",
            "gross_weight_kg": "131",
            "hs_code": "8471.30",
        },
        {
            "shipment_id": "SH-1",
            "mode": "FCL",
            "incoterm": "FOB",
            "currency": "USD",
            "international_freight": "1111",
            "international_insurance": "77",
            "sku_id": "SKU-S2",
            "qty": "50",
            "unit_price": "43",
            "gross_weight_kg": "277",
            "hs_code": "8517.62",
        },
        {
            "shipment_id": "SH-2",
            "mode": "AIR",
            "incoterm": "CIF",
            "currency": "USD",
            "international_freight": "400",
            "international_insurance": "30",
            "sku_id": "SKU-S1",
            "qty": "20",
            "unit_price": "100",
            "gross_weight_kg": "45",
            "hs_code": "8471.30",
        },
    ]

    ref_rep = paj.run({
        "packaging_rows": pkg_rows,
        "zone_rows": zone_rows,
        "transport_rows": tr_sparse,
        "comex_rows": cmx_sparse,
    })
    assert paj.verify(ref_rep) == []
    assert ref_rep.conservation_delta_e6 == 0
    assert ref_rep.domain_statuses["transport"] == "EVALUATED"
    assert ref_rep.domain_statuses["comex"] == "EVALUATED"
    ref_cmx = {
        v.shipment_id: (v.status, v.fob_total_e6, v.cif_total_e6, v.ad_valorem_total_e6, v.customs_vat_cash_outflow_e6, v.inventory_landed_cost_e6)
        for v in ref_rep.comex_valuations
    }

    # Also test dense multi-row Transport & Comex groups where headers repeat on every row.
    tr_dense = [
        {"load_id": "LD-1", "equipment_type": "40hc", "road_jurisdiction": "cl", "sku_id": "SKU-S1", "qty": "100", "gross_weight_kg": "137", "volume_m3": "1.2"},
        {"load_id": "LD-1", "equipment_type": "40hc", "road_jurisdiction": "cl", "sku_id": "SKU-S2", "qty": "50", "gross_weight_kg": "119", "volume_m3": "0.8"},
        {"load_id": "LD-2", "equipment_type": "20ft", "road_jurisdiction": "us", "sku_id": "SKU-S2", "qty": "40", "gross_weight_kg": "95", "volume_m3": "0.6"},
    ]
    cmx_dense = [
        {
            "shipment_id": "SH-1",
            "mode": "FCL",
            "incoterm": "FOB",
            "currency": "USD",
            "international_freight": "1111",
            "international_insurance": "77",
            "sku_id": "SKU-S1",
            "qty": "100",
            "unit_price": "17",
            "gross_weight_kg": "131",
            "hs_code": "8471.30",
        },
        {
            "shipment_id": "SH-1",
            "mode": "FCL",
            "incoterm": "FOB",
            "currency": "USD",
            "international_freight": "1111",
            "international_insurance": "77",
            "sku_id": "SKU-S2",
            "qty": "50",
            "unit_price": "43",
            "gross_weight_kg": "277",
            "hs_code": "8517.62",
        },
        {
            "shipment_id": "SH-2",
            "mode": "AIR",
            "incoterm": "CIF",
            "currency": "USD",
            "international_freight": "400",
            "international_insurance": "30",
            "sku_id": "SKU-S1",
            "qty": "20",
            "unit_price": "100",
            "gross_weight_kg": "45",
            "hs_code": "8471.30",
        },
    ]

    rng = random.Random(999)
    for use_dense in (False, True):
        for _ in range(3):
            p_shuf = copy.deepcopy(pkg_rows)
            z_shuf = copy.deepcopy(zone_rows)
            t_shuf = copy.deepcopy(tr_dense if use_dense else tr_sparse)
            c_shuf = copy.deepcopy(cmx_dense if use_dense else cmx_sparse)
            rng.shuffle(p_shuf)
            rng.shuffle(z_shuf)
            rng.shuffle(t_shuf)
            rng.shuffle(c_shuf)
            rep = paj.run({
                "packaging_rows": p_shuf,
                "zone_rows": z_shuf,
                "transport_rows": t_shuf,
                "comex_rows": c_shuf,
            })
            assert paj.verify(rep) == []
            assert rep.conservation_delta_e6 == 0
            assert rep.packaging_specs == ref_rep.packaging_specs
            assert rep.packaging_projections == ref_rep.packaging_projections
            assert rep.zone_evaluation == ref_rep.zone_evaluation
            assert rep.transport_evaluations == ref_rep.transport_evaluations
            obs_cmx = {
                v.shipment_id: (v.status, v.fob_total_e6, v.cif_total_e6, v.ad_valorem_total_e6, v.customs_vat_cash_outflow_e6, v.inventory_landed_cost_e6)
                for v in rep.comex_valuations
            }
            assert obs_cmx == ref_cmx


def test_conflicting_group_headers_emit_fault_instead_of_taking_first() -> None:
    cmx_bad = parse_comex_shipment_rows([
        {
            "shipment_id": "SH-CONF",
            "mode": "FCL",
            "incoterm": "FOB",
            "currency": "USD",
            "international_freight": "1000",
            "uninsured": "true",
            "sku_id": "A",
            "qty": "10",
            "unit_price": "100",
            "gross_weight_kg": "100",
        },
        {
            "shipment_id": "SH-CONF",
            "mode": "FCL",
            "incoterm": "CIF",
            "currency": "USD",
            "sku_id": "B",
            "qty": "5",
            "unit_price": "100",
            "gross_weight_kg": "50",
        },
    ])
    assert cmx_bad.shipments == ()
    assert any(
        i.severity == "FAULT" and i.code == "CONFLICTING_GROUP_HEADER" and "incoterm" in i.missing_columns
        for i in cmx_bad.row_issues
    )
    assert ("SH-CONF", ("incoterm",)) in cmx_bad.unevaluable_headers

    tr_bad = parse_transport_rows([
        {"load_id": "LD-CONF", "equipment_type": "40hc", "sku_id": "A", "qty": "10", "gross_weight_kg": "100", "volume_m3": "1"},
        {"load_id": "LD-CONF", "equipment_type": "20ft", "sku_id": "B", "qty": "5", "gross_weight_kg": "50", "volume_m3": "0.5"},
    ])
    assert tr_bad.loads == ()
    assert any(
        i.severity == "FAULT" and i.code == "CONFLICTING_GROUP_HEADER" and "equipment_type" in i.missing_columns
        for i in tr_bad.row_issues
    )


# ── 5. Jensen parcel splitting + P0/P1 physical & intake regressions ──


@settings(max_examples=120, deadline=None)
@given(
    items=st.lists(
        st.tuples(
            st.integers(1, 200),   # decigrams -> 0.1..20.0 kg
            st.integers(10, 80),   # l_cm
            st.integers(10, 60),   # w_cm
            st.integers(10, 60),   # h_cm
        ),
        min_size=2,
        max_size=6,
    )
)
def test_hypothesis_jensen_parcel_splitting_subadditivity(items: list[tuple[int, int, int, int]]) -> None:
    parcel = parcel_courier()
    split_lines = []
    tot_gross = Decimal("0")
    tot_vol = Decimal("0")
    for idx, (dg, lc, wc, hc) in enumerate(items):
        g = Decimal(dg) / Decimal("10")
        dims = DimensionsMm(Decimal(lc * 10), Decimal(wc * 10), Decimal(hc * 10))
        tot_gross += g
        tot_vol += dims.volume_m3
        split_lines.append(
            CargoLine(f"P-{idx}", Decimal("1"), g, dims.volume_m3, piece_dims_mm=dims)
        )

    ev_split = evaluate_equipment_load(parcel, split_lines)
    ev_merged = evaluate_equipment_load(
        parcel,
        [CargoLine("MERGED", Decimal("1"), tot_gross, tot_vol, piece_count=1)],
    )
    assert ev_split.mass_conservation_delta_e6 == 0
    assert ev_merged.mass_conservation_delta_e6 == 0
    assert ev_split.chargeable_weight_kg >= ev_merged.chargeable_weight_kg


def test_overweight_reefer_never_suppresses_thermal_or_odor_breach() -> None:
    reefer = container_40hc_reefer()
    ev = evaluate_equipment_load(
        reefer,
        [
            CargoLine(
                "SKU-FRZ",
                Decimal("200"),
                Decimal("20000"),
                Decimal("25"),
                thermal_class=ThermalClass.FROZEN,
            ),
            CargoLine(
                "SKU-CHL",
                Decimal("150"),
                Decimal("15000"),
                Decimal("20"),
                thermal_class=ThermalClass.CHILLED,
            ),
        ],
    )
    assert ev.total_gross_kg == Decimal("35000") > reefer.max_payload_kg
    assert ev.segregation_feasible is False
    assert ev.is_feasible is False
    assert ev.segregation_breaches

    ev_odor = evaluate_equipment_load(
        reefer,
        [
            CargoLine(
                "FISH",
                Decimal("100"),
                Decimal("18000"),
                Decimal("20"),
                thermal_class=ThermalClass.CHILLED,
                emits_strong_odors=True,
            ),
            CargoLine(
                "BUTTER",
                Decimal("100"),
                Decimal("16000"),
                Decimal("20"),
                thermal_class=ThermalClass.CHILLED,
                absorbs_odors=True,
            ),
        ],
    )
    assert ev_odor.segregation_feasible is False
    assert ev_odor.is_feasible is False


def test_empty_zone_hazmat_plus_food_in_one_batch_caught() -> None:
    zone = StorageZone(
        location_id="WH-EMPTY",
        zone_id="Z-HM-EMPTY",
        compatibility=ZoneCompatibilityKey(
            ThermalClass.DRY,
            "RELEASED",
            hazmat_only=False,
            allowed_hazmat_classes=frozenset({"6.1"}),
        ),
        pools=(
            SlotPool(
                "P-1",
                ZoneCompatibilityKey(
                    ThermalClass.DRY,
                    "RELEASED",
                    hazmat_only=False,
                    allowed_hazmat_classes=frozenset({"6.1"}),
                ),
                total_pallet_positions=10,
                used_pallet_positions=0,
                slot_envelope_m3=Decimal("1.8"),
            ),
        ),
        existing_hazmat_classes=(),
    )
    ev = evaluate_zone_capacity(
        (zone,),
        (
            SkuZoneDemand("TOX-61", ThermalClass.DRY, "RELEASED", hazmat_class="6.1", pallets_required=1, gross_mass_kg=Decimal("400")),
            SkuZoneDemand("FOOD-1", ThermalClass.DRY, "RELEASED", hazmat_class=None, is_food_grade=True, pallets_required=1, gross_mass_kg=Decimal("300")),
        ),
    )
    assert ev.is_feasible is False
    assert any(b.code == "HAZMAT_FOOD_CONTAMINATION" for b in ev.breaches)


def test_transport_invalid_piece_dims_and_comex_sanitary_authorities() -> None:
    tr_bad = parse_transport_rows([
        {
            "load_id": "L-BAD-DIM",
            "equipment_type": "parcel",
            "sku_id": "SKU-BD",
            "qty": "1",
            "gross_weight_kg": "5",
            "volume_m3": "0.02",
            "piece_length_mm": "-10",
            "piece_width_mm": "200",
            "piece_height_mm": "200",
        }
    ])
    assert tr_bad.loads == ()
    assert any(
        i.severity == "FAULT" and i.code == "NON_POSITIVE_MEASURE" and "piece_length_mm" in i.missing_columns
        for i in tr_bad.row_issues
    )

    cmx_seremi = parse_comex_shipment_rows([
        {
            "shipment_id": "SH-SEREMI",
            "mode": "COURIER",
            "incoterm": "FOB",
            "currency": "USD",
            "international_freight": "60",
            "international_insurance": "10",
            "sku_id": "SKU-FOOD",
            "qty": "5",
            "unit_price": "40",
            "gross_weight_kg": "10",
            "requires_sanitary_clearance": "SEREMI",
        },
        {
            "shipment_id": "SH-BAD-BOOL",
            "mode": "FCL",
            "incoterm": "FOB",
            "currency": "USD",
            "international_freight": "500",
            "international_insurance": "25",
            "sku_id": "SKU-GARBAGE",
            "qty": "5",
            "unit_price": "100",
            "gross_weight_kg": "50",
            "requires_sanitary_clearance": "maybe_later",
        },
    ])
    by_id = {c.shipment.shipment_id: c.shipment for c in cmx_seremi.shipments}
    assert "SH-SEREMI" in by_id
    line = by_id["SH-SEREMI"].lines[0]
    assert line.requires_sanitary_clearance is True
    assert line.sanitary_authority == "SEREMI"
    val = valuate_shipment(by_id["SH-SEREMI"])
    assert val.regime == "FORMAL_DIN_RESTRICTED"
    assert val.broker_handoff is not None and val.broker_handoff.required is True
    assert "SKU-FOOD" in val.broker_handoff.restricted_skus

    assert "SH-BAD-BOOL" not in by_id
    assert any(
        i.entity_id == "SKU-GARBAGE" and i.severity == "FAULT" and i.code == "INVALID_BOOLEAN_FLAG"
        for i in cmx_seremi.row_issues
    )


# ── 6. Column-mask ablation & dirty-string resilience ──


def test_column_mask_ablation_never_crashes_or_fabricates_zero() -> None:
    base_pkg = {
        "sku_id": "ABL-1",
        "unit_net_weight_kg": "0.9",
        "unit_gross_weight_kg": "1.0",
        "units_per_case": "10",
        "case_length_mm": "400",
        "case_width_mm": "300",
        "case_height_mm": "250",
        "ti": "10",
        "hi": "4",
        "order_qty": "40",
    }
    base_zone = {
        "location_id": "CD-1",
        "zone_id": "Z-DRY",
        "thermal_class": "DRY",
        "hold_status": "RELEASED",
        "total_pallet_positions": "10",
        "used_pallet_positions": "1",
        "slot_envelope_m3": "1.8",
        "slot_max_weight_kg": "1000",
    }
    base_tr = {
        "load_id": "L-1",
        "equipment_type": "40hc",
        "road_jurisdiction": "cl",
        "sku_id": "ABL-1",
        "qty": "40",
        "gross_weight_kg": "40",
        "volume_m3": "0.8",
    }
    base_cmx = {
        "shipment_id": "SH-1",
        "mode": "FCL",
        "incoterm": "FOB",
        "currency": "USD",
        "international_freight": "500",
        "international_insurance": "25",
        "sku_id": "ABL-1",
        "qty": "40",
        "unit_price": "50",
        "gross_weight_kg": "40",
        "hs_code": "8471.30",
    }

    for col in list(base_pkg):
        row = {k: v for k, v in base_pkg.items() if k != col}
        rep = paj.run({"packaging_rows": [row], "zone_rows": [base_zone], "transport_rows": [base_tr], "comex_rows": [base_cmx]})
        assert rep.conservation_delta_e6 == 0
        assert paj.verify(rep) == []

    for col in list(base_zone):
        row = {k: v for k, v in base_zone.items() if k != col}
        rep = paj.run({"packaging_rows": [base_pkg], "zone_rows": [row], "transport_rows": [base_tr], "comex_rows": [base_cmx]})
        assert rep.conservation_delta_e6 == 0
        assert paj.verify(rep) == []

    for col in list(base_tr):
        row = {k: v for k, v in base_tr.items() if k != col}
        rep = paj.run({"packaging_rows": [base_pkg], "zone_rows": [base_zone], "transport_rows": [row], "comex_rows": [base_cmx]})
        assert rep.conservation_delta_e6 == 0
        assert paj.verify(rep) == []

    for col in list(base_cmx):
        row = {k: v for k, v in base_cmx.items() if k != col}
        rep = paj.run({"packaging_rows": [base_pkg], "zone_rows": [base_zone], "transport_rows": [base_tr], "comex_rows": [row]})
        assert rep.conservation_delta_e6 == 0
        assert paj.verify(rep) == []
        if col in ("incoterm", "currency", "international_freight", "international_insurance", "qty", "unit_price"):
            assert all(v.status != "PASSED" for v in rep.comex_valuations)


def test_dirty_scms_olist_strings_resilience_across_all_parsers() -> None:
    pkg_rows = [
        {
            "sku_id": "OK-PKG",
            "unit_net_weight_kg": "1.0",
            "unit_gross_weight_kg": "1.1",
            "units_per_case": "10",
            "case_length_mm": "400",
            "case_width_mm": "300",
            "case_height_mm": "250",
            "ti": "8",
            "hi": "4",
            "order_qty": "20",
        },
        {
            "sku_id": "ZERO-WT",
            "unit_net_weight_kg": "0",
            "unit_gross_weight_kg": "0",
            "units_per_case": "10",
            "case_length_mm": "400",
            "case_width_mm": "300",
            "case_height_mm": "250",
        },
        {
            "sku_id": "NEG-WT",
            "unit_net_weight_kg": "1.0",
            "unit_gross_weight_kg": "-5",
            "units_per_case": "10",
            "case_length_mm": "400",
            "case_width_mm": "300",
            "case_height_mm": "250",
        },
        {
            "sku_id": "NEG-NET",
            "unit_net_weight_kg": "-2",
            "unit_gross_weight_kg": "1.0",
            "units_per_case": "10",
            "case_length_mm": "400",
            "case_width_mm": "300",
            "case_height_mm": "250",
        },
        {
            "sku_id": "SCMS-TEXT",
            "unit_gross_weight_kg": "Weight Captured Separately",
            "units_per_case": "10",
            "case_length_mm": "400",
            "case_width_mm": "300",
            "case_height_mm": "250",
        },
    ]
    zone_rows = [
        {
            "zone_id": "OK-Z",
            "thermal_class": "DRY",
            "total_pallet_positions": "10",
            "used_pallet_positions": "1",
            "slot_envelope_m3": "1.8",
        },
        {
            "zone_id": "BAD-Z-NEG",
            "thermal_class": "DRY",
            "total_pallet_positions": "-5",
            "used_pallet_positions": "0",
            "slot_envelope_m3": "1.8",
        },
        {
            "zone_id": "BAD-Z-TEXT",
            "thermal_class": "DRY",
            "total_pallet_positions": "10",
            "used_pallet_positions": "1",
            "slot_envelope_m3": "Weight Captured Separately",
        },
    ]
    tr_rows = [
        {
            "load_id": "OK-LD",
            "equipment_type": "40hc",
            "sku_id": "OK-PKG",
            "qty": "20",
            "gross_weight_kg": "25",
            "volume_m3": "0.5",
        },
        {
            "load_id": "DIRTY-LD-STR",
            "equipment_type": "40hc",
            "sku_id": "X1",
            "qty": "10",
            "gross_weight_kg": "Weight Captured Separately",
            "volume_m3": "1.0",
        },
        {
            "load_id": "DIRTY-LD-NEG",
            "equipment_type": "40hc",
            "sku_id": "X2",
            "qty": "10",
            "gross_weight_kg": "-5",
            "volume_m3": "1.0",
        },
    ]
    cmx_rows = [
        {
            "shipment_id": "OK-SH",
            "mode": "FCL",
            "incoterm": "FOB",
            "currency": "USD",
            "international_freight": "500",
            "international_insurance": "25",
            "sku_id": "OK-PKG",
            "qty": "20",
            "unit_price": "50",
            "gross_weight_kg": "25",
            "hs_code": "8471.30",
        },
        {
            "shipment_id": "BAD-CURR-200",
            "mode": "FCL",
            "incoterm": "FOB",
            "currency": "200",
            "international_freight": "500",
            "international_insurance": "25",
            "sku_id": "X3",
            "qty": "10",
            "unit_price": "50",
            "gross_weight_kg": "10",
        },
        {
            "shipment_id": "BAD-SCMS-FR",
            "mode": "AIR",
            "incoterm": "N/A - From RDC",
            "currency": "USD",
            "international_freight": "Weight Captured Separately",
            "international_insurance": "0",
            "sku_id": "X4",
            "qty": "5",
            "unit_price": "20",
            "gross_weight_kg": "-5",
        },
    ]

    pkg_res = parse_packaging_rows(pkg_rows)
    zone_res = parse_storage_zone_rows(zone_rows)
    tr_res = parse_transport_rows(tr_rows)
    cmx_res = parse_comex_shipment_rows(cmx_rows)

    assert "OK-PKG" in pkg_res.specs
    assert any(f.sku_id == "ZERO-WT" and f.fault.code == "NON_POSITIVE_MEASURE" for f in pkg_res.faults)
    assert any(f.sku_id == "NEG-WT" and f.fault.code == "NON_POSITIVE_MEASURE" for f in pkg_res.faults)
    assert any(f.sku_id == "NEG-NET" and f.fault.code == "NEGATIVE_MEASURE" for f in pkg_res.faults)
    assert any(f.sku_id == "SCMS-TEXT" and f.fault.code == "MALFORMED_NUMERIC" for f in pkg_res.faults)

    assert [z.zone_id for z in zone_res.zones] == ["OK-Z"]
    assert any(i.entity_id == "BAD-Z-NEG" and i.severity == "FAULT" for i in zone_res.row_issues)
    assert any(i.entity_id == "BAD-Z-TEXT" and i.code == "MALFORMED_NUMERIC" for i in zone_res.row_issues)

    assert [ld.load_id for ld in tr_res.loads] == ["OK-LD"]
    assert any(i.entity_id == "X1" and i.code == "MALFORMED_NUMERIC" for i in tr_res.row_issues)
    assert any(i.entity_id == "X2" and i.code == "NEGATIVE_MEASURE" for i in tr_res.row_issues)

    assert [c.shipment.shipment_id for c in cmx_res.shipments] == ["OK-SH"]
    assert any(i.entity_id == "BAD-CURR-200" and i.code == "INVALID_CURRENCY" for i in cmx_res.row_issues)
    assert any(i.entity_id == "X4" and i.code == "NEGATIVE_MEASURE" for i in cmx_res.row_issues)

    rep = paj.run({
        "packaging_rows": pkg_rows,
        "zone_rows": zone_rows,
        "transport_rows": tr_rows,
        "comex_rows": cmx_rows,
    })
    assert rep.conservation_delta_e6 == 0
    assert paj.verify(rep) == []


# ── 7. Perf & memory budgets + online_retail_I OOM guard + blind CSV leak guard ──


def test_perf_10000_row_mixed_csv_bundle_budget(tmp_path: Path) -> None:
    bundle_dir = tmp_path / "perf_10k"
    bundle_dir.mkdir()

    n_skus = 100
    pkg_rows = [
        {
            "sku_id": f"SKU-{idx:04d}",
            "unit_net_weight_kg": "1.0",
            "unit_gross_weight_kg": "1.1",
            "units_per_case": "10",
            "case_length_mm": "400",
            "case_width_mm": "300",
            "case_height_mm": "250",
            "ti": "10",
            "hi": "4",
            "thermal_class": "DRY",
            "lot_id": f"LOT-{row_i}",
            "lot_qty": "10",
        }
        for row_i in range(2500)
        for idx in (row_i % n_skus,)
    ]
    zone_rows = [
        {
            "location_id": "CD-PERF",
            "zone_id": f"Z-{row_i % 10}",
            "pool_id": f"P-{row_i}",
            "thermal_class": "DRY",
            "hold_status": "RELEASED",
            "total_pallet_positions": "20",
            "used_pallet_positions": "2",
            "slot_envelope_m3": "1.8",
            "slot_max_weight_kg": "1000",
        }
        for row_i in range(1000)
    ]
    tr_rows = [
        {
            "load_id": f"LOAD-{row_i // 20}",
            "equipment_type": "40hc",
            "road_jurisdiction": "cl",
            "sku_id": f"SKU-{row_i % n_skus:04d}",
            "qty": "10",
            "gross_weight_kg": "12",
            "volume_m3": "0.3",
        }
        for row_i in range(2000)
    ]
    cmx_rows = [
        {
            "shipment_id": f"SH-{row_i // 20}",
            "mode": "FCL",
            "incoterm": "FOB",
            "currency": "USD",
            "international_freight": "200",
            "international_insurance": "15",
            "sku_id": f"SKU-{row_i % n_skus:04d}",
            "qty": "10",
            "unit_price": "25",
            "gross_weight_kg": "12",
            "hs_code": "8471.30",
        }
        for row_i in range(2000)
    ]
    sales_rows = [
        {
            "date": f"2026-10-{(row_i % 28) + 1:02d}",
            "product_id": f"SKU-{row_i % n_skus:04d}",
            "quantity": "5",
            "lead_time_days": "10",
        }
        for row_i in range(2500)
    ]

    _write_csv(bundle_dir / "packaging.csv", list(pkg_rows[0].keys()), pkg_rows)
    _write_csv(bundle_dir / "storage_zones.csv", list(zone_rows[0].keys()), zone_rows)
    _write_csv(bundle_dir / "transport.csv", list(tr_rows[0].keys()), tr_rows)
    _write_csv(bundle_dir / "comex.csv", list(cmx_rows[0].keys()), cmx_rows)
    _write_csv(bundle_dir / "sales.csv", list(sales_rows[0].keys()), sales_rows)

    # Measure wall-clock latency cleanly without tracemalloc's ~5x Python malloc overhead.
    t0 = time.perf_counter()
    bundle = discover_level0_bundle(bundle_dir)
    report = paj.run(bundle)
    qa = paj.verify(report)
    elapsed_s = time.perf_counter() - t0

    tracemalloc.start()
    try:
        b_mem = discover_level0_bundle(bundle_dir)
        r_mem = paj.run(b_mem)
        assert paj.verify(r_mem) == []
    finally:
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

    peak_mb = peak_bytes / (1024 * 1024)
    total_rows = (
        len(bundle.packaging_rows)
        + len(bundle.zone_rows)
        + len(bundle.transport_rows)
        + len(bundle.comex_rows)
        + len(bundle.sales_rows)
    )
    assert qa == []
    assert report.conservation_delta_e6 == 0
    assert total_rows == 10_000
    assert elapsed_s < 8.0, f"10k bundle took {elapsed_s:.2f}s >= 8.0s"
    assert peak_mb < 128.0, f"10k bundle peak RAM {peak_mb:.1f} MB >= 128.0 MB"


@pytest.mark.skipif(not _ONLINE_RETAIL_I.is_file(), reason="data/kaggle/online_retail_I.xlsx not present")
def test_online_retail_i_unmapped_xlsx_prefilter_budget() -> None:
    tracemalloc.start()
    t0 = time.perf_counter()
    try:
        with pytest.raises(ValueError, match="no recognizable physical/operational columns"):
            discover_level0_bundle(_ONLINE_RETAIL_I)
    finally:
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

    elapsed_s = time.perf_counter() - t0
    peak_mb = peak_bytes / (1024 * 1024)
    assert elapsed_s < 2.5, f"online_retail_I pre-filter took {elapsed_s:.2f}s >= 2.5s"
    assert peak_mb < 60.0, f"online_retail_I peak RAM {peak_mb:.1f} MB >= 60.0 MB"


@pytest.mark.parametrize("forbidden_col", ["CIF", "MON_178", "VALAD", "CIF-ITEM", "AD_VALOREM"])
def test_assert_no_blind_leak_blocks_forbidden_din_csv_columns(tmp_path: Path, forbidden_col: str) -> None:
    csv_path = tmp_path / "commercial_slice.csv"
    csv_path.write_text(f"NUMENCRIPTADO;FOB;FLETE;{forbidden_col}\n1;1000;100;50\n", encoding="utf-8-sig")
    with pytest.raises(BlindLeakError, match="BLIND_LEAK_DETECTED"):
        assert_no_blind_leak(csv_path)
    with pytest.raises(BlindLeakError, match="BLIND_LEAK_DETECTED"):
        assert_no_blind_leak(tmp_path)


def test_validate_blind_din_commercial_slice_blocks_leaked_key() -> None:
    oracle = DinOracle(
        case_id="DIN-LEAK-TEST",
        fob_usd=Decimal("1000"),
        freight_usd=Decimal("100"),
        insurance_usd=Decimal("20"),
        cif_usd=Decimal("1120"),
        ad_valorem_usd=Decimal("67.20"),
        iva_usd=Decimal("225.57"),
    )
    with pytest.raises(BlindLeakError, match="BLIND_LEAK_DETECTED"):
        validate_blind_din_commercial_slice(
            {
                "shipment_id": "DIN-LEAK-TEST",
                "incoterm": "FOB",
                "international_freight": "100",
                "international_insurance": "20",
                "gross_weight_kg": "500",
                "MON_178": "225.57",
                "lines": [{"sku_id": "A", "qty": "10", "unit_price": "100"}],
            },
            oracle,
        )


def test_physical_units_validation_guards_and_money_fx_ops() -> None:
    for bad in (True, None, object(), float("nan"), "not_a_number"):
        with pytest.raises(ValueError):
            to_decimal(bad)  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="int exacto"):
        e6_to_decimal(1.5)  # type: ignore[arg-type]

    dims = DimensionsMm(Decimal("1000"), Decimal("500.50"), Decimal("400"))
    assert dims.footprint_m2 == Decimal("0.5005")
    assert dims.to_canonical_dict() == {"length_mm": "1E+3", "width_mm": "500.5", "height_mm": "4E+2"}
    with pytest.raises(ValueError):
        DimensionsMm(Decimal("0"), Decimal("500"), Decimal("400"))

    usd_a = MoneyE6(1_500_000, "usd")
    usd_b = MoneyE6(500_000, "USD")
    clp = MoneyE6(1_000_000_000, "CLP")
    assert usd_a.add(usd_b) == MoneyE6(2_000_000, "USD")
    assert usd_a.sub(usd_b) == MoneyE6(1_000_000, "USD")
    with pytest.raises(ValueError, match="incompatibilidad"):
        usd_a.add(clp)
    with pytest.raises(ValueError, match="incompatibilidad"):
        usd_a.sub(clp)
    with pytest.raises(TypeError):
        MoneyE6(True, "USD")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        MoneyE6(100, 123)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="ISO de moneda"):
        MoneyE6(100, "US1")

    fx = FxSnapshot("USD", "CLP", customs_rate=Decimal("950"), spot_rate=Decimal("960"))
    assert fx.convert_customs_e6(usd_a, "USD") == usd_a
    assert fx.convert_spot_e6(MoneyE6(960_000_000, "CLP"), "USD") == MoneyE6(1_000_000, "USD")
    with pytest.raises(ValueError, match="par de conversión"):
        fx.convert_customs_e6(MoneyE6(1_000_000, "EUR"), "JPY")

    with pytest.raises(ValueError):
        prorate_hamilton_e6(-1, [("A", Decimal("1"))])
    with pytest.raises(ValueError):
        prorate_hamilton_e6(100, ())
    with pytest.raises(ValueError, match="clave duplicada"):
        prorate_hamilton_e6(100, [("A", Decimal("1")), ("A", Decimal("2"))])
    with pytest.raises(ValueError, match="suma de pesos"):
        prorate_hamilton_e6(100, [("A", Decimal("0")), ("B", Decimal("0"))])
