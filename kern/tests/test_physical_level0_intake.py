"""Tests Nivel 0: ingesta tolerante a CSV/Excel sucios -> ``src/physical/`` -> Tronco."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import openpyxl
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
from src.csv_io import ForeignSeparatorError
from src.logistics.temperature import ThermalClass
from src.physical import evaluate_equipment_load, project_units, valuate_shipment
from src.trunk.types import ALL_LAWS

# ── 1. Higiene de Excel combinado, unidades mixtas y CSVs sucios ──────────────


def test_excel_merged_cells_mixed_units_totals_and_csv_hygiene(tmp_path: Path) -> None:
    wb = openpyxl.Workbook()
    cover = wb.active
    assert cover is not None
    cover.title = "Portada"
    cover.append(["Reporte Maestro Logístico Exportado ERP"])

    ws = wb.create_sheet("Empaque")
    ws.append(["Maestro SKU Bodega Central"])
    ws.append([])
    ws.append([
        "Código",
        "Peso_Bruto_Unitario_g",
        "Peso_Neto_g",
        "Unidades_Por_Caja",
        "Largo_Caja_cm",
        "Ancho_Caja_cm",
        "Alto_Caja_cm",
        "Ti",
        "Hi",
        "Régimen_Térmico",
        "Lote",
        "Cantidad_Lote",
        "Unnamed: 12",
    ])
    # 3 lotes FEFO con celda SKU combinada + columna unnamed vacía + fila blanca + TOTAL GENERAL
    ws.append(["SKU-XL-1", 520, 500, 10, 40, 30, 25, 10, 5, "Seco", "L1", 10, None])
    ws.append([None, 520, 500, 10, 40, 30, 25, 10, 5, "Seco", "L2", 10, None])
    ws.append([None, 520, 500, 10, 40, 30, 25, 10, 5, "Seco", "L3", 10, None])
    ws.merge_cells("A4:A6")
    ws.append([None] * 13)
    ws.append(["TOTAL GENERAL", None, None, None, None, None, None, None, None, None, None, 30, None])
    xlsx_path = tmp_path / "maestro_empaque.xlsx"
    wb.save(xlsx_path)

    bundle = discover_level0_bundle(xlsx_path)
    assert len(bundle.packaging_rows) == 3
    hyg = bundle.hygiene[0]
    assert hyg.merged_cells_filled >= 2
    assert hyg.rows_dropped_total == 1
    assert hyg.rows_dropped_blank == 1
    assert any("Unnamed" in c for c in hyg.dropped_columns)

    res = parse_packaging_rows(bundle.packaging_rows, source_name=hyg.source_name)
    assert "SKU-XL-1" in res.specs
    spec = res.specs["SKU-XL-1"]
    assert spec.unit.gross_weight_kg == Decimal("0.520")
    assert spec.master_case.dims_mm.length_mm == Decimal("400")
    assert spec.master_case.dims_mm.width_mm == Decimal("300")
    assert res.lot_qtys_by_sku["SKU-XL-1"] == (Decimal("10"), Decimal("10"), Decimal("10"))

    # FEFO por lote fragmenta: 3 cajas de 10u = 3 pallets en vez de 1 pallet agrupado (10x5x10=500u)
    proj_fefo = project_units(spec, 30, lot_qtys=res.lot_qtys_by_sku["SKU-XL-1"])
    proj_flat = project_units(spec, 30)
    assert proj_fefo.pallets_required == 3
    assert proj_flat.pallets_required == 1
    assert proj_fefo.fefo_extra_pallets == 2

    # CSV separado por ';' debe rechazarse explicitamente (regla src.csv_io)
    semi_csv = tmp_path / "packaging_bad.csv"
    semi_csv.write_text("sku_id;units_per_case;case_length_mm\nA1;10;400\n", encoding="utf-8")
    with pytest.raises(ForeignSeparatorError):
        discover_level0_bundle(semi_csv)

    # CSV cp1252 con coma y acentos funciona limpio
    cp_csv = tmp_path / "packaging_cp1252.csv"
    cp_csv.write_bytes(
        "Código,Peso_Bruto_Unitario_kg,Unidades_Por_Caja,Largo_Caja_cm,Ancho_Caja_cm,Alto_Caja_cm,Régimen_Térmico\n"
        "SKU-CP,1.5,6,30,20,20,Refrigerado\n".encode("cp1252")
    )
    cp_bundle = discover_level0_bundle(cp_csv)
    cp_res = parse_packaging_rows(cp_bundle.packaging_rows)
    assert cp_res.specs["SKU-CP"].unit.thermal_class == ThermalClass.CHILLED.value


# ── 2. Falsificación numérica, fechas ambiguas y placeholders ────────────────


def test_strict_parsers_reject_ambiguity_placeholders_and_convert_units() -> None:
    assert parse_strict_decimal("") == (None, None)
    assert parse_strict_decimal("N/A") == (None, "PLACEHOLDER_VALUE")
    assert parse_strict_decimal("TBD") == (None, "PLACEHOLDER_VALUE")
    assert parse_strict_decimal("---") == (None, "PLACEHOLDER_VALUE")
    assert parse_strict_decimal("1.234") == (None, "AMBIGUOUS_NUMBER")
    assert parse_strict_decimal("12,500") == (None, "AMBIGUOUS_NUMBER")
    assert parse_strict_decimal("0.125") == (Decimal("0.125"), None)
    assert parse_strict_decimal("1.234,56") == (Decimal("1234.56"), None)
    assert parse_strict_decimal("6%", allow_percent=True) == (Decimal("0.06"), None)

    assert parse_length_to_mm("40 cm", "alto") == (Decimal("400"), None)
    assert parse_length_to_mm(12, "alto_in") == (Decimal("304.8"), None)
    assert parse_weight_to_kg("500 g", "peso") == (Decimal("0.500"), None)
    assert parse_weight_to_kg(2, "peso_t") == (Decimal("2000"), None)

    assert parse_date_flexible("2026-11-10") == (parse_date_flexible("2026-11-10")[0], None)
    assert parse_date_flexible("04/05/2026") == (None, "AMBIGUOUS_DATE")
    assert parse_date_flexible("25/11/2026")[1] is None


# ── 3. Packaging: maestros imposibles y degradación parcial sin 0.0 ──────────


def test_packaging_master_falsification_and_honest_degradation() -> None:
    rows = [
        # Valido GMA
        {
            "sku_id": "OK-1",
            "unit_net_weight_kg": "0.9",
            "unit_gross_weight_kg": "1.0",
            "units_per_case": "10",
            "case_length_mm": "400",
            "case_width_mm": "300",
            "case_height_mm": "250",
            "ti": "10",
            "hi": "5",
        },
        # Fisicamente imposible: gross < net y Ti=20 imposible en GMA para 400x300
        {
            "sku_id": "BAD-PHYS",
            "unit_net_weight_kg": "2.0",
            "unit_gross_weight_kg": "1.5",
            "units_per_case": "10",
            "case_length_mm": "400",
            "case_width_mm": "300",
            "case_height_mm": "250",
            "ti": "20",
            "hi": "5",
        },
        # Sin dimensiones de caja -> DEGRADED, nunca 0.0
        {
            "sku_id": "NO-DIMS",
            "unit_net_weight_kg": "1.0",
            "unit_gross_weight_kg": "1.1",
            "units_per_case": "10",
            "case_length_mm": "",
            "case_width_mm": "",
            "case_height_mm": "",
            "ti": "8",
            "hi": "4",
        },
        # Placeholder N/A en dimension -> FAULT PLACEHOLDER_VALUE
        {
            "sku_id": "PLACEHOLDER-DIMS",
            "unit_net_weight_kg": "1.0",
            "unit_gross_weight_kg": "1.1",
            "units_per_case": "10",
            "case_length_mm": "N/A",
            "case_width_mm": "300",
            "case_height_mm": "250",
        },
        # Sin Ti/Hi -> PackagingSpec con pallet=None + DEGRADED
        {
            "sku_id": "NO-PALLET",
            "unit_gross_weight_kg": "2.0",
            "units_per_case": "5",
            "case_length_mm": "300",
            "case_width_mm": "200",
            "case_height_mm": "200",
        },
        # Negativo -> FAULT NON_POSITIVE_MEASURE sin botar el lote
        {
            "sku_id": "NEG-DIM",
            "unit_gross_weight_kg": "1.0",
            "units_per_case": "5",
            "case_length_mm": "-100",
            "case_width_mm": "200",
            "case_height_mm": "200",
        },
    ]
    res = parse_packaging_rows(rows)
    assert "OK-1" in res.specs
    assert "NO-PALLET" in res.specs and res.specs["NO-PALLET"].pallet is None
    assert "NO-DIMS" not in res.specs
    assert "NEG-DIM" not in res.specs

    bad_codes = {f.fault.code for f in res.faults if f.sku_id == "BAD-PHYS"}
    assert "MASS_INCONSISTENT" in bad_codes
    assert "TI_GEOMETRY_IMPOSSIBLE" in bad_codes
    assert any(f.sku_id == "NEG-DIM" and f.fault.code == "NON_POSITIVE_MEASURE" for f in res.faults)
    assert any(f.sku_id == "PLACEHOLDER-DIMS" and f.fault.code == "PLACEHOLDER_VALUE" for f in res.faults)
    assert any(i.entity_id == "NO-DIMS" and i.severity == "DEGRADED" for i in res.row_issues)
    assert any(i.entity_id == "NO-PALLET" and i.code == "MISSING_PALLET_PATTERN" for i in res.row_issues)


# ── 4. Zonas no fungibles, D.S. 43, mecánica de rack y overflow sin tarifa ────


def test_storage_zones_orthogonal_ds43_and_rack_breaches() -> None:
    zone_rows = [
        {
            "location_id": "CD-SCL",
            "zone_id": "Z-DRY",
            "thermal_class": "DRY",
            "hold_status": "RELEASED",
            "total_pallet_positions": "2",
            "used_pallet_positions": "0",
            "slot_envelope_m3": "1.8",
            "slot_max_weight_kg": "1000",
            "bay_max_weight_kg": "2500",
            "levels": "4",
            "clear_slot_height_mm": "1400",
        },
        {
            "location_id": "CD-SCL",
            "zone_id": "Z-FRZ-Q",
            "thermal_class": "CONGELADO",
            "hold_status": "CUARENTENA",
            "total_pallet_positions": "10",
            "used_pallet_positions": "2",
            "clear_slot_height_mm": "180 cm",
            "overflow_3pl_cost_pallet_day": "2.50",
        },
        {
            "location_id": "CD-SCL",
            "zone_id": "Z-HAZ",
            "thermal_class": "DRY",
            "hold_status": "LIBERADO",
            "hazmat_only": "si",
            "allowed_hazmat_classes": "3, 5.1, 8",
            "existing_hazmat_classes": "3, 8",
            "total_pallet_positions": "4",
            "used_pallet_positions": "0",
            "slot_envelope_m3": "1.6",
            "hazmat_ground_only": "true",
            "ground_positions_total": "1",
            "ground_positions_used": "0",
        },
    ]
    zres = parse_storage_zone_rows(zone_rows)
    assert len(zres.zones) == 3
    # Zona congelada sin slot_envelope_m3 explícito derivó GMA dejando traza DEGRADED
    assert any(i.entity_id == "Z-FRZ-Q" and i.code == "ASSUMED_GMA_SLOT_FOOTPRINT" for i in zres.row_issues)
    # Cabecera uniforme en cm también se escala exacto a mm
    zres_cm = parse_storage_zone_rows([{
        "zone_id": "Z-CM",
        "thermal_class": "COOL",
        "total_pallet_positions": "5",
        "used_pallet_positions": "1",
        "clear_slot_height_cm": "150",
    }])
    assert zres_cm.zones[0].pools[0].clear_slot_height_mm == Decimal("1500")

    # Construir demandas con conflicto estructural (alto 1600 > claro 1400, 900x4 > bay 2500),
    # overflow en Z-DRY sin tarifa 3PL, y HazMat 5.1 + food en Z-HAZ (existente clase 3)
    pkg_rows = [
        {
            "sku_id": "SKU-HEAVY-TALL",
            "unit_gross_weight_kg": "9",
            "units_per_case": "10",
            "case_length_mm": "400",
            "case_width_mm": "300",
            "case_height_mm": "360",
            "ti": "5",
            "hi": "4",
            "thermal_class": "DRY",
            "order_qty": "600",  # 3 pallets > 2 libres en Z-DRY
        },
        {
            "sku_id": "SKU-OX-FOOD",
            "unit_gross_weight_kg": "2",
            "units_per_case": "10",
            "case_length_mm": "400",
            "case_width_mm": "300",
            "case_height_mm": "250",
            "ti": "8",
            "hi": "3",
            "thermal_class": "DRY",
            "hazmat_class": "5.1",
            "is_food_grade": "true",
            "order_qty": "480",  # 2 pallets > 1 pos piso + choca con Clase 3 + Alimento
        },
    ]
    rep = paj.run(
        {"packaging_rows": pkg_rows, "zone_rows": zone_rows},
        params={"allow_3pl_overflow": True},
    )
    zev = rep.zone_evaluation
    assert zev is not None
    assert not zev.is_feasible
    assert zev.missing_zone_3pl_rate is True
    codes = {b.code for b in zev.breaches}
    assert "SLOT_CLEAR_HEIGHT_EXCEEDED" in codes
    assert "BAY_FRAME_WEIGHT_EXCEEDED" in codes
    assert "HAZMAT_ZONE_SEGREGATION" in codes
    assert "HAZMAT_FOOD_CONTAMINATION" in codes
    assert "HAZMAT_GROUND_LEVEL_REQUIRED" in codes
    assert zev.mass_conservation_delta_e6 == 0
    assert zev.pallet_conservation_delta == 0
    assert zev.volume_conservation_delta_e6 == 0


# ── 5. Transporte: precipicio D.S. 158, Parcel Jensen, deficit-weight ────────


def test_transport_intermodal_cliff_parcel_jensen_and_deficit_weight() -> None:
    rows = [
        # 40'HC con 26.4 t -> cabe en placa CSC (26.58 t), rompe D.S. 158 Chile (24.4 t con tracto 15 t + tara 3.9 t)
        {
            "load_id": "L-CLIFF",
            "equipment_type": "40hc",
            "road_jurisdiction": "cl",
            "sku_id": "SKU-DENSE",
            "qty": "1320",
            "gross_weight_kg": "26400",
            "volume_m3": "32",
            "pallets_required": "18",
        },
        # Parcel 3 piezas identicas con paso 0.5 kg y tramos de deficit-weight
        {
            "load_id": "L-PARCEL",
            "equipment_type": "parcel",
            "sku_id": "SKU-AIR",
            "qty": "3",
            "piece_count": "3",
            "gross_weight_kg": "12.3",  # 4.1 kg/pieza real vs (40*30*30)/5000=7.2 -> redondeo 7.5 * 3 = 22.5 kg
            "volume_m3": "0.108",
            "piece_length_cm": "40",
            "piece_width_cm": "30",
            "piece_height_cm": "30",
            "weight_breaks": "0:6.00;25:4.50",
        },
        # Reefer mezclando FROZEN + CHILLED sin multi-compartimento
        {
            "load_id": "L-REEFER-MIX",
            "equipment_type": "40hc_reefer",
            "sku_id": "SKU-FRZ",
            "qty": "10",
            "gross_weight_kg": "5000",
            "volume_m3": "20",
            "thermal_class": "FROZEN",
        },
        {
            "load_id": "L-REEFER-MIX",
            "equipment_type": "40hc_reefer",
            "sku_id": "SKU-CHL",
            "qty": "10",
            "gross_weight_kg": "4000",
            "volume_m3": "15",
            "thermal_class": "CHILLED",
        },
    ]
    tres = parse_transport_rows(rows)
    by_id = {ld.load_id: ld for ld in tres.loads}

    ev_cliff = evaluate_equipment_load(
        by_id["L-CLIFF"].equipment,
        by_id["L-CLIFF"].lines,
        road_jurisdiction=by_id["L-CLIFF"].road_jurisdiction,
    )
    assert ev_cliff.intermodal_cliff_hit is True
    assert ev_cliff.binding_constraint == "INTERMODAL_ROAD_WEIGH_OUT"

    ev_parcel = evaluate_equipment_load(by_id["L-PARCEL"].equipment, by_id["L-PARCEL"].lines)
    assert ev_parcel.chargeable_weight_kg == Decimal("22.5")

    ev_rf = evaluate_equipment_load(by_id["L-REEFER-MIX"].equipment, by_id["L-REEFER-MIX"].lines)
    assert ev_rf.segregation_feasible is False

    rep = paj.run({"transport_rows": rows})
    # Deficit-weight bumping: 22.5 kg @ $6 = $135 vs bump a 25 kg @ $4.50 = $112.50
    cost_e6, billed_w, rate_e6 = rep.transport_freight_quotes_e6["L-PARCEL"]
    assert billed_w == Decimal("25")
    assert cost_e6 == 112_500_000
    assert rate_e6 == 4_500_000


# ── 6. Comex: doble FX, IVA aislado, reloj LFD, Ley 21.713 y sin colapso ────


def test_comex_two_ledger_lfd_ley21713_and_honest_degradation() -> None:
    rows = [
        # Embarque FOB sin seguro declarado (uninsured=True -> 2% teórico), reloj portuario en demurrage
        {
            "shipment_id": "FCL-CL-1",
            "mode": "FCL",
            "incoterm": "FOB",
            "currency": "USD",
            "reporting_currency": "CLP",
            "customs_fx_rate": "950",
            "spot_fx_rate": "965",
            "international_freight": "4000",
            "uninsured": "si",
            "destination_local_charges": "965000",
            "local_charges_currency": "CLP",
            "clearance_week": "2",
            "eta_date": "2026-11-01",
            "discharge_date": "2026-11-02",
            "gate_out_date": "2026-11-08",
            "free_days_demurrage": "3",
            "demurrage_brackets": "1-2:150;3+:250",
            "sku_id": "SKU-M1",
            "qty": "100",
            "unit_price": "200",
            "gross_weight_kg": "3000",
            "volume_m3": "18",
            "hs_code": "8471.30",
        },
        {
            "shipment_id": "FCL-CL-1",
            "mode": "FCL",
            "incoterm": "FOB",
            "currency": "USD",
            "sku_id": "SKU-M2",
            "qty": "50",
            "unit_price": "400",
            "gross_weight_kg": "2000",
            "volume_m3": "12",
            "hs_code": "8517.62",
            "tlc_origin_certified": "true",
        },
        # Falta póliza de seguro y uninsured=False -> NOT_EVALUABLE (nunca asume 0)
        {
            "shipment_id": "MISS-INS",
            "mode": "FCL",
            "incoterm": "FOB",
            "currency": "USD",
            "international_freight": "1500",
            "sku_id": "SKU-X",
            "qty": "10",
            "unit_price": "500",
            "gross_weight_kg": "500",
            "volume_m3": "4",
        },
        # Courier <= USD 500 -> Ley 21.713 SIMPLIFIED_LOW_VALUE_LE_500 (AV=0%, IVA=19%)
        {
            "shipment_id": "COU-LOW",
            "mode": "COURIER",
            "incoterm": "FOB",
            "currency": "USD",
            "international_freight": "40",
            "international_insurance": "10",
            "sku_id": "SKU-L",
            "qty": "3",
            "unit_price": "100",
            "gross_weight_kg": "4",
            "volume_m3": "0.02",
        },
        # Solo ETA sin discharge_date + gate_out -> reloj portuario NOT_EVALUABLE
        {
            "shipment_id": "ETA-ONLY",
            "mode": "FCL",
            "incoterm": "FOB",
            "currency": "USD",
            "international_freight": "1000",
            "international_insurance": "50",
            "eta_date": "2026-11-01",
            "gate_out_date": "2026-11-10",
            "sku_id": "SKU-E",
            "qty": "10",
            "unit_price": "100",
            "gross_weight_kg": "100",
            "volume_m3": "1",
        },
    ]
    res = parse_comex_shipment_rows(rows)
    vals = {
        cx.shipment.shipment_id: valuate_shipment(
            cx.shipment,
            gate_out_date=cx.gate_out_date,
            empty_return_date=cx.empty_return_date,
            equipment_count=cx.equipment_count,
            reporting_currency=cx.reporting_currency,
        )
        for cx in res.shipments
    }

    v1 = vals["FCL-CL-1"]
    assert v1.status == "PASSED"
    assert v1.theoretical_insurance_applied is True
    assert v1.proration_conservation_delta_e6 == 0
    assert v1.port_clock is not None
    # 2026-11-08 - 2026-11-02 = 6d; 3 libres -> 3d cobrados = 150 + 150 + 250 = 550 USD
    assert v1.port_clock.total_e6 == 550_000_000
    assert v1.broker_handoff is not None and v1.broker_handoff.required is True
    assert v1.inventory_landed_cost_e6 is not None and v1.customs_vat_cash_outflow_e6 is not None
    assert v1.inventory_landed_cost_e6 + v1.customs_vat_cash_outflow_e6 == v1.total_cash_outflow_e6

    assert vals["MISS-INS"].status == "NOT_EVALUABLE"
    assert "international_insurance_e6" in vals["MISS-INS"].missing_columns

    v_cou = vals["COU-LOW"]
    assert v_cou.status == "PASSED"
    assert v_cou.regime == "SIMPLIFIED_LOW_VALUE_LE_500"
    assert v_cou.ad_valorem_total_e6 == 0
    assert (v_cou.customs_vat_cash_outflow_e6 or 0) > 0

    v_eta = vals["ETA-ONLY"]
    assert v_eta.status == "NOT_EVALUABLE"
    assert "discharge_date" in v_eta.missing_columns


# ── 7. Carpeta E2E + Tronco + Degradación parcial + Guardas + Hypothesis ──────


def test_folder_audit_e2e_trunk_coupling_partial_degradation_and_guards(tmp_path: Path) -> None:
    folder = tmp_path / "client_level0"
    folder.mkdir()
    (folder / "stock.csv").write_text(
        "product_id,book_on_hand,on_order,daily_demand,demand_std_daily,reorder_point,unit_cost,list_price,shelf_life_days\n"
        "SKU-1,100,0,10,1,40,50,90,180\n",
        encoding="utf-8",
    )
    (folder / "sales.csv").write_text(
        "date,product_id,quantity,lead_time_days\n2026-10-01,SKU-1,100,10\n2026-10-11,SKU-1,100,10\n",
        encoding="utf-8",
    )
    (folder / "receipts.csv").write_text(
        "product_id,supplier,order_date,receipt_date,agreed_price,dpo_days,moq,order_multiple\n"
        "SKU-1,SUP-1,2026-09-01,2026-09-11,50,30,10,10\n"
        "SKU-1,SUP-1,2026-09-15,2026-09-25,50,30,10,10\n",
        encoding="utf-8",
    )
    (folder / "dock.csv").write_text(
        "location_id,arrival_rate_lambda,exception_prob_pe,service_rate_h,staff_n\nCD-1,8,0.05,4,2\n",
        encoding="utf-8",
    )
    cash_rows = ["week_index,committed_outflow_week,cash_cap_week"] + [f"{w},0,500000" for w in range(12)]
    (folder / "cash.csv").write_text("\n".join(cash_rows) + "\n", encoding="utf-8")
    (folder / "packaging.csv").write_text(
        "sku_id,unit_net_weight_kg,unit_gross_weight_kg,units_per_case,case_length_mm,case_width_mm,case_height_mm,ti,hi,thermal_class,order_qty\n"
        "SKU-1,0.9,1.0,10,400,300,250,10,5,DRY,100\n",
        encoding="utf-8",
    )
    (folder / "storage_zones.csv").write_text(
        "location_id,zone_id,thermal_class,hold_status,total_pallet_positions,used_pallet_positions,slot_envelope_m3,slot_max_weight_kg,levels\n"
        "CD-1,Z-DRY,DRY,RELEASED,20,2,1.8,1000,4\n",
        encoding="utf-8",
    )
    (folder / "transport.csv").write_text(
        "load_id,equipment_type,road_jurisdiction,sku_id,qty\nLOAD-1,40hc,cl,SKU-1,100\n",
        encoding="utf-8",
    )
    (folder / "comex.csv").write_text(
        "shipment_id,mode,incoterm,currency,international_freight,uninsured,clearance_week,sku_id,qty,unit_price,hs_code\n"
        "SH-1,FCL,FOB,USD,1200,true,2,SKU-1,100,50,8471.30\n",
        encoding="utf-8",
    )

    b1 = paj.prepare(folder)
    r1 = paj.run(b1)
    assert paj.verify(r1) == []
    assert all(st_v == "EVALUATED" for st_v in r1.domain_statuses.values())
    assert r1.conservation_delta_e6 == 0
    assert r1.trunk_dossier is not None
    assert tuple(v.law_id for v in r1.trunk_dossier.verdicts) == ALL_LAWS
    assert r1.trunk_dossier.conservation_delta_e6 == 0

    b2 = paj.prepare(folder)
    r2 = paj.run(b2)
    assert r1.sha256_report == r2.sha256_report

    out_dir = tmp_path / "out_audit"
    written = paj.write_operational(r1, out_dir, client="Demo")
    assert written["json"].is_file() and written["md"].is_file()
    deck = paj.build_deck(r1, client="Demo")
    assert "## Executive summary" in deck.to_markdown()

    # Solo packaging -> otros dominios honestamente NOT_EVALUABLE, verify == []
    only_pkg = tmp_path / "only_pkg"
    only_pkg.mkdir()
    (only_pkg / "packaging.csv").write_text(
        "sku_id,unit_gross_weight_kg,units_per_case,case_length_mm,case_width_mm,case_height_mm,ti,hi\n"
        "SKU-ONLY,2.0,5,400,300,250,8,4\n",
        encoding="utf-8",
    )
    r_partial = paj.run(paj.prepare(only_pkg))
    assert paj.verify(r_partial) == []
    assert r_partial.domain_statuses["packaging"] == "EVALUATED"
    for absent_dom in ("storage_zones", "transport", "comex"):
        assert r_partial.domain_statuses[absent_dom] == "NOT_EVALUABLE"
        assert r_partial.missing_by_domain[absent_dom]
        assert r_partial.risk_if_skipped_by_domain[absent_dom]

    # Basura pura falla prepare limpiamente
    junk_csv = tmp_path / "junk.csv"
    junk_csv.write_text("foo,bar,baz\njunk,junk,junk\n", encoding="utf-8")
    with pytest.raises(ValueError):
        paj.prepare(junk_csv)

    # Guarda contra escribir en src/
    with pytest.raises(ValueError):
        paj.write_operational(r_partial, Path(__file__).resolve().parents[1] / "src" / "forbidden_test_out")


@settings(max_examples=35, deadline=None)
@given(
    qty=st.integers(min_value=1, max_value=200),
    freight_val=st.one_of(st.just(""), st.just("N/A"), st.just("1.234"), st.just("1500")),
    ins_val=st.one_of(st.just(""), st.just("TBD"), st.just("200")),
    uninsured_flag=st.booleans(),
)
def test_hypothesis_no_silent_collapse_and_zero_conservation_delta(
    qty: int,
    freight_val: str,
    ins_val: str,
    uninsured_flag: bool,
) -> None:
    report = paj.run(
        {
            "packaging_rows": [
                {
                    "sku_id": "H-SKU",
                    "unit_net_weight_kg": "1.0",
                    "unit_gross_weight_kg": "1.1",
                    "units_per_case": "10",
                    "case_length_mm": "400",
                    "case_width_mm": "300",
                    "case_height_mm": "250",
                    "ti": "10",
                    "hi": "4",
                    "order_qty": str(qty),
                }
            ],
            "comex_rows": [
                {
                    "shipment_id": "H-SH",
                    "mode": "FCL",
                    "incoterm": "FOB",
                    "currency": "USD",
                    "international_freight": freight_val,
                    "international_insurance": ins_val,
                    "uninsured": "true" if uninsured_flag else "false",
                    "sku_id": "H-SKU",
                    "qty": str(qty),
                    "unit_price": "25",
                }
            ],
        }
    )
    assert report.conservation_delta_e6 == 0
    assert paj.verify(report) == []
    # Si flete fue vacio, N/A o ambiguo ("1.234"), jamas puede reportar PASSED ni colapsar a 0
    if freight_val in ("", "N/A", "1.234"):
        assert all(v.status != "PASSED" for v in report.comex_valuations)


def test_physical_audit_job_cli_write_deck_and_verify_guards(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report = paj.run(
        {
            "packaging_rows": [
                {
                    "sku_id": "SKU-OK",
                    "unit_net_weight_kg": "2.0",
                    "unit_gross_weight_kg": "2.2",
                    "units_per_case": "10",
                    "case_length_mm": "400",
                    "case_width_mm": "300",
                    "case_height_mm": "250",
                    "ti": "10",
                    "hi": "4",
                    "order_qty": "2000",
                },
                {
                    "sku_id": "SKU-BAD-WEIGHT",
                    "unit_net_weight_kg": "3.0",
                    "unit_gross_weight_kg": "1.0",
                    "units_per_case": "5",
                    "case_length_mm": "300",
                    "case_width_mm": "200",
                    "case_height_mm": "200",
                    "ti": "10",
                    "hi": "4",
                },
            ],
            "zone_rows": [
                {
                    "location_id": "CD-1",
                    "zone_id": "Z-DRY",
                    "thermal_class": "DRY",
                    "hold_status": "RELEASED",
                    "total_pallet_positions": "2",
                    "used_pallet_positions": "0",
                    "slot_envelope_m3": "1.8",
                    "slot_max_weight_kg": "1000",
                }
            ],
            "transport_rows": [
                {
                    "load_id": "L-CLIFF-CLI",
                    "equipment_type": "40hc",
                    "road_jurisdiction": "cl",
                    "sku_id": "SKU-OK",
                    "qty": "12000",
                    "gross_weight_kg": "26400",
                    "volume_m3": "30",
                }
            ],
            "comex_rows": [
                {
                    "shipment_id": "SH-CLI",
                    "mode": "FCL",
                    "incoterm": "FOB",
                    "currency": "USD",
                    "international_freight": "1000",
                    "uninsured": "true",
                    "sku_id": "SKU-OK",
                    "qty": "100",
                    "unit_price": "50",
                    "gross_weight_kg": "220",
                    "hs_code": "8471.30",
                }
            ],
        }
    )
    assert paj.verify(report) == []
    out_dir = tmp_path / "full_out"
    written = paj.write_operational(report, out_dir, client="FullTest")
    assert {
        "json",
        "md",
        "packaging_faults_csv",
        "storage_zone_breaches_csv",
        "transport_loads_csv",
        "comex_valuations_csv",
        "intake_degradations_csv",
    } <= set(written)
    deck = paj.build_deck(report, client="FullTest")
    finding_titles = {f.title for f in deck.findings}
    assert "Physically Impossible ERP Packaging Masters Detected" in finding_titles
    assert "Non-Fungible Zone / Rack Breaches" in finding_titles
    assert "Transport Physical or Legal Ceiling Hit" in finding_titles

    # verify() error branches + _bundle_from_payload guard
    with pytest.raises(TypeError, match="payload inválido"):
        paj.run("not_a_mapping")  # type: ignore[arg-type]

    all_absent = replace(report, domain_statuses={k: "NOT_EVALUABLE" for k in report.domain_statuses})
    assert "ningún dominio físico pudo evaluarse ni parcialmente" in paj.verify(all_absent)
    no_miss = replace(
        report,
        domain_statuses={**report.domain_statuses, "trunk": "NOT_EVALUABLE"},
        missing_by_domain={**report.missing_by_domain, "trunk": ()},
        risk_if_skipped_by_domain={**report.risk_if_skipped_by_domain, "trunk": ""},
    )
    qa_no_miss = paj.verify(no_miss)
    assert any("sin missing_by_domain" in x for x in qa_no_miss)
    assert any("sin risk_if_skipped" in x for x in qa_no_miss)

    bad_delta = replace(report, conservation_delta_e6=1, sha256_report="short")
    qa_delta = paj.verify(bad_delta)
    assert any("conservation_delta_e6=1" in x for x in qa_delta)
    assert any("sha256_report inválido" in x for x in qa_delta)

    bad_comex = replace(
        report.comex_valuations[0],
        total_cash_outflow_e6=(report.comex_valuations[0].total_cash_outflow_e6 or 0) + 100,
        broker_handoff=None,
    )
    qa_comex = paj.verify(replace(report, comex_valuations=(bad_comex,)))
    assert any("fuga IVA aduanero" in x for x in qa_comex)
    assert any("falta BrokerHandoff obligatorio" in x for x in qa_comex)

    # CLI main() OK + missing input + unmappable input
    in_folder = tmp_path / "cli_in"
    in_folder.mkdir()
    (in_folder / "packaging.csv").write_text(
        "sku_id,unit_gross_weight_kg,units_per_case,case_length_mm,case_width_mm,case_height_mm,ti,hi\n"
        "SKU-CLI,1.0,10,400,300,250,10,4\n",
        encoding="utf-8",
    )
    cli_out = tmp_path / "cli_out"
    assert paj.main(["--input", str(in_folder), "--out", str(cli_out)]) == 0
    assert "AUDIT_OK" in capsys.readouterr().out
    assert paj.main(["--input", str(tmp_path / "does_not_exist.csv"), "--out", str(cli_out)]) == 2
    assert "ERROR:" in capsys.readouterr().err
    junk_csv = tmp_path / "cli_junk.csv"
    junk_csv.write_text("foo,bar\nx,y\n", encoding="utf-8")
    assert paj.main(["--input", str(junk_csv), "--out", str(cli_out)]) == 2
