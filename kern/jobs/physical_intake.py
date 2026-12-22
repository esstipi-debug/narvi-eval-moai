"""Ingesta Nivel 0 tolerante a CSV/Excel sucios hacia ``src/physical/`` (0 LLM, Decimal exacto).

Convierte planillas ERP heterogéneas (Odoo, SAP B1, Softland, Defontana, Contpaqi o Excel manual)
con unidades mixtas (cm/mm/in, g/kg/lb), encabezados con tildes, celdas combinadas y filas de
``TOTAL`` en los 4 objetos físicos inmutables de Kern y en ``CanonicalWorldState``.

Regla invariante: todo faltante o ambigüedad (``1.234``, ``N/A``, ``04/05/2026``) queda
explícitamente registrado en ``IntakeRowIssue`` o degradado a ``None`` (``NOT_EVALUABLE``);
jamás se fabrica ``0.0`` silencioso.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import pandas as pd

from src.columns import AmbiguousColumnError, normalize_header, pick_column
from src.csv_io import read_client_csv
from src.doc_identifiers import is_placeholder_garbage
from src.excel_hygiene import clean_frame, read_clean_table
from src.logistics.hazmat import normalize_hazmat_class
from src.logistics.temperature import ThermalClass, normalize_thermal_class
from src.physical import (
    CL_LEY_21713_RULE,
    PALLET_EUR_MM,
    PALLET_GMA_MM,
    CargoLine,
    CustomsClock,
    DimensionsMm,
    FreightMode,
    FxSnapshot,
    HoldStatus,
    ImportShipment,
    InnerPackSpec,
    MasterCaseSpec,
    MoneyE6,
    PackagingSpec,
    PalletPattern,
    PhysicalFault,
    PortFeeBracket,
    ShipmentLine,
    SlotPool,
    StorageZone,
    TransportEquipment,
    UnitSpec,
    WeightBreakTier,
    ZoneCompatibilityKey,
    container_20ft,
    container_40ft,
    container_40hc,
    container_40hc_reefer,
    parcel_courier,
    project_units,
    truck_from_jurisdiction,
    validate_packaging_master,
)
from src.physical.units import decimal_ctx, decimal_to_e6, to_decimal
from src.trunk.world_state import CanonicalWorldState, TransportLaneRecord, load_level0_from_rows

_ZERO = Decimal("0")
_HUNDRED = Decimal("100")
_EXCEL_SUFFIXES = (".xlsx", ".xlsm", ".xls")
_HEADER_SCAN_ROWS = 12
_UNNAMED_RE = re.compile(r"^unnamed:?\s*\d*$", re.IGNORECASE)
_NUMERIC_RE = re.compile(r"^([+-]?)(\d[\d.,]*)$")
_NON_FINITE_RE = re.compile(r"^[+-]?(nan|inf(inity)?)$", re.IGNORECASE)
_INLINE_UNIT_RE = re.compile(r"^(.+?)\s*([a-zA-Z]+)$")
_ISO_DATE_RE = re.compile(r"^\s*(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[T\s].*)?$")
_SLASH_DATE_RE = re.compile(r"^\s*(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\s*$")
_MON_DATE_RE = re.compile(r"^\s*(\d{1,2})[-/\s]([A-Za-z]{3})[-/\s](\d{2}|\d{4})\s*$")
_COMPACT_DDMMYYYY_RE = re.compile(r"^\s*(\d{2})(\d{2})(\d{4})\s*$")
_MONTH_ABBR_EN: dict[str, int] = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_SANITARY_AUTHORITIES: frozenset[str] = frozenset({
    "SAG", "ISP", "SEREMI", "SEREMI SALUD", "DIRECTEMAR", "DGMN",
})

_LENGTH_FACTORS_MM: dict[str, Decimal] = {
    "mm": Decimal("1"),
    "cm": Decimal("10"),
    "m": Decimal("1000"),
    "in": Decimal("25.4"),
    "inch": Decimal("25.4"),
    "inches": Decimal("25.4"),
    "pulg": Decimal("25.4"),
}
_WEIGHT_FACTORS_KG: dict[str, Decimal] = {
    "kg": Decimal("1"),
    "kgs": Decimal("1"),
    "kilogram": Decimal("1"),
    "kilograms": Decimal("1"),
    "g": Decimal("0.001"),
    "gr": Decimal("0.001"),
    "gramos": Decimal("0.001"),
    "grams": Decimal("0.001"),
    "lb": Decimal("0.45359237"),
    "lbs": Decimal("0.45359237"),
    "t": Decimal("1000"),
    "ton": Decimal("1000"),
    "mt": Decimal("1000"),
}
_VOLUME_FACTORS_M3: dict[str, Decimal] = {
    "m3": Decimal("1"),
    "cbm": Decimal("1"),
    "l": Decimal("0.001"),
    "lt": Decimal("0.001"),
    "cm3": Decimal("0.000001"),
    "cc": Decimal("0.000001"),
}

DomainName = Literal[
    "packaging",
    "storage_zones",
    "transport",
    "comex",
    "stock",
    "sales",
    "receipts",
    "cycle_counts",
    "space",
    "dock",
    "cash",
]
IssueSeverity = Literal["FAULT", "DEGRADED"]


# ── Dataclasses de entrada Nivel 0 ────────────────────────────────────────────


@dataclass(frozen=True)
class TableHygieneSummary:
    """Resumen auditable de limpieza aplicada a un CSV o una hoja Excel."""

    source_name: str
    domain: str
    rows_in: int
    rows_kept: int
    rows_dropped_blank: int
    rows_dropped_total: int
    dropped_columns: tuple[str, ...]
    merged_cells_filled: int
    detected_columns: tuple[str, ...]


@dataclass(frozen=True)
class IntakeRowIssue:
    """Falla o degradación explícita en una fila de entrada Nivel 0."""

    source: str
    domain: DomainName
    row_index: int
    entity_id: str
    severity: IssueSeverity
    code: str
    missing_columns: tuple[str, ...] = ()
    detail: str = ""


@dataclass(frozen=True)
class PackagingFaultRecord:
    """Vincula un ``sku_id`` con una falla física/maestra en su ``PackagingSpec``."""

    sku_id: str
    fault: PhysicalFault


@dataclass(frozen=True)
class PackagingIntakeResult:
    """Resultado estructurado de ``parse_packaging_rows``."""

    specs: dict[str, PackagingSpec]
    faults: tuple[PackagingFaultRecord, ...]
    lot_qtys_by_sku: dict[str, tuple[Decimal, ...]]
    order_qtys_by_sku: dict[str, Decimal]
    sku_zone_profiles: dict[str, tuple[str, str, str | None]]
    row_issues: tuple[IntakeRowIssue, ...]
    hygiene: tuple[TableHygieneSummary, ...] = ()


@dataclass(frozen=True)
class StorageZoneIntakeResult:
    """Resultado estructurado de ``parse_storage_zone_rows``."""

    zones: tuple[StorageZone, ...]
    row_issues: tuple[IntakeRowIssue, ...]
    hygiene: tuple[TableHygieneSummary, ...] = ()


@dataclass(frozen=True)
class TransportLoadInput:
    """Carga discreta lista para ``evaluate_equipment_load`` y ``HAT_TRANSPORTE``."""

    load_id: str
    equipment: TransportEquipment
    lines: tuple[CargoLine, ...]
    road_jurisdiction: str | None = None
    tractor_chassis_tare_kg: Decimal | None = None
    lane_distance_km: Decimal | None = None
    equipment_trip_cost_usd: Decimal | None = None
    weight_breaks: tuple[WeightBreakTier, ...] = ()


@dataclass(frozen=True)
class TransportIntakeResult:
    """Resultado estructurado de ``parse_transport_rows``."""

    loads: tuple[TransportLoadInput, ...]
    lanes: tuple[TransportLaneRecord, ...]
    equipments: tuple[TransportEquipment, ...]
    row_issues: tuple[IntakeRowIssue, ...]
    hygiene: tuple[TableHygieneSummary, ...] = ()


@dataclass(frozen=True)
class ComexShipmentInput:
    """Embarque listo para ``valuate_shipment`` con fechas de reloj portuario."""

    shipment: ImportShipment
    gate_out_date: date | None = None
    empty_return_date: date | None = None
    equipment_count: int = 1
    reporting_currency: str | None = None


@dataclass(frozen=True)
class ComexIntakeResult:
    """Resultado estructurado de ``parse_comex_shipment_rows``."""

    shipments: tuple[ComexShipmentInput, ...]
    row_issues: tuple[IntakeRowIssue, ...]
    hygiene: tuple[TableHygieneSummary, ...] = ()
    unevaluable_headers: tuple[tuple[str, tuple[str, ...]], ...] = ()


@dataclass(frozen=True)
class Level0PhysicalBundle:
    """Colección completa de tablas clasificadas desde archivo o carpeta Nivel 0."""

    source_files: tuple[str, ...]
    hygiene: tuple[TableHygieneSummary, ...]
    packaging_rows: tuple[dict[str, object], ...] = ()
    zone_rows: tuple[dict[str, object], ...] = ()
    transport_rows: tuple[dict[str, object], ...] = ()
    comex_rows: tuple[dict[str, object], ...] = ()
    stock_rows: tuple[dict[str, object], ...] = ()
    sales_rows: tuple[dict[str, object], ...] = ()
    unmapped_sources: tuple[str, ...] = ()
    receipts_rows: tuple[dict[str, object], ...] = ()
    cycle_count_rows: tuple[dict[str, object], ...] = ()
    space_rows: tuple[dict[str, object], ...] = ()
    dock_rows: tuple[dict[str, object], ...] = ()
    cash_rows: tuple[dict[str, object], ...] = ()


# ── Tablas de alias multilenguaje (Odoo, SAP B1, Softland, Excel LatAm) ───────

_PACKAGING_ALIASES: dict[str, tuple[str, ...]] = {
    "sku_id": (
        "sku_id", "sku", "product_id", "item_id", "item_code", "codigo", "codigo_producto",
        "cod_producto", "articulo", "codigo_articulo", "material", "referencia",
    ),
    "unit_net_weight_kg": (
        "unit_net_weight_kg", "unit_net_kg", "net_weight_kg", "net_weight_g", "net_weight",
        "peso_neto_kg", "peso_neto_g", "peso_neto_unitario", "peso_neto",
    ),
    "unit_gross_weight_kg": (
        "unit_gross_weight_kg", "unit_gross_kg", "gross_weight_kg", "gross_weight_g",
        "unit_weight_kg", "unit_weight_g", "peso_bruto_unitario_kg", "peso_bruto_unitario_g",
        "peso_bruto_unitario", "peso_unitario_kg", "peso_unitario_g", "peso_bruto_kg",
    ),
    "unit_length": (
        "unit_length_mm", "unit_length_cm", "unit_length_m", "unit_length_in",
        "unit_l_mm", "unit_l_cm", "largo_unidad_mm", "largo_unidad_cm", "largo_unidad",
    ),
    "unit_width": (
        "unit_width_mm", "unit_width_cm", "unit_width_m", "unit_width_in",
        "unit_w_mm", "unit_w_cm", "ancho_unidad_mm", "ancho_unidad_cm", "ancho_unidad",
    ),
    "unit_height": (
        "unit_height_mm", "unit_height_cm", "unit_height_m", "unit_height_in",
        "unit_h_mm", "unit_h_cm", "alto_unidad_mm", "alto_unidad_cm", "alto_unidad",
    ),
    "units_per_inner": ("units_per_inner", "inner_qty", "unidades_por_inner", "uxinner"),
    "inner_tare_kg": ("inner_tare_kg", "inner_tare_g", "tara_inner_kg", "tara_inner"),
    "units_per_case": (
        "units_per_case", "case_pack", "case_pack_qty", "pack_size", "order_multiple",
        "unidades_por_caja", "u_por_caja", "unidades_caja", "multiplo_de_caja", "uxc",
    ),
    "case_length": (
        "case_length_mm", "case_length_cm", "case_length_m", "case_length_in",
        "master_case_length_mm", "master_case_length_cm", "case_l_mm", "case_l_cm",
        "largo_caja_mm", "largo_caja_cm", "largo_caja",
    ),
    "case_width": (
        "case_width_mm", "case_width_cm", "case_width_m", "case_width_in",
        "master_case_width_mm", "master_case_width_cm", "case_w_mm", "case_w_cm",
        "ancho_caja_mm", "ancho_caja_cm", "ancho_caja",
    ),
    "case_height": (
        "case_height_mm", "case_height_cm", "case_height_m", "case_height_in",
        "master_case_height_mm", "master_case_height_cm", "case_h_mm", "case_h_cm",
        "alto_caja_mm", "alto_caja_cm", "alto_caja",
    ),
    "case_tare_kg": ("case_tare_kg", "case_tare_g", "tara_caja_kg", "tara_caja_g", "tara_caja"),
    "declared_case_gross_kg": (
        "declared_case_gross_weight_kg", "case_gross_weight_kg", "case_gross_kg",
        "peso_bruto_caja_kg", "peso_caja_kg",
    ),
    "stackable": ("stackable", "apilable"),
    "max_stack_layers": ("max_stack_layers", "max_stack", "camas_max", "apilado_max"),
    "max_top_load_kg": ("max_top_load_kg", "top_load_kg", "compresion_max_kg", "carga_superior_max_kg"),
    "ti": ("ti", "cases_per_layer_ti", "cajas_por_camada", "cajas_por_capa", "cajas_base"),
    "hi": ("hi", "layers_per_pallet_hi", "camadas_por_pallet", "capas_por_pallet", "niveles_pallet"),
    "pallet_type": ("pallet_type", "pallet_standard", "tarima", "tipo_pallet"),
    "pallet_tare_kg": ("pallet_tare_kg", "tara_pallet_kg", "tara_tarima_kg"),
    "max_pallet_height_mm": (
        "max_pallet_height_mm", "max_pallet_height_cm", "altura_max_pallet_mm", "altura_max_pallet_cm",
    ),
    "max_overhang_mm": ("max_overhang_mm", "max_overhang_cm", "voladizo_max_mm"),
    "deck_max_dynamic_kg": ("deck_max_dynamic_kg", "pallet_max_weight_kg", "peso_max_tarima_kg"),
    "clear_height_mm": ("clear_height_mm", "clear_height_cm", "claro_libre_mm", "altura_clara_mm"),
    "thermal_class": ("thermal_class", "regimen_termico", "zona_termica", "temperatura_clase"),
    "hold_status": ("hold_status", "estado_calidad", "qa_status", "bloqueo_calidad", "estatus"),
    "hazmat_class": ("hazmat_class", "clase_hazmat", "imo_class", "un_class", "clase_peligrosa"),
    "is_food_grade": ("is_food_grade", "food_grade", "grado_alimenticio", "es_alimento"),
    "absorbs_odors": ("absorbs_odors", "absorbe_olores"),
    "emits_strong_odors": ("emits_strong_odors", "emite_olores"),
    "lot_id": ("lot_id", "lote", "batch_id", "batch"),
    "lot_qty": ("lot_qty", "cantidad_lote", "stock_lote"),
    "order_qty": ("order_qty", "qty", "quantity", "cantidad", "pedido"),
}

_ZONE_ALIASES: dict[str, tuple[str, ...]] = {
    "location_id": ("location_id", "warehouse_id", "bodega", "cd", "planta", "site"),
    "zone_id": ("zone_id", "zona_id", "zona", "zone", "area_bodega"),
    "pool_id": ("pool_id", "rack_pool", "grupo_racks", "pasillo_pool"),
    "thermal_class": ("thermal_class", "regimen_termico", "zona_termica", "temperatura_clase"),
    "hold_status": ("hold_status", "estado_calidad", "qa_status", "estatus"),
    "hazmat_only": ("hazmat_only", "solo_hazmat", "bodega_sustpel", "requiere_hazmat"),
    "allowed_hazmat_classes": ("allowed_hazmat_classes", "clases_hazmat_permitidas", "clases_permitidas"),
    "existing_hazmat_classes": ("existing_hazmat_classes", "clases_hazmat_existentes", "hazmat_existente"),
    "total_pallet_positions": (
        "total_pallet_positions", "pallet_positions_total", "posiciones_totales",
        "capacidad_posiciones", "capacidad_pallets", "posiciones_pallet",
    ),
    "used_pallet_positions": (
        "used_pallet_positions", "pallet_positions_used", "posiciones_usadas",
        "posiciones_ocupadas", "pallets_ocupados",
    ),
    "slot_envelope_m3": ("slot_envelope_m3", "slot_volume_m3", "volumen_posicion_m3", "m3_posicion"),
    "slot_length_mm": ("slot_length_mm", "slot_length_cm", "largo_posicion_mm", "largo_posicion_cm"),
    "slot_width_mm": ("slot_width_mm", "slot_width_cm", "ancho_posicion_mm", "ancho_posicion_cm"),
    "clear_slot_height_mm": (
        "clear_slot_height_mm", "clear_slot_height_cm", "claro_libre_nivel_mm", "altura_clara_mm",
    ),
    "slot_max_weight_kg": ("slot_max_weight_kg", "beam_max_weight_kg", "peso_max_posicion_kg", "capacidad_viga_kg"),
    "bay_max_weight_kg": ("bay_max_weight_kg", "upright_max_weight_kg", "peso_max_marco_kg", "capacidad_cuerpo_kg"),
    "levels": ("levels", "niveles", "rack_levels"),
    "hazmat_ground_only": ("hazmat_ground_only", "hazmat_solo_piso"),
    "ground_positions_total": ("ground_positions_total", "posiciones_piso_total", "posiciones_nivel_0"),
    "ground_positions_used": ("ground_positions_used", "posiciones_piso_usadas"),
    "lane_depth": ("lane_depth", "profundidad_posicion"),
    "overflow_3pl_cost_pallet_day": (
        "overflow_3pl_cost_pallet_day", "overflow_3pl_pallet_day", "tarifa_3pl_pallet_dia",
        "costo_3pl_pallet_dia", "overflow_3pl_cost_pallet_day_usd",
    ),
    "overflow_3pl_cost_m3_day": (
        "overflow_3pl_cost_m3_day", "tarifa_3pl_m3_dia", "costo_3pl_m3_dia",
        "overflow_3pl_cost_m3_day_usd",
    ),
}

_TRANSPORT_ALIASES: dict[str, tuple[str, ...]] = {
    "load_id": ("load_id", "despacho_id", "shipment_id", "viaje_id", "trip_id", "orden_carga"),
    "equipment_type": ("equipment_type", "equipment_id", "equipo", "tipo_equipo", "vehiculo", "contenedor"),
    "sku_id": ("sku_id", "sku", "product_id", "codigo", "codigo_producto"),
    "qty": ("qty", "quantity", "cantidad", "unidades", "order_qty"),
    "gross_weight_kg": (
        "gross_weight_kg", "line_gross_weight_kg", "weight_kg", "peso_bruto_kg",
        "peso_bruto_t", "peso_kg", "peso_total_kg",
    ),
    "volume_m3": ("volume_m3", "effective_volume_m3", "cbm", "volumen_m3", "volumen"),
    "pallets_required": ("pallets_required", "pallets", "pallet_count", "cantidad_pallets"),
    "piece_count": ("piece_count", "pieces", "packages", "bultos", "cajas", "cartons"),
    "piece_length_mm": ("piece_length_mm", "piece_length_cm", "largo_bulto_mm", "largo_bulto_cm"),
    "piece_width_mm": ("piece_width_mm", "piece_width_cm", "ancho_bulto_mm", "ancho_bulto_cm"),
    "piece_height_mm": ("piece_height_mm", "piece_height_cm", "alto_bulto_mm", "alto_bulto_cm"),
    "pallet_height_mm": ("pallet_height_mm", "pallet_height_cm", "altura_pallet_mm", "altura_pallet_cm"),
    "thermal_class": ("thermal_class", "regimen_termico", "temperatura_clase"),
    "hazmat_class": ("hazmat_class", "clase_hazmat", "imo_class"),
    "is_food_grade": ("is_food_grade", "food_grade", "grado_alimenticio"),
    "absorbs_odors": ("absorbs_odors", "absorbe_olores"),
    "emits_strong_odors": ("emits_strong_odors", "emite_olores"),
    "road_jurisdiction": ("road_jurisdiction", "jurisdiction", "jurisdiccion_vial", "pais_destino"),
    "tractor_chassis_tare_kg": ("tractor_chassis_tare_kg", "tractor_tare_kg", "tara_tracto_chasis_kg"),
    "genset_tare_kg": ("genset_tare_kg", "tara_genset_kg"),
    "lane_distance_km": ("lane_distance_km", "distance_km", "distancia_km", "km"),
    "equipment_trip_cost": ("equipment_trip_cost", "trip_cost_usd", "costo_viaje_usd", "flete_viaje"),
    "weight_breaks": ("weight_breaks", "tramos_tarifa", "tarifa_tramos"),
}

_COMEX_ALIASES: dict[str, tuple[str, ...]] = {
    "shipment_id": ("shipment_id", "operacion_id", "bl_no", "awb_no", "embarque_id", "carpeta"),
    "mode": ("mode", "freight_mode", "modo", "via_transporte"),
    "incoterm": ("incoterm", "incoterms", "clausula"),
    "currency": ("currency", "moneda", "divisa"),
    "reporting_currency": ("reporting_currency", "moneda_reporte"),
    "international_freight": ("international_freight", "freight", "flete_internacional", "flete"),
    "international_insurance": ("international_insurance", "insurance", "seguro_internacional", "seguro"),
    "uninsured": ("uninsured", "sin_seguro", "sin_poliza"),
    "origin_precarriage": ("origin_precarriage", "exw_precarriage", "gastos_origen"),
    "post_import_inland": ("post_import_inland", "inland_deduction", "flete_interno_destino"),
    "post_import_duties": ("post_import_duties", "ddp_duties_included"),
    "destination_local_charges": ("destination_local_charges", "local_charges", "gastos_locales"),
    "local_charges_currency": ("local_charges_currency", "moneda_gastos_locales"),
    "broker_fee": ("broker_fee", "honorarios_aga", "honorarios_aduanas"),
    "broker_fee_currency": ("broker_fee_currency", "moneda_aga"),
    "customs_fx_rate": ("customs_fx_rate", "dolar_aduanero", "tc_aduanero"),
    "spot_fx_rate": ("spot_fx_rate", "spot_rate", "tc_spot", "dolar_observado"),
    "fx_quote_currency": ("fx_quote_currency", "moneda_destino_fx"),
    "clearance_week": ("clearance_week", "semana_desaduanamiento", "semana_pago"),
    "sku_id": ("sku_id", "sku", "product_id", "codigo", "codigo_producto"),
    "qty": ("qty", "quantity", "cantidad", "unidades"),
    "unit_price": ("invoice_unit_price", "unit_price", "precio_unitario_fob", "precio_unitario"),
    "gross_weight_kg": ("gross_weight_kg", "gross_weight", "peso_bruto_kg", "peso_bruto"),
    "volume_m3": ("volume_m3", "cbm", "volumen_m3"),
    "chargeable_weight_kg": ("chargeable_weight_kg", "chargeable_weight", "peso_tarificable_kg"),
    "hs_code": ("hs_code", "hts_code", "partida_arancelaria", "arancel_codigo"),
    "duty_rate": ("duty_rate", "ad_valorem_rate", "tasa_ad_valorem", "arancel_pct"),
    "tlc_origin_certified": ("tlc_origin_certified", "tlc", "fta_origin", "certificado_origen"),
    "requires_sanitary_clearance": (
        "requires_sanitary_clearance", "visto_bueno", "seremi_sag", "isp", "restringido",
    ),
    "is_hazmat": ("is_hazmat", "hazmat", "mercancia_peligrosa"),
    "eta_date": ("eta_date", "eta", "fecha_eta"),
    "discharge_date": ("discharge_date", "fecha_descarga", "descarga_efectiva"),
    "gate_out_date": ("gate_out_date", "fecha_retiro", "retiro_puerto"),
    "empty_return_date": ("empty_return_date", "fecha_devolucion_vacio"),
    "free_days_demurrage": ("free_days_demurrage", "dias_libres_demurrage", "dias_libres_estadia"),
    "free_days_detention": ("free_days_detention", "dias_libres_detention"),
    "combined_dd": ("combined_dd", "dd_combinado"),
    "demurrage_daily_rate": ("demurrage_daily_rate", "tarifa_demurrage_dia"),
    "demurrage_brackets": ("demurrage_brackets", "tramos_demurrage"),
    "detention_daily_rate": ("detention_daily_rate", "tarifa_detention_dia"),
    "detention_brackets": ("detention_brackets", "tramos_detention"),
    "is_reefer": ("is_reefer", "reefer"),
    "reefer_plugin_free_days": ("reefer_plugin_free_days", "dias_libres_conexion_reefer"),
    "reefer_plugin_daily_rate": ("reefer_plugin_daily_rate", "tarifa_conexion_reefer_dia"),
    "is_hazmat_direct_discharge": ("is_hazmat_direct_discharge", "retiro_directo_hazmat"),
    "equipment_count": ("equipment_count", "contenedores", "cantidad_contenedores"),
    "port_currency": ("port_currency", "moneda_puerto"),
}

_STOCK_SIG = (
    "book_on_hand", "on_hand", "stock", "stock_actual", "existencia", "on_order",
    "reorder_point", "shelf_life_days", "unit_cost", "costo_unitario",
)
_SALES_SIG = (
    "date", "fecha", "quantity", "qty", "demand", "demanda", "daily_demand", "demanda_diaria",
)
_RECEIPTS_SIG = ("receipt_date", "order_date", "agreed_price", "dpo_days", "payment_terms", "supplier")
_CASH_SIG = ("week_index", "committed_outflow_week", "cash_cap_week", "cash_cap_per_week", "budget_cap_total")
_DOCK_SIG = ("arrival_rate_lambda", "exception_prob_pe", "service_rate_h", "staff_n", "bypass_pressure_b")
_CYCLE_SIG = ("physical_qty", "counted_qty", "book_bias_pct", "s4_unresolved_phantom")
_SPACE_SIG = ("used_volume_m3", "available_volume_m3", "overflow_3pl_cost_m3_day")

_ALL_HEADER_PROBE_KEYS: frozenset[str] = frozenset(
    k
    for alias in (
        [a for grp in _PACKAGING_ALIASES.values() for a in grp]
        + [a for grp in _ZONE_ALIASES.values() for a in grp]
        + [a for grp in _TRANSPORT_ALIASES.values() for a in grp]
        + [a for grp in _COMEX_ALIASES.values() for a in grp]
        + list(_STOCK_SIG)
        + list(_SALES_SIG)
        + list(_RECEIPTS_SIG)
        + list(_CASH_SIG)
        + list(_DOCK_SIG)
        + list(_CYCLE_SIG)
        + list(_SPACE_SIG)
    )
    if len(k := normalize_header(alias)) >= 3
)


# ── Helpers estrictos de parseo (0 silencios sobre basura/ambigüedad) ─────────


def _is_missing_cell(raw: object) -> bool:
    if raw is None or isinstance(raw, bool):
        return raw is None
    if isinstance(raw, float):
        return math.isnan(raw)
    try:
        na_check = pd.isna(raw)
        if isinstance(na_check, (bool,)):
            if na_check:
                return True
    except TypeError:
        pass
    return isinstance(raw, str) and not raw.strip()


def _grouped_thousands(parts: list[str]) -> bool:
    return (
        len(parts) > 1
        and all(p.isdigit() for p in parts)
        and 1 <= len(parts[0]) <= 3
        and all(len(p) == 3 for p in parts[1:])
    )


def _strip_optional_suffix_unit(text: str, valid_units: Mapping[str, Decimal]) -> tuple[str, str | None]:
    m = _INLINE_UNIT_RE.match(text.strip())
    if m is None:
        return text, None
    unit_key = m.group(2).lower()
    if unit_key in valid_units:
        return m.group(1).strip(), unit_key
    return text, None


def _resolve_decimal_sep(params: Mapping[str, object] | None) -> Literal[".", ","] | None:
    if not params:
        return None
    raw = params.get("decimal_sep")
    if raw in (None, ""):
        return None
    if raw in (".", ","):
        return raw  # type: ignore[return-value]
    raise ValueError(f"decimal_sep inválido: {raw!r} (esperado '.', ',' o None)")


def _parse_mixed_sep_number(sign: str, body: str) -> tuple[Decimal | None, str | None]:
    dec = "." if body.rfind(".") > body.rfind(",") else ","
    thou = "," if dec == "." else "."
    head, _, tail = body.rpartition(dec)
    if not tail.isdigit() or not _grouped_thousands(head.split(thou)):
        return None, "MALFORMED_NUMERIC"
    return to_decimal(sign + head.replace(thou, "") + "." + tail), None


def _resolve_single_sep_number(
    sign: str,
    sep: str,
    head: str,
    tail: str,
    decimal_sep: Literal[".", ","] | None,
) -> tuple[Decimal | None, str | None]:
    if not head.isdigit() or not tail.isdigit():
        return None, "MALFORMED_NUMERIC"
    if len(tail) == 3 and len(head) <= 3 and not head.startswith("0"):
        if decimal_sep is None:
            return None, "AMBIGUOUS_NUMBER"
        if sep == decimal_sep:
            return to_decimal(sign + head + "." + tail), None
        return to_decimal(sign + head + tail), None
    return to_decimal(sign + head + "." + tail), None


def _parse_numeric_body(
    body_text: str,
    decimal_sep: Literal[".", ","] | None = None,
) -> tuple[Decimal | None, str | None]:
    match = _NUMERIC_RE.match(body_text.replace(" ", ""))
    if match is None:
        return None, "MALFORMED_NUMERIC"
    sign, body = match.groups()
    dots, commas = body.count("."), body.count(",")
    if not dots and not commas:
        return to_decimal(sign + body), None
    if dots and commas:
        return _parse_mixed_sep_number(sign, body)
    sep = "." if dots else ","
    parts = body.split(sep)
    if len(parts) > 2:
        if decimal_sep is not None and sep == decimal_sep:
            return None, "MALFORMED_NUMERIC"
        return (to_decimal(sign + body.replace(sep, "")), None) if _grouped_thousands(parts) else (None, "MALFORMED_NUMERIC")
    return _resolve_single_sep_number(sign, sep, parts[0], parts[1], decimal_sep)


def parse_strict_decimal(
    raw: object,
    *,
    allow_percent: bool = False,
    decimal_sep: Literal[".", ","] | None = None,
) -> tuple[Decimal | None, str | None]:
    """Convierte ``raw`` a ``Decimal(prec=100)`` sin adivinar ``1.234`` ni colapsar ``N/A``."""
    if _is_missing_cell(raw):
        return None, None
    if isinstance(raw, bool):
        return None, "MALFORMED_NUMERIC"
    if isinstance(raw, Decimal):
        return (raw, None) if raw.is_finite() else (None, "MALFORMED_NUMERIC")
    if isinstance(raw, int):
        return to_decimal(raw), None
    if isinstance(raw, float):
        return (to_decimal(raw), None) if math.isfinite(raw) else (None, "MALFORMED_NUMERIC")

    text = str(raw).strip()
    if is_placeholder_garbage(text):
        return None, "PLACEHOLDER_VALUE"
    if _NON_FINITE_RE.match(text.replace(" ", "")):
        return None, "MALFORMED_NUMERIC"

    pct_scale = False
    if allow_percent and text.endswith("%"):
        pct_scale = True
        text = text[:-1].strip()
        if not text:
            return None, "MALFORMED_NUMERIC"

    parsed, err = _parse_numeric_body(text, decimal_sep=decimal_sep)
    if err is not None or parsed is None:
        return None, err
    if pct_scale:
        parsed = decimal_ctx().divide(parsed, _HUNDRED)
    return parsed, None


def _unit_from_header(header_name: str | None, valid_units: Mapping[str, Decimal], default_unit: str) -> str:
    if not header_name:
        return default_unit
    norm = re.sub(r"[^a-z0-9]+", "_", header_name.strip().lower()).strip("_")
    for unit_key in sorted(valid_units, key=len, reverse=True):
        if norm == unit_key or norm.endswith(f"_{unit_key}"):
            return unit_key
    return default_unit


def _parse_scaled_quantity(
    raw: object,
    header_name: str | None,
    factors: Mapping[str, Decimal],
    default_unit: str,
    *,
    decimal_sep: Literal[".", ","] | None = None,
) -> tuple[Decimal | None, str | None]:
    if _is_missing_cell(raw):
        return None, None
    unit = _unit_from_header(header_name, factors, default_unit)
    clean_raw = raw
    if isinstance(raw, str):
        text = raw.strip()
        if is_placeholder_garbage(text):
            return None, "PLACEHOLDER_VALUE"
        clean_raw, inline_unit = _strip_optional_suffix_unit(text, factors)
        if inline_unit is not None:
            unit = inline_unit
    val, err = parse_strict_decimal(clean_raw, decimal_sep=decimal_sep)
    if err is not None or val is None:
        return None, err
    return decimal_ctx().multiply(val, factors[unit]), None


def parse_length_to_mm(
    raw: object,
    header_name: str | None = None,
    *,
    default_unit: str = "mm",
    decimal_sep: Literal[".", ","] | None = None,
) -> tuple[Decimal | None, str | None]:
    """Convierte longitud en ``mm``/``cm``/``m``/``in`` a milímetros exactos."""
    return _parse_scaled_quantity(raw, header_name, _LENGTH_FACTORS_MM, default_unit, decimal_sep=decimal_sep)


def parse_weight_to_kg(
    raw: object,
    header_name: str | None = None,
    *,
    default_unit: str = "kg",
    decimal_sep: Literal[".", ","] | None = None,
) -> tuple[Decimal | None, str | None]:
    """Convierte masa en ``kg``/``g``/``lb``/``t`` a kilogramos exactos."""
    return _parse_scaled_quantity(raw, header_name, _WEIGHT_FACTORS_KG, default_unit, decimal_sep=decimal_sep)


def parse_volume_to_m3(
    raw: object,
    header_name: str | None = None,
    *,
    default_unit: str = "m3",
    decimal_sep: Literal[".", ","] | None = None,
) -> tuple[Decimal | None, str | None]:
    """Convierte volumen en ``m3``/``cbm``/``L``/``cm3`` a metros cúbicos exactos."""
    return _parse_scaled_quantity(raw, header_name, _VOLUME_FACTORS_M3, default_unit, decimal_sep=decimal_sep)


def parse_thermal_class_strict(raw: object) -> tuple[ThermalClass | None, str | None]:
    """Normaliza ``DRY``/``COOL``/``CHILLED``/``FROZEN`` (EN + ES) o marca falla."""
    if _is_missing_cell(raw):
        return None, None
    text = str(raw).strip()
    if is_placeholder_garbage(text):
        return None, "PLACEHOLDER_VALUE"
    try:
        return normalize_thermal_class(text), None
    except ValueError:
        return None, "INVALID_THERMAL_CLASS"


def parse_hold_status_strict(raw: object) -> tuple[HoldStatus | None, str | None]:
    """Normaliza ``RELEASED`` / ``QUARANTINE`` (EN + ES) o marca falla."""
    if _is_missing_cell(raw):
        return None, None
    text = str(raw).strip().upper()
    if is_placeholder_garbage(text):
        return None, "PLACEHOLDER_VALUE"
    if text in ("RELEASED", "LIBERADO", "APROBADO", "OK", "LIBRE", "AVAILABLE"):
        return "RELEASED", None
    if text in ("QUARANTINE", "CUARENTENA", "RETENIDO", "HOLD", "BLOCKED", "BLOQUEADO"):
        return "QUARANTINE", None
    return None, "INVALID_HOLD_STATUS"


def parse_bool_flag(raw: object) -> tuple[bool | None, str | None]:
    """Convierte booleanos EN/ES explícitos sin colapsar ``None`` ni texto desconocido."""
    if _is_missing_cell(raw):
        return None, None
    if isinstance(raw, bool):
        return raw, None
    if isinstance(raw, (int, float)) and raw in (0, 1):
        return bool(raw), None
    text = str(raw).strip().casefold()
    if is_placeholder_garbage(text):
        return None, "PLACEHOLDER_VALUE"
    if text in ("true", "t", "1", "yes", "y", "si", "sí"):
        return True, None
    if text in ("false", "f", "0", "no", "n"):
        return False, None
    return None, "INVALID_BOOL"


def _parse_mon_or_compact_date(
    text: str,
    date_format: str | None,
) -> tuple[date | None, str | None] | None:
    mon_m = _MON_DATE_RE.match(text)
    if mon_m is not None:
        mon = _MONTH_ABBR_EN.get(mon_m.group(2).lower())
        if mon is None:
            return None, "MALFORMED_DATE"
        yr = int(mon_m.group(3))
        year = yr + 2000 if len(mon_m.group(3)) == 2 else yr
        try:
            return date(year, mon, int(mon_m.group(1))), None
        except ValueError:
            return None, "MALFORMED_DATE"
    if date_format == "DDMMYYYY":
        cmp_m = _COMPACT_DDMMYYYY_RE.match(text)
        if cmp_m is not None:
            try:
                return date(int(cmp_m.group(3)), int(cmp_m.group(2)), int(cmp_m.group(1))), None
            except ValueError:
                return None, "MALFORMED_DATE"
    return None


def _parse_slash_date(text: str) -> tuple[date | None, str | None]:
    slash_m = _SLASH_DATE_RE.match(text)
    if slash_m is None:
        return None, "MALFORMED_DATE"
    p1, p2, yr = int(slash_m.group(1)), int(slash_m.group(2)), int(slash_m.group(3))
    year = yr + 2000 if len(slash_m.group(3)) == 2 else yr
    if p1 <= 12 and p2 <= 12:
        return None, "AMBIGUOUS_DATE"
    day, month = (p1, p2) if p1 > 12 else (p2, p1)
    try:
        return date(year, month, day), None
    except ValueError:
        return None, "MALFORMED_DATE"


def parse_date_flexible(
    raw: object,
    *,
    date_format: str | None = None,
    zero_sentinel_missing: bool = False,
) -> tuple[date | None, str | None]:
    """Lee fechas ISO, ``D-Mon-YY`` o ``DDMMYYYY``; rechaza ``04/05/2026`` con ``AMBIGUOUS_DATE``."""
    if _is_missing_cell(raw):
        return None, None
    if isinstance(raw, datetime):
        return raw.date(), None
    if isinstance(raw, date):
        return raw, None
    text = str(raw).strip()
    if zero_sentinel_missing and text == "00000000":
        return None, None
    if is_placeholder_garbage(text):
        return None, "PLACEHOLDER_VALUE"

    iso_m = _ISO_DATE_RE.match(text)
    if iso_m is not None:
        try:
            y, m, d = int(iso_m.group(1)), int(iso_m.group(2)), int(iso_m.group(3))
            return date(y, m, d), None
        except ValueError:
            return None, "MALFORMED_DATE"

    named = _parse_mon_or_compact_date(text, date_format)
    if named is not None:
        return named
    return _parse_slash_date(text)


# ── Lectura e higiene de CSV y Excel multi-hoja ───────────────────────────────


def _pick_col_safe(columns: Sequence[object], candidates: Sequence[str], override: object = None) -> str | None:
    try:
        return pick_column(columns, override, candidates)
    except AmbiguousColumnError:
        return None


def _collect_headers(rows: Sequence[Mapping[str, object]]) -> list[object]:
    seen: dict[object, None] = {}
    for row in rows:
        for k in row:
            if k not in seen:
                seen[k] = None
    return list(seen.keys())


def _map_domain_columns(
    headers: Sequence[object],
    aliases: Mapping[str, tuple[str, ...]],
    params: Mapping[str, object] | None = None,
    prefix: str = "",
) -> dict[str, str]:
    col_map: dict[str, str] = {}
    p = params or {}
    for canonical, candidates in aliases.items():
        override = p.get(f"{prefix}{canonical}_col") if prefix else p.get(f"{canonical}_col")
        matched = _pick_col_safe(headers, candidates, override)
        if matched is not None:
            col_map[canonical] = matched
    return col_map


def _choose_key_column(columns: Sequence[object]) -> str:
    priority = (
        *_PACKAGING_ALIASES["sku_id"],
        *_ZONE_ALIASES["zone_id"],
        *_TRANSPORT_ALIASES["load_id"],
        *_COMEX_ALIASES["shipment_id"],
        "product_id",
        "sku",
    )
    hit = _pick_col_safe(columns, priority)
    if hit is not None:
        return hit
    for c in columns:
        name = str(c)
        if name.strip() and not _UNNAMED_RE.match(name.strip()):
            return name
    return str(columns[0]) if columns else "col_0"


def _detect_excel_header_row(ws: Any) -> int | None:
    best: tuple[int, int] | None = None
    for row_idx, row in enumerate(ws.iter_rows(max_row=_HEADER_SCAN_ROWS, values_only=True)):
        if row is None:
            continue
        score = len({k for cell in row if (k := normalize_header(cell)) and k in _ALL_HEADER_PROBE_KEYS})
        if score > 0 and (best is None or score > best[0]):
            best = (score, row_idx)
    return None if best is None else best[1]


def _drop_empty_unnamed_csv_cols(frame: pd.DataFrame) -> tuple[pd.DataFrame, tuple[str, ...]]:
    to_drop: list[str] = []
    for col in frame.columns:
        cname = str(col)
        if _UNNAMED_RE.match(cname.strip()) and all(_is_missing_cell(v) for v in frame[col]):
            to_drop.append(cname)
    if not to_drop:
        return frame, ()
    return frame.drop(columns=to_drop), tuple(to_drop)


def _load_clean_csv(path: Path, params: Mapping[str, object]) -> tuple[pd.DataFrame, TableHygieneSummary]:
    read_kw: dict[str, object] = {"dtype": str, "keep_default_na": False}
    if params.get("sep"):
        read_kw["sep"] = str(params["sep"])
    raw = read_client_csv(path, **read_kw)
    raw, extra_unnamed = _drop_empty_unnamed_csv_cols(raw)
    key_col = _choose_key_column(list(raw.columns))
    cleaned = clean_frame(raw, key_column=key_col, numeric_columns=())
    hyg = TableHygieneSummary(
        source_name=path.name,
        domain="unclassified",
        rows_in=cleaned.rows_in,
        rows_kept=len(cleaned.frame),
        rows_dropped_blank=int(cleaned.dropped.get("fila_vacia", 0)),
        rows_dropped_total=int(cleaned.dropped.get("fila_de_total", 0)),
        dropped_columns=tuple(dict.fromkeys([*extra_unnamed, *cleaned.dropped_columns])),
        merged_cells_filled=0,
        detected_columns=tuple(str(c) for c in cleaned.frame.columns),
    )
    return cleaned.frame, hyg


def _load_clean_excel_sheets(
    path: Path,
    forced_domain: DomainName | None = None,
) -> list[tuple[str, pd.DataFrame, TableHygieneSummary]]:
    from openpyxl import load_workbook

    wb = load_workbook(path, read_only=True, data_only=True)
    sheet_candidates: list[tuple[str, int, str]] = []
    try:
        for sname in wb.sheetnames:
            ws = wb[sname]
            hdr_idx = _detect_excel_header_row(ws)
            if hdr_idx is None:
                continue
            hdr_rows = list(ws.iter_rows(min_row=hdr_idx + 1, max_row=hdr_idx + 1, values_only=True))
            hdr_vals = [str(c) if c is not None else f"Unnamed: {i}" for i, c in enumerate(hdr_rows[0] if hdr_rows else ())]
            if not hdr_vals:
                continue
            if forced_domain is None and _classify_domain(f"{path.name}::{sname}", hdr_vals) is None:
                continue
            sheet_candidates.append((sname, hdr_idx, _choose_key_column(hdr_vals)))
    finally:
        wb.close()

    results: list[tuple[str, pd.DataFrame, TableHygieneSummary]] = []
    for sname, hdr_idx, key_col in sheet_candidates:
        cleaned = read_clean_table(path, key_column=key_col, sheet=sname, header_row=hdr_idx, numeric_columns=())
        frame, extra_unnamed = _drop_empty_unnamed_csv_cols(cleaned.frame)
        hyg = TableHygieneSummary(
            source_name=f"{path.name}::{sname}",
            domain="unclassified",
            rows_in=cleaned.rows_in,
            rows_kept=len(frame),
            rows_dropped_blank=int(cleaned.dropped.get("fila_vacia", 0)),
            rows_dropped_total=int(cleaned.dropped.get("fila_de_total", 0)),
            dropped_columns=tuple(dict.fromkeys([*extra_unnamed, *cleaned.dropped_columns])),
            merged_cells_filled=sum(int(v) for v in cleaned.filled.values()),
            detected_columns=tuple(str(c) for c in frame.columns),
        )
        results.append((sname, frame, hyg))
    return results


def _count_signature_hits(columns: Sequence[object], sigs: Sequence[str]) -> int:
    norm_cols = {normalize_header(c) for c in columns if not _UNNAMED_RE.match(str(c))}
    return sum(1 for s in sigs if normalize_header(s) in norm_cols)


_DOMAIN_NAME_HINTS: tuple[tuple[DomainName, tuple[str, ...], int], ...] = (
    ("packaging", ("packag", "empaq"), 3),
    ("storage_zones", ("zone", "zona", "bodega"), 3),
    ("transport", ("transp", "fleet", "flete"), 3),
    ("comex", ("comex", "import", "embarq", "aduana"), 3),
    ("stock", ("stock", "invent"), 2),
    ("sales", ("sales", "venta", "demand"), 2),
    ("receipts", ("receipt", "recib", "recep"), 2),
    ("cash", ("cash", "caja"), 3),
    ("dock", ("dock", "muelle"), 3),
)

_SIG_DOMAIN_SPECS: tuple[tuple[DomainName, tuple[str, ...], int], ...] = (
    ("stock", _STOCK_SIG, 1),
    ("sales", _SALES_SIG, 1),
    ("receipts", _RECEIPTS_SIG, 2),
    ("cash", _CASH_SIG, 1),
    ("dock", _DOCK_SIG, 2),
    ("cycle_counts", _CYCLE_SIG, 1),
    ("space", _SPACE_SIG, 1),
)

_PHYS_CORE_SIGNATURES: tuple[tuple[DomainName, dict[str, tuple[str, ...]], tuple[str, ...]], ...] = (
    ("packaging", {"units_per_case": _PACKAGING_ALIASES["units_per_case"], "case_length": _PACKAGING_ALIASES["case_length"]}, ("packag", "empaq")),
    ("storage_zones", {"total_pallet_positions": _ZONE_ALIASES["total_pallet_positions"], "zone_id": _ZONE_ALIASES["zone_id"]}, ("zone", "zona")),
    ("transport", {"equipment_type": _TRANSPORT_ALIASES["equipment_type"], "road_jurisdiction": _TRANSPORT_ALIASES["road_jurisdiction"]}, ("transp",)),
    ("comex", {"incoterm": _COMEX_ALIASES["incoterm"], "international_freight": _COMEX_ALIASES["international_freight"], "hs_code": _COMEX_ALIASES["hs_code"]}, ("comex", "import")),
)


def _classify_domain(source_name: str, columns: Sequence[object]) -> DomainName | None:
    scores: dict[DomainName, int] = {
        "packaging": len(_map_domain_columns(columns, _PACKAGING_ALIASES)),
        "storage_zones": len(_map_domain_columns(columns, _ZONE_ALIASES)),
        "transport": len(_map_domain_columns(columns, _TRANSPORT_ALIASES)),
        "comex": len(_map_domain_columns(columns, _COMEX_ALIASES)),
    }
    name_low = source_name.lower()
    for dom, sig_cols, min_hits in _SIG_DOMAIN_SPECS:
        hits = _count_signature_hits(columns, sig_cols)
        scores[dom] = hits if hits >= min_hits else 0
    for dom, core_aliases, name_tokens in _PHYS_CORE_SIGNATURES:
        if not _map_domain_columns(columns, core_aliases) and not any(t in name_low for t in name_tokens):
            scores[dom] = 0
    for dom, tokens, boost in _DOMAIN_NAME_HINTS:
        if any(t in name_low for t in tokens):
            scores[dom] += boost

    best_domain, best_score = max(scores.items(), key=lambda kv: kv[1])
    return best_domain if best_score >= 2 else None


def _append_domain_frame(
    buckets: dict[DomainName, list[dict[str, object]]],
    hygiene_out: list[TableHygieneSummary],
    unmapped: list[str],
    frame: pd.DataFrame,
    hyg: TableHygieneSummary,
    forced_domain: DomainName | None = None,
) -> None:
    domain = forced_domain or _classify_domain(hyg.source_name, list(frame.columns))
    if domain is None:
        unmapped.append(hyg.source_name)
        hygiene_out.append(hyg)
        return
    updated_hyg = TableHygieneSummary(
        source_name=hyg.source_name,
        domain=domain,
        rows_in=hyg.rows_in,
        rows_kept=hyg.rows_kept,
        rows_dropped_blank=hyg.rows_dropped_blank,
        rows_dropped_total=hyg.rows_dropped_total,
        dropped_columns=hyg.dropped_columns,
        merged_cells_filled=hyg.merged_cells_filled,
        detected_columns=hyg.detected_columns,
    )
    hygiene_out.append(updated_hyg)
    buckets[domain].extend(frame.to_dict(orient="records"))


def _read_source_into_buckets(
    file_path: Path,
    buckets: dict[DomainName, list[dict[str, object]]],
    hygiene_out: list[TableHygieneSummary],
    unmapped: list[str],
    params: Mapping[str, object],
    forced_domain: DomainName | None = None,
) -> None:
    if file_path.suffix.lower() in _EXCEL_SUFFIXES:
        sheets = _load_clean_excel_sheets(file_path, forced_domain=forced_domain)
        if not sheets:
            unmapped.append(file_path.name)
            return
        for _, frame, hyg in sheets:
            _append_domain_frame(buckets, hygiene_out, unmapped, frame, hyg, forced_domain=forced_domain)
        return
    frame, hyg = _load_clean_csv(file_path, params)
    _append_domain_frame(buckets, hygiene_out, unmapped, frame, hyg, forced_domain=forced_domain)


def discover_level0_bundle(
    data_path: str | Path,
    *,
    params: Mapping[str, object] | None = None,
) -> Level0PhysicalBundle:
    """Lee un archivo CSV/XLSX o carpeta completa y clasifica filas en dominios físicos."""
    p_map = params or {}
    root = Path(data_path)
    if not root.exists():
        raise FileNotFoundError(str(root))

    buckets: dict[DomainName, list[dict[str, object]]] = {
        "packaging": [],
        "storage_zones": [],
        "transport": [],
        "comex": [],
        "stock": [],
        "sales": [],
        "receipts": [],
        "cycle_counts": [],
        "space": [],
        "dock": [],
        "cash": [],
    }
    hygiene_out: list[TableHygieneSummary] = []
    unmapped: list[str] = []
    source_files: list[str] = []

    override_pairs: tuple[tuple[str, DomainName], ...] = (
        ("packaging_path", "packaging"),
        ("zones_path", "storage_zones"),
        ("transport_path", "transport"),
        ("comex_path", "comex"),
        ("stock_path", "stock"),
        ("sales_path", "sales"),
        ("receipts_path", "receipts"),
        ("cycle_counts_path", "cycle_counts"),
        ("space_path", "space"),
        ("dock_path", "dock"),
        ("cash_path", "cash"),
    )
    seen_paths: set[Path] = set()
    for param_key, dom in override_pairs:
        raw_p = p_map.get(param_key)
        if raw_p:
            fp = Path(str(raw_p))
            if not fp.is_file():
                raise FileNotFoundError(str(fp))
            seen_paths.add(fp.resolve())
            source_files.append(fp.name)
            _read_source_into_buckets(fp, buckets, hygiene_out, unmapped, p_map, forced_domain=dom)

    files_to_scan = [root] if root.is_file() else sorted(
        f for f in root.iterdir() if f.is_file() and f.suffix.lower() in (".csv", *_EXCEL_SUFFIXES)
    )
    for fp in files_to_scan:
        if fp.resolve() in seen_paths:
            continue
        source_files.append(fp.name)
        _read_source_into_buckets(fp, buckets, hygiene_out, unmapped, p_map)

    if not any(buckets.values()):
        seen_cols = [c for h in hygiene_out for c in h.detected_columns][:12]
        raise ValueError(
            f"no recognizable physical/operational columns found in {root}; "
            f"unmapped={unmapped}, columns_seen={seen_cols}"
        )

    return Level0PhysicalBundle(
        source_files=tuple(source_files),
        hygiene=tuple(hygiene_out),
        packaging_rows=tuple(buckets["packaging"]),
        zone_rows=tuple(buckets["storage_zones"]),
        transport_rows=tuple(buckets["transport"]),
        comex_rows=tuple(buckets["comex"]),
        stock_rows=tuple(buckets["stock"]),
        sales_rows=tuple(buckets["sales"]),
        unmapped_sources=tuple(unmapped),
        receipts_rows=tuple(buckets["receipts"]),
        cycle_count_rows=tuple(buckets["cycle_counts"]),
        space_rows=tuple(buckets["space"]),
        dock_rows=tuple(buckets["dock"]),
        cash_rows=tuple(buckets["cash"]),
    )


# ── Helpers compartidos de validación por fila ────────────────────────────────


def _exact_pos_int(dec: Decimal | None) -> int | None:
    if dec is None or dec <= _ZERO:
        return None
    if dec != dec.to_integral_value():
        return None
    return int(dec)


def _cell_str(row: Mapping[str, object], col_map: Mapping[str, str], field: str) -> str | None:
    col = col_map.get(field)
    if col is None:
        return None
    raw = row.get(col)
    if _is_missing_cell(raw):
        return None
    text = str(raw).strip()
    return None if is_placeholder_garbage(text) else text


def _record_issue(
    issues: list[IntakeRowIssue],
    source: str,
    domain: DomainName,
    row_idx: int,
    entity_id: str,
    severity: IssueSeverity,
    code: str,
    missing_columns: tuple[str, ...] = (),
    detail: str = "",
) -> None:
    issues.append(
        IntakeRowIssue(
            source=source,
            domain=domain,
            row_index=row_idx,
            entity_id=entity_id,
            severity=severity,
            code=code,
            missing_columns=missing_columns,
            detail=detail,
        )
    )


# ── Objeto 1: PackagingSpec parser Nivel 0 ────────────────────────────────────


def _read_pack_dims(
    row: Mapping[str, object],
    col_map: Mapping[str, str],
    fields: tuple[str, str, str],
    errors: list[tuple[str, str]],
    *,
    decimal_sep: Literal[".", ","] | None = None,
) -> DimensionsMm | None:
    vals: list[Decimal] = []
    for fname in fields:
        col = col_map.get(fname)
        if col is None:
            return None
        val, err = parse_length_to_mm(row.get(col), col, default_unit="mm", decimal_sep=decimal_sep)
        if err is not None:
            errors.append((fname, err))
            return None
        if val is None:
            return None
        if val <= _ZERO:
            errors.append((fname, "NON_POSITIVE_MEASURE"))
            return None
        vals.append(val)
    return DimensionsMm(vals[0], vals[1], vals[2])


def _read_weight_field(
    row: Mapping[str, object],
    col_map: Mapping[str, str],
    field: str,
    errors: list[tuple[str, str]],
    *,
    decimal_sep: Literal[".", ","] | None = None,
) -> Decimal | None:
    col = col_map.get(field)
    if col is None:
        return None
    val, err = parse_weight_to_kg(row.get(col), col, default_unit="kg", decimal_sep=decimal_sep)
    if err is not None:
        errors.append((field, err))
        return None
    return val


def _read_optional_length(
    row: Mapping[str, object],
    col_map: Mapping[str, str],
    field: str,
    errors: list[tuple[str, str]],
    *,
    decimal_sep: Literal[".", ","] | None = None,
) -> Decimal | None:
    if field not in col_map:
        return None
    val, err = parse_length_to_mm(row.get(col_map[field]), col_map[field], default_unit="mm", decimal_sep=decimal_sep)
    if err:
        errors.append((field, err))
        return None
    return val


def _safe_pack_construct(
    factory: Any,
    field: str,
    errors: list[tuple[str, str]],
    /,
    **kwargs: Any,
) -> Any:
    try:
        return factory(**kwargs)
    except (ValueError, TypeError) as exc:
        msg = str(exc)
        if "debe ser > 0" in msg:
            code = "NON_POSITIVE_MEASURE"
        elif "debe ser >= 0" in msg:
            code = "NEGATIVE_MEASURE"
        else:
            code = "INVALID_PACKAGING_MASTER"
        errors.append((field, code))
        return None


def _parse_unit_flags_and_hazmat(
    row: Mapping[str, object],
    col_map: Mapping[str, str],
    errors: list[tuple[str, str]],
) -> tuple[ThermalClass | None, str | None, bool, bool, bool]:
    t_cls_raw = row.get(col_map["thermal_class"]) if "thermal_class" in col_map else None
    t_cls, t_err = parse_thermal_class_strict(t_cls_raw)
    if t_err:
        errors.append(("thermal_class", t_err))
        return None, None, False, False, False
    hm_raw = _cell_str(row, col_map, "hazmat_class")
    if hm_raw is not None:
        try:
            hm_raw = normalize_hazmat_class(hm_raw)
        except ValueError:
            errors.append(("hazmat_class", "INVALID_HAZMAT_CLASS"))
            return None, None, False, False, False
    food_b, _ = parse_bool_flag(row.get(col_map["is_food_grade"])) if "is_food_grade" in col_map else (False, None)
    abs_b, _ = parse_bool_flag(row.get(col_map["absorbs_odors"])) if "absorbs_odors" in col_map else (False, None)
    emit_b, _ = parse_bool_flag(row.get(col_map["emits_strong_odors"])) if "emits_strong_odors" in col_map else (False, None)
    return t_cls, hm_raw, bool(food_b), bool(abs_b), bool(emit_b)


def _parse_pack_unit_and_inner(
    row: Mapping[str, object],
    col_map: Mapping[str, str],
    sku_id: str,
    row_idx: int,
    source_name: str,
    issues: list[IntakeRowIssue],
    errors: list[tuple[str, str]],
    *,
    decimal_sep: Literal[".", ","] | None = None,
) -> tuple[UnitSpec | None, InnerPackSpec | None]:
    unit_gross = _read_weight_field(row, col_map, "unit_gross_weight_kg", errors, decimal_sep=decimal_sep)
    unit_net = _read_weight_field(row, col_map, "unit_net_weight_kg", errors, decimal_sep=decimal_sep)
    if unit_gross is None:
        if "unit_gross_weight_kg" not in {f for f, _ in errors}:
            _record_issue(issues, source_name, "packaging", row_idx, sku_id, "DEGRADED", "MISSING_REQUIRED_COLUMNS", ("unit_gross_weight_kg",))
        return None, None
    if unit_net is None and "unit_net_weight_kg" not in {f for f, _ in errors}:
        unit_net = unit_gross
        _record_issue(
            issues, source_name, "packaging", row_idx, sku_id, "DEGRADED", "MISSING_UNIT_NET_WEIGHT",
            ("unit_net_weight_kg",), f"{sku_id}: sin peso neto unitario; asumido neto=bruto (tara unitaria=0).",
        )
    if unit_net is None or errors:
        return None, None

    t_cls, hm_raw, food_b, abs_b, emit_b = _parse_unit_flags_and_hazmat(row, col_map, errors)
    unit_dims = _read_pack_dims(row, col_map, ("unit_length", "unit_width", "unit_height"), errors, decimal_sep=decimal_sep)
    if errors:
        return None, None

    unit_spec = _safe_pack_construct(
        UnitSpec,
        "unit_gross_weight_kg",
        errors,
        net_weight_kg=unit_net,
        gross_weight_kg=unit_gross,
        dims_mm=unit_dims,
        thermal_class=(t_cls or ThermalClass.DRY).value,
        hazmat_class=hm_raw,
        is_food_grade=food_b,
        absorbs_odors=abs_b,
        emits_strong_odors=emit_b,
    )
    if unit_spec is None:
        return None, None

    inner_spec: InnerPackSpec | None = None
    if "units_per_inner" in col_map:
        upi_dec, u_err = parse_strict_decimal(row.get(col_map["units_per_inner"]), decimal_sep=decimal_sep)
        if u_err:
            errors.append(("units_per_inner", u_err))
            return None, None
        upi = _exact_pos_int(upi_dec)
        if upi_dec is not None and upi is None:
            errors.append(("units_per_inner", "NON_INTEGER_PACK_COUNT"))
            return None, None
        if upi is not None:
            in_tare = _read_weight_field(row, col_map, "inner_tare_kg", errors, decimal_sep=decimal_sep)
            inner_spec = _safe_pack_construct(
                InnerPackSpec,
                "inner_tare_kg",
                errors,
                units_per_inner=upi,
                tare_weight_kg=in_tare if in_tare is not None else _ZERO,
            )
            if inner_spec is None:
                return None, None
    return unit_spec, inner_spec


def _parse_pack_case_and_pallet(
    row: Mapping[str, object],
    col_map: Mapping[str, str],
    sku_id: str,
    row_idx: int,
    source_name: str,
    issues: list[IntakeRowIssue],
    errors: list[tuple[str, str]],
    *,
    decimal_sep: Literal[".", ","] | None = None,
) -> tuple[MasterCaseSpec | None, PalletPattern | None, Decimal | None]:
    upc_dec, upc_err = parse_strict_decimal(row.get(col_map["units_per_case"]), decimal_sep=decimal_sep) if "units_per_case" in col_map else (None, None)
    if upc_err:
        errors.append(("units_per_case", upc_err))
    upc = _exact_pos_int(upc_dec)
    if upc_dec is not None and upc is None:
        errors.append(("units_per_case", "NON_INTEGER_PACK_COUNT"))

    case_dims = _read_pack_dims(row, col_map, ("case_length", "case_width", "case_height"), errors, decimal_sep=decimal_sep)
    miss_cols = [c for c in ("units_per_case", "case_length", "case_width", "case_height") if c not in col_map or _is_missing_cell(row.get(col_map[c]))]
    if errors:
        return None, None, None
    if upc is None or case_dims is None:
        _record_issue(
            issues, source_name, "packaging", row_idx, sku_id, "DEGRADED", "MISSING_REQUIRED_COLUMNS",
            tuple(miss_cols or ("master_case",)),
        )
        return None, None, None

    c_tare = _read_weight_field(row, col_map, "case_tare_kg", errors, decimal_sep=decimal_sep)
    c_decl = _read_weight_field(row, col_map, "declared_case_gross_kg", errors, decimal_sep=decimal_sep)
    top_load = _read_weight_field(row, col_map, "max_top_load_kg", errors, decimal_sep=decimal_sep)
    stack_b, _ = parse_bool_flag(row.get(col_map["stackable"])) if "stackable" in col_map else (True, None)
    max_layers_d, _ = parse_strict_decimal(row.get(col_map["max_stack_layers"]), decimal_sep=decimal_sep) if "max_stack_layers" in col_map else (None, None)
    if errors:
        return None, None, None

    case_spec = _safe_pack_construct(
        MasterCaseSpec,
        "units_per_case",
        errors,
        units_per_case=upc,
        dims_mm=case_dims,
        tare_weight_kg=c_tare if c_tare is not None else _ZERO,
        stackable=True if stack_b is None else stack_b,
        max_stack_layers=_exact_pos_int(max_layers_d),
        max_top_load_kg=top_load,
        declared_gross_weight_kg=c_decl,
    )
    if case_spec is None:
        return None, None, None

    pallet_spec, clear_h = _parse_pallet_pattern_part(
        row, col_map, sku_id, row_idx, source_name, issues, errors, decimal_sep=decimal_sep,
    )
    return case_spec, pallet_spec, clear_h


def _parse_pallet_pattern_part(
    row: Mapping[str, object],
    col_map: Mapping[str, str],
    sku_id: str,
    row_idx: int,
    source_name: str,
    issues: list[IntakeRowIssue],
    errors: list[tuple[str, str]],
    *,
    decimal_sep: Literal[".", ","] | None = None,
) -> tuple[PalletPattern | None, Decimal | None]:
    clear_h = _read_optional_length(row, col_map, "clear_height_mm", errors, decimal_sep=decimal_sep)
    if errors:
        return None, None

    ti_raw = row.get(col_map["ti"]) if "ti" in col_map else None
    hi_raw = row.get(col_map["hi"]) if "hi" in col_map else None
    ti_d, ti_err = parse_strict_decimal(ti_raw, decimal_sep=decimal_sep)
    hi_d, hi_err = parse_strict_decimal(hi_raw, decimal_sep=decimal_sep)
    if ti_err:
        errors.append(("ti", ti_err))
    if hi_err:
        errors.append(("hi", hi_err))
    if errors:
        return None, None

    ti_i, hi_i = _exact_pos_int(ti_d), _exact_pos_int(hi_d)
    if ti_d is not None and ti_i is None:
        errors.append(("ti", "NON_INTEGER_PACK_COUNT"))
    if hi_d is not None and hi_i is None:
        errors.append(("hi", "NON_INTEGER_PACK_COUNT"))
    if errors:
        return None, None

    if ti_i is None or hi_i is None:
        miss_t = tuple(c for c, v in (("ti", ti_i), ("hi", hi_i)) if v is None)
        _record_issue(
            issues, source_name, "packaging", row_idx, sku_id, "DEGRADED", "MISSING_PALLET_PATTERN",
            miss_t, f"{sku_id}: sin Ti/Hi completo; palletizado queda en None.",
        )
        return None, clear_h

    ptype = (_cell_str(row, col_map, "pallet_type") or "GMA").upper()
    base_dims = PALLET_EUR_MM if "EUR" in ptype else PALLET_GMA_MM
    p_tare = _read_weight_field(row, col_map, "pallet_tare_kg", errors, decimal_sep=decimal_sep)
    deck_dyn = _read_weight_field(row, col_map, "deck_max_dynamic_kg", errors, decimal_sep=decimal_sep)
    max_ph = _read_optional_length(row, col_map, "max_pallet_height_mm", errors, decimal_sep=decimal_sep)
    ovh = _read_optional_length(row, col_map, "max_overhang_mm", errors, decimal_sep=decimal_sep)
    if errors:
        return None, None

    pallet_spec = _safe_pack_construct(
        PalletPattern,
        "ti",
        errors,
        cases_per_layer_ti=ti_i,
        layers_per_pallet_hi=hi_i,
        pallet_base_dims_mm=base_dims,
        pallet_tare_kg=p_tare if p_tare is not None else Decimal("22"),
        max_pallet_height_mm=max_ph if max_ph is not None else Decimal("1800"),
        max_overhang_mm=ovh if ovh is not None else _ZERO,
        deck_max_dynamic_kg=deck_dyn,
    )
    if pallet_spec is None:
        return None, None
    return pallet_spec, clear_h


def _accumulate_pack_row_quantities(
    row: Mapping[str, object],
    col_map: Mapping[str, str],
    sku_id: str,
    lot_qtys: dict[str, list[Decimal]],
    order_qtys: dict[str, Decimal],
    *,
    decimal_sep: Literal[".", ","] | None = None,
) -> None:
    if "lot_qty" in col_map:
        lq, l_err = parse_strict_decimal(row.get(col_map["lot_qty"]), decimal_sep=decimal_sep)
        if l_err is None and lq is not None and lq > _ZERO:
            lot_qtys.setdefault(sku_id, []).append(lq)
    if "order_qty" in col_map:
        oq, o_err = parse_strict_decimal(row.get(col_map["order_qty"]), decimal_sep=decimal_sep)
        if o_err is None and oq is not None and oq > _ZERO:
            order_qtys[sku_id] = decimal_ctx().add(order_qtys.get(sku_id, _ZERO), oq)


def parse_packaging_rows(
    rows: Sequence[Mapping[str, object]],
    *,
    source_name: str = "packaging",
    params: Mapping[str, object] | None = None,
) -> PackagingIntakeResult:
    """Construye ``PackagingSpec`` por SKU y ejecuta compuerta física Nivel 0."""
    specs: dict[str, PackagingSpec] = {}
    faults: list[PackagingFaultRecord] = []
    lot_qtys: dict[str, list[Decimal]] = {}
    order_qtys: dict[str, Decimal] = {}
    zone_profiles: dict[str, tuple[str, str, str | None]] = {}
    issues: list[IntakeRowIssue] = []
    if not rows:
        return PackagingIntakeResult(specs, (), {}, {}, {}, ())

    decimal_sep = _resolve_decimal_sep(params)
    col_map = _map_domain_columns(_collect_headers(rows), _PACKAGING_ALIASES, params)
    for row_idx, row in enumerate(rows):
        sku_id = _cell_str(row, col_map, "sku_id")
        if sku_id is None:
            _record_issue(issues, source_name, "packaging", row_idx, f"ROW-{row_idx}", "DEGRADED", "MISSING_REQUIRED_COLUMNS", ("sku_id",))
            continue

        _accumulate_pack_row_quantities(row, col_map, sku_id, lot_qtys, order_qtys, decimal_sep=decimal_sep)
        if sku_id in specs:
            continue

        errors: list[tuple[str, str]] = []
        unit_spec, inner_spec = _parse_pack_unit_and_inner(
            row, col_map, sku_id, row_idx, source_name, issues, errors, decimal_sep=decimal_sep,
        )
        case_spec, pallet_spec, clear_h = (
            _parse_pack_case_and_pallet(
                row, col_map, sku_id, row_idx, source_name, issues, errors, decimal_sep=decimal_sep,
            )
            if not errors
            else (None, None, None)
        )
        if errors:
            for fld, code in errors:
                fault = PhysicalFault(code, fld, f"{sku_id}: valor inválido o ambiguo en '{fld}' ({code})")
                faults.append(PackagingFaultRecord(sku_id, fault))
                _record_issue(issues, source_name, "packaging", row_idx, sku_id, "FAULT", code, (fld,), fault.message)
            continue
        if unit_spec is None or case_spec is None:
            continue

        try:
            spec = PackagingSpec(sku_id=sku_id, unit=unit_spec, inner=inner_spec, master_case=case_spec, pallet=pallet_spec)
            phys_faults = validate_packaging_master(spec, clear_height_mm=clear_h)
        except (ValueError, TypeError) as exc:
            fault = PhysicalFault("INVALID_PACKAGING_MASTER", "packaging", str(exc))
            faults.append(PackagingFaultRecord(sku_id, fault))
            _record_issue(issues, source_name, "packaging", row_idx, sku_id, "FAULT", "INVALID_PACKAGING_MASTER", detail=str(exc))
            continue

        specs[sku_id] = spec
        for pf in phys_faults:
            faults.append(PackagingFaultRecord(sku_id, pf))
            _record_issue(issues, source_name, "packaging", row_idx, sku_id, "FAULT", pf.code, (pf.field,), pf.message)

        h_parsed = parse_hold_status_strict(row.get(col_map["hold_status"]))[0] if "hold_status" in col_map else None
        zone_profiles[sku_id] = (unit_spec.thermal_class, h_parsed or "RELEASED", unit_spec.hazmat_class)

    return PackagingIntakeResult(
        specs=specs,
        faults=tuple(faults),
        lot_qtys_by_sku={k: tuple(v) for k, v in lot_qtys.items()},
        order_qtys_by_sku=order_qtys,
        sku_zone_profiles=zone_profiles,
        row_issues=tuple(issues),
    )


# ── Objeto 2: StorageZone / SlotPool parser Nivel 0 ───────────────────────────


def _parse_hazmat_csv_list(raw: object) -> tuple[tuple[str, ...], str | None]:
    if _is_missing_cell(raw):
        return (), None
    text = str(raw).strip()
    if is_placeholder_garbage(text):
        return (), "PLACEHOLDER_VALUE"
    out: list[str] = []
    for tok in re.split(r"[,;/|]+", text):
        clean = tok.strip()
        if not clean:
            continue
        try:
            out.append(normalize_hazmat_class(clean))
        except ValueError:
            return (), "INVALID_HAZMAT_CLASS"
    return tuple(out), None


def _resolve_slot_envelope_m3(
    row: Mapping[str, object],
    col_map: Mapping[str, str],
    row_idx: int,
    zone_id: str,
    source_name: str,
    issues: list[IntakeRowIssue],
    *,
    decimal_sep: Literal[".", ","] | None = None,
) -> tuple[Decimal | None, Decimal | None]:
    ctx = decimal_ctx()
    clear_h = None
    if "clear_slot_height_mm" in col_map:
        clear_h, c_err = parse_length_to_mm(
            row.get(col_map["clear_slot_height_mm"]), col_map["clear_slot_height_mm"], default_unit="mm", decimal_sep=decimal_sep,
        )
        if c_err or (clear_h is not None and clear_h <= _ZERO):
            _record_issue(issues, source_name, "storage_zones", row_idx, zone_id, "FAULT", c_err or "NON_POSITIVE_MEASURE", ("clear_slot_height_mm",))
            return None, None

    if "slot_envelope_m3" in col_map:
        sv, s_err = parse_volume_to_m3(
            row.get(col_map["slot_envelope_m3"]), col_map["slot_envelope_m3"], default_unit="m3", decimal_sep=decimal_sep,
        )
        if s_err or (sv is not None and sv <= _ZERO):
            _record_issue(issues, source_name, "storage_zones", row_idx, zone_id, "FAULT", s_err or "NON_POSITIVE_MEASURE", ("slot_envelope_m3",))
            return None, None
        if sv is not None:
            return sv, clear_h

    if "slot_length_mm" in col_map and "slot_width_mm" in col_map and clear_h is not None:
        sl, sl_err = parse_length_to_mm(row.get(col_map["slot_length_mm"]), col_map["slot_length_mm"], default_unit="mm", decimal_sep=decimal_sep)
        sw, sw_err = parse_length_to_mm(row.get(col_map["slot_width_mm"]), col_map["slot_width_mm"], default_unit="mm", decimal_sep=decimal_sep)
        if sl and sw and sl > _ZERO and sw > _ZERO and not sl_err and not sw_err:
            return DimensionsMm(sl, sw, clear_h).volume_m3, clear_h

    if clear_h is not None:
        env = ctx.multiply(Decimal("1.2"), ctx.divide(clear_h, Decimal("1000")))
        _record_issue(
            issues, source_name, "storage_zones", row_idx, zone_id, "DEGRADED", "ASSUMED_GMA_SLOT_FOOTPRINT",
            ("slot_envelope_m3",), f"{zone_id}: slot_envelope_m3 derivado con base GMA 1200x1000 mm.",
        )
        return env, clear_h

    _record_issue(issues, source_name, "storage_zones", row_idx, zone_id, "DEGRADED", "MISSING_REQUIRED_COLUMNS", ("slot_envelope_m3",))
    return None, None


def _build_zone_entry(
    row: Mapping[str, object],
    col_map: Mapping[str, str],
    row_idx: int,
    source_name: str,
    issues: list[IntakeRowIssue],
    *,
    decimal_sep: Literal[".", ","] | None = None,
) -> StorageZone | None:
    loc_id = _cell_str(row, col_map, "location_id") or "WH-1"
    zone_id = _cell_str(row, col_map, "zone_id")
    t_cls, t_err = parse_thermal_class_strict(row.get(col_map["thermal_class"])) if "thermal_class" in col_map else (None, None)
    hold_s, h_err = parse_hold_status_strict(row.get(col_map["hold_status"])) if "hold_status" in col_map else ("RELEASED", None)
    tot_pos_d, tot_err = parse_strict_decimal(row.get(col_map["total_pallet_positions"]), decimal_sep=decimal_sep) if "total_pallet_positions" in col_map else (None, None)
    used_pos_d, used_err = parse_strict_decimal(row.get(col_map["used_pallet_positions"]), decimal_sep=decimal_sep) if "used_pallet_positions" in col_map else (None, None)

    eid = zone_id or f"ROW-{row_idx}"
    if t_err or h_err or tot_err or used_err:
        code = t_err or h_err or tot_err or used_err or "MALFORMED_ZONE_ROW"
        _record_issue(issues, source_name, "storage_zones", row_idx, eid, "FAULT", code)
        return None
    if zone_id is None or t_cls is None or tot_pos_d is None or used_pos_d is None:
        miss = tuple(k for k, v in (("zone_id", zone_id), ("thermal_class", t_cls), ("total_pallet_positions", tot_pos_d), ("used_pallet_positions", used_pos_d)) if v is None)
        _record_issue(issues, source_name, "storage_zones", row_idx, eid, "DEGRADED", "MISSING_REQUIRED_COLUMNS", miss)
        return None

    slot_m3, clear_h = _resolve_slot_envelope_m3(row, col_map, row_idx, zone_id, source_name, issues, decimal_sep=decimal_sep)
    if slot_m3 is None:
        return None

    allowed_hm, hm_err1 = _parse_hazmat_csv_list(row.get(col_map["allowed_hazmat_classes"])) if "allowed_hazmat_classes" in col_map else ((), None)
    existing_hm, hm_err2 = _parse_hazmat_csv_list(row.get(col_map["existing_hazmat_classes"])) if "existing_hazmat_classes" in col_map else ((), None)
    hm_only_b, _ = parse_bool_flag(row.get(col_map["hazmat_only"])) if "hazmat_only" in col_map else (False, None)
    if hm_err1 or hm_err2:
        _record_issue(issues, source_name, "storage_zones", row_idx, zone_id, "FAULT", hm_err1 or hm_err2 or "INVALID_HAZMAT_CLASS")
        return None

    errs: list[tuple[str, str]] = []
    slot_w = _read_weight_field(row, col_map, "slot_max_weight_kg", errs, decimal_sep=decimal_sep)
    bay_w = _read_weight_field(row, col_map, "bay_max_weight_kg", errs, decimal_sep=decimal_sep)
    if errs:
        _record_issue(issues, source_name, "storage_zones", row_idx, zone_id, "FAULT", errs[0][1], (errs[0][0],))
        return None

    levels_d, _ = parse_strict_decimal(row.get(col_map["levels"]), decimal_sep=decimal_sep) if "levels" in col_map else (None, None)
    g_tot_d, _ = parse_strict_decimal(row.get(col_map["ground_positions_total"]), decimal_sep=decimal_sep) if "ground_positions_total" in col_map else (None, None)
    g_used_d, _ = parse_strict_decimal(row.get(col_map["ground_positions_used"]), decimal_sep=decimal_sep) if "ground_positions_used" in col_map else (None, None)
    ov_pal_d, _ = parse_strict_decimal(row.get(col_map["overflow_3pl_cost_pallet_day"]), decimal_sep=decimal_sep) if "overflow_3pl_cost_pallet_day" in col_map else (None, None)
    ov_m3_d, _ = parse_strict_decimal(row.get(col_map["overflow_3pl_cost_m3_day"]), decimal_sep=decimal_sep) if "overflow_3pl_cost_m3_day" in col_map else (None, None)
    hm_g_b, _ = parse_bool_flag(row.get(col_map["hazmat_ground_only"])) if "hazmat_ground_only" in col_map else (True, None)

    pool_id = _cell_str(row, col_map, "pool_id") or f"{zone_id}-POOL-1"
    compat = ZoneCompatibilityKey(
        thermal_class=t_cls,
        hold_status=hold_s or "RELEASED",
        hazmat_only=bool(hm_only_b) or bool(allowed_hm) or bool(existing_hm),
        allowed_hazmat_classes=frozenset(allowed_hm),
    )
    try:
        pool = SlotPool(
            pool_id=pool_id,
            compatibility=compat,
            total_pallet_positions=int(tot_pos_d),
            used_pallet_positions=int(used_pos_d),
            slot_envelope_m3=slot_m3,
            slot_max_weight_kg=slot_w,
            bay_max_weight_kg=bay_w,
            levels=_exact_pos_int(levels_d) or 1,
            clear_slot_height_mm=clear_h,
            hazmat_ground_only=True if hm_g_b is None else hm_g_b,
            ground_positions_total=None if g_tot_d is None else int(g_tot_d),
            ground_positions_used=0 if g_used_d is None else int(g_used_d),
        )
        return StorageZone(
            location_id=loc_id,
            zone_id=zone_id,
            compatibility=compat,
            pools=(pool,),
            existing_hazmat_classes=existing_hm,
            overflow_3pl_cost_pallet_day_e6=None if ov_pal_d is None else decimal_to_e6(ov_pal_d),
            overflow_3pl_cost_m3_day_e6=None if ov_m3_d is None else decimal_to_e6(ov_m3_d),
        )
    except (ValueError, TypeError) as exc:
        _record_issue(issues, source_name, "storage_zones", row_idx, zone_id, "FAULT", "INVALID_STORAGE_ZONE", detail=str(exc))
        return None


def parse_storage_zone_rows(
    rows: Sequence[Mapping[str, object]],
    *,
    source_name: str = "storage_zones",
    params: Mapping[str, object] | None = None,
) -> StorageZoneIntakeResult:
    """Construye zonas físicas ortogonales ``StorageZone`` agrupando sus ``SlotPool``."""
    issues: list[IntakeRowIssue] = []
    if not rows:
        return StorageZoneIntakeResult((), ())

    decimal_sep = _resolve_decimal_sep(params)
    col_map = _map_domain_columns(_collect_headers(rows), _ZONE_ALIASES, params)
    grouped: dict[tuple[str, str], list[StorageZone]] = {}
    for idx, row in enumerate(rows):
        zone = _build_zone_entry(row, col_map, idx, source_name, issues, decimal_sep=decimal_sep)
        if zone is not None:
            grouped.setdefault((zone.location_id, zone.zone_id), []).append(zone)

    merged: list[StorageZone] = []
    for (loc_id, zid), items in sorted(grouped.items()):
        head = items[0]
        pools = tuple(p for z in items for p in z.pools if p.compatibility == head.compatibility)
        if len(pools) != sum(len(z.pools) for z in items):
            _record_issue(
                issues, source_name, "storage_zones", 0, zid, "FAULT", "ZONE_COMPATIBILITY_CONFLICT",
                detail=f"{zid} mezcla compatibilidades incompatibles dentro del mismo zone_id.",
            )
            continue
        existing = tuple(dict.fromkeys(hm for z in items for hm in z.existing_hazmat_classes))
        ov_pal = next((z.overflow_3pl_cost_pallet_day_e6 for z in items if z.overflow_3pl_cost_pallet_day_e6 is not None), None)
        ov_m3 = next((z.overflow_3pl_cost_m3_day_e6 for z in items if z.overflow_3pl_cost_m3_day_e6 is not None), None)
        merged.append(
            StorageZone(
                location_id=loc_id,
                zone_id=zid,
                compatibility=head.compatibility,
                pools=pools,
                existing_hazmat_classes=existing,
                overflow_3pl_cost_pallet_day_e6=ov_pal,
                overflow_3pl_cost_m3_day_e6=ov_m3,
            )
        )
    return StorageZoneIntakeResult(tuple(merged), tuple(issues))


# ── Objeto 3: TransportEquipment parser Nivel 0 ───────────────────────────────


def _build_equipment_spec(raw_type: str, load_id: str, road_jurisdiction: str | None) -> TransportEquipment:
    clean = re.sub(r"[\s'\-]+", "_", raw_type.strip().lower()).strip("_")
    if "parcel" in clean or "courier" in clean or "paquete" in clean:
        return parcel_courier(equipment_id=f"PARCEL-{load_id}")
    if "reefer" in clean or "40rf" in clean or "rf" == clean:
        return container_40hc_reefer(equipment_id=f"CONT-40RF-{load_id}")
    if "40hc" in clean or "40_hc" in clean or "40hq" in clean or "high_cube" in clean:
        return container_40hc(equipment_id=f"CONT-40HC-{load_id}")
    if "40" in clean:
        return container_40ft(equipment_id=f"CONT-40FT-{load_id}")
    if "20" in clean:
        return container_20ft(equipment_id=f"CONT-20FT-{load_id}")
    if "truck" in clean or "camion" in clean or "rampla" in clean or "ftl" in clean:
        return truck_from_jurisdiction(road_jurisdiction or "cl", equipment_id=f"TRUCK-{load_id}")
    raise ValueError(f"equipment_type no reconocido: {raw_type!r}")


def _norm_upper_str(raw: object, _col: str, _opts: tuple[Any, ...]) -> tuple[str | None, str | None]:
    text = str(raw).strip()
    return (None, None) if is_placeholder_garbage(text) else (text.upper(), None)


def _norm_lower_str(raw: object, _col: str, _opts: tuple[Any, ...]) -> tuple[str | None, str | None]:
    text = str(raw).strip()
    return (None, None) if is_placeholder_garbage(text) else (text.lower(), None)


def _norm_eq_str(raw: object, _col: str, _opts: tuple[Any, ...]) -> tuple[str | None, str | None]:
    text = str(raw).strip()
    if is_placeholder_garbage(text):
        return None, None
    return re.sub(r"[\s'\-]+", "_", text.lower()).strip("_"), None


def _norm_mode_str(raw: object, _col: str, _opts: tuple[Any, ...]) -> tuple[FreightMode | None, str | None]:
    text = str(raw).strip()
    return (None, None) if is_placeholder_garbage(text) else (_normalize_freight_mode(text), None)


def _norm_brackets_str(raw: object, _col: str, _opts: tuple[Any, ...]) -> tuple[str | None, str | None]:
    text = str(raw).strip()
    return (None, None) if is_placeholder_garbage(text) else (re.sub(r"\s+", "", text), None)


def _norm_decimal_val(raw: object, _col: str, opts: tuple[Any, ...]) -> tuple[Decimal | None, str | None]:
    return parse_strict_decimal(raw, decimal_sep=opts[0])


def _norm_weight_val(raw: object, col: str, opts: tuple[Any, ...]) -> tuple[Decimal | None, str | None]:
    return parse_weight_to_kg(raw, col, default_unit="kg", decimal_sep=opts[0])


def _norm_bool_val(raw: object, _col: str, _opts: tuple[Any, ...]) -> tuple[bool | None, str | None]:
    return parse_bool_flag(raw)


def _norm_date_val(raw: object, _col: str, opts: tuple[Any, ...]) -> tuple[date | None, str | None]:
    return parse_date_flexible(raw, date_format=opts[1], zero_sentinel_missing=opts[2])


_GROUP_NORMALIZERS: dict[str, Any] = {
    "upper": _norm_upper_str,
    "lower": _norm_lower_str,
    "eq": _norm_eq_str,
    "mode": _norm_mode_str,
    "brackets": _norm_brackets_str,
    "decimal": _norm_decimal_val,
    "weight": _norm_weight_val,
    "bool": _norm_bool_val,
    "date": _norm_date_val,
}

_TRANSPORT_GROUP_FIELDS: dict[str, str] = {
    "equipment_type": "eq",
    "road_jurisdiction": "lower",
    "weight_breaks": "brackets",
    "tractor_chassis_tare_kg": "weight",
    "lane_distance_km": "decimal",
    "equipment_trip_cost": "decimal",
}

_COMEX_GROUP_FIELDS: dict[str, str] = {
    "mode": "mode",
    "incoterm": "upper",
    "currency": "upper",
    "reporting_currency": "upper",
    "fx_quote_currency": "upper",
    "local_charges_currency": "upper",
    "broker_fee_currency": "upper",
    "port_currency": "upper",
    "international_freight": "decimal",
    "international_insurance": "decimal",
    "origin_precarriage": "decimal",
    "post_import_inland": "decimal",
    "post_import_duties": "decimal",
    "destination_local_charges": "decimal",
    "broker_fee": "decimal",
    "customs_fx_rate": "decimal",
    "spot_fx_rate": "decimal",
    "clearance_week": "decimal",
    "uninsured": "bool",
    "eta_date": "date",
    "discharge_date": "date",
    "gate_out_date": "date",
    "empty_return_date": "date",
    "equipment_count": "decimal",
    "demurrage_brackets": "brackets",
    "demurrage_daily_rate": "decimal",
    "detention_brackets": "brackets",
    "detention_daily_rate": "decimal",
    "free_days_demurrage": "decimal",
    "free_days_detention": "decimal",
    "combined_dd": "bool",
    "is_reefer": "bool",
    "reefer_plugin_free_days": "decimal",
    "reefer_plugin_daily_rate": "decimal",
    "is_hazmat_direct_discharge": "bool",
}


def _scan_group_field(
    items: Sequence[tuple[int, Mapping[str, object]]],
    col_name: str,
    norm_fn: Any,
    opts: tuple[Any, ...],
) -> tuple[Any, tuple[int, str] | None, bool]:
    distinct: list[Any] = []
    first_err: tuple[int, str] | None = None
    for row_idx, row in items:
        raw = row.get(col_name)
        if _is_missing_cell(raw):
            continue
        val, err = norm_fn(raw, col_name, opts)
        if err is not None:
            if first_err is None:
                first_err = (row_idx, err)
            continue
        if val is not None and val not in distinct:
            distinct.append(val)
    if len(distinct) > 1:
        return None, first_err, True
    return (distinct[0] if distinct else None), first_err, False


def _collect_group_header_values(
    items: Sequence[tuple[int, Mapping[str, object]]],
    col_map: Mapping[str, str],
    field_specs: Mapping[str, str],
    *,
    decimal_sep: Literal[".", ","] | None = None,
    date_format: str | None = None,
    zero_sentinel_missing: bool = False,
) -> tuple[dict[str, Any], dict[str, tuple[int, str]], list[str]]:
    values: dict[str, Any] = {}
    parse_errors: dict[str, tuple[int, str]] = {}
    conflicts: list[str] = []
    opts = (decimal_sep, date_format, zero_sentinel_missing)
    for fld, kind in field_specs.items():
        if fld not in col_map:
            values[fld] = None
            continue
        val, err, is_conflict = _scan_group_field(items, col_map[fld], _GROUP_NORMALIZERS[kind], opts)
        if err is not None:
            parse_errors[fld] = err
        if is_conflict:
            conflicts.append(fld)
        values[fld] = val
    return values, parse_errors, conflicts


def _parse_weight_breaks_expr(
    raw: object,
    *,
    decimal_sep: Literal[".", ","] | None = None,
) -> tuple[WeightBreakTier, ...]:
    if _is_missing_cell(raw):
        return ()
    tiers: list[WeightBreakTier] = []
    for seg in str(raw).split(";"):
        clean = seg.strip()
        if not clean:
            continue
        parts = [p.strip() for p in clean.split(":")]
        if len(parts) not in (2, 3):
            raise ValueError(f"tramo weight_breaks inválido: {clean!r}")
        min_w, err0 = parse_strict_decimal(parts[0], decimal_sep=decimal_sep)
        rate_d, err1 = parse_strict_decimal(parts[1], decimal_sep=decimal_sep)
        if err0 or err1 or min_w is None or rate_d is None:
            raise ValueError(f"tramo weight_breaks inválido: {clean!r}")
        min_c = 0
        if len(parts) == 3 and parts[2]:
            min_cd, err2 = parse_strict_decimal(parts[2], decimal_sep=decimal_sep)
            if err2 or min_cd is None:
                raise ValueError(f"tramo weight_breaks inválido: {clean!r}")
            min_c = decimal_to_e6(min_cd)
        tiers.append(WeightBreakTier(min_weight_kg=min_w, rate_per_kg_e6=decimal_to_e6(rate_d), min_charge_e6=min_c))
    return tuple(tiers)


def _safe_build_cargo_line(
    source_name: str,
    row_idx: int,
    sku_id: str,
    issues: list[IntakeRowIssue],
    /,
    **kwargs: Any,
) -> CargoLine | None:
    try:
        return CargoLine(**kwargs)
    except (ValueError, TypeError) as exc:
        msg = str(exc)
        if "Hazmat" in msg:
            code = "INVALID_HAZMAT_CLASS"
        elif "debe ser > 0" in msg:
            code = "NON_POSITIVE_MEASURE"
        elif "debe ser >= 0" in msg:
            code = "NEGATIVE_MEASURE"
        else:
            code = "INVALID_CARGO_LINE"
        _record_issue(issues, source_name, "transport", row_idx, sku_id, "FAULT", code, detail=msg)
        return None


def _build_cargo_line_entry(
    row: Mapping[str, object],
    col_map: Mapping[str, str],
    row_idx: int,
    sku_id: str,
    packaging_by_sku: Mapping[str, PackagingSpec],
    source_name: str,
    issues: list[IntakeRowIssue],
    *,
    decimal_sep: Literal[".", ","] | None = None,
) -> CargoLine | None:
    qty_d, qty_err = parse_strict_decimal(row.get(col_map["qty"]), decimal_sep=decimal_sep) if "qty" in col_map else (Decimal("1"), None)
    if qty_err or qty_d is None or qty_d <= _ZERO:
        _record_issue(issues, source_name, "transport", row_idx, sku_id, "FAULT", qty_err or "NON_POSITIVE_MEASURE", ("qty",))
        return None

    pkg = packaging_by_sku.get(sku_id)
    proj = project_units(pkg, qty_d) if pkg is not None else None

    errs: list[tuple[str, str]] = []
    gross = _read_weight_field(row, col_map, "gross_weight_kg", errs, decimal_sep=decimal_sep)
    vol = None
    if "volume_m3" in col_map:
        vol, v_err = parse_volume_to_m3(row.get(col_map["volume_m3"]), col_map["volume_m3"], default_unit="m3", decimal_sep=decimal_sep)
        if v_err:
            errs.append(("volume_m3", v_err))
    if errs:
        _record_issue(issues, source_name, "transport", row_idx, sku_id, "FAULT", errs[0][1], (errs[0][0],))
        return None

    if gross is None and proj is not None:
        gross = proj.gross_mass_kg
    if vol is None and proj is not None:
        vol = proj.discrete_pallet_envelope_m3 or proj.discrete_cases_volume_m3
    if gross is None or vol is None:
        miss = tuple(k for k, v in (("gross_weight_kg", gross), ("volume_m3", vol)) if v is None)
        _record_issue(issues, source_name, "transport", row_idx, sku_id, "DEGRADED", "MISSING_REQUIRED_COLUMNS", miss)
        return None

    piece_dims = _read_pack_dims(row, col_map, ("piece_length_mm", "piece_width_mm", "piece_height_mm"), errs, decimal_sep=decimal_sep)
    if errs:
        _record_issue(issues, source_name, "transport", row_idx, sku_id, "FAULT", errs[0][1], (errs[0][0],))
        return None
    if piece_dims is None and pkg is not None:
        piece_dims = pkg.master_case.dims_mm

    pal_d, _ = parse_strict_decimal(row.get(col_map["pallets_required"]), decimal_sep=decimal_sep) if "pallets_required" in col_map else (None, None)
    pcs_d, _ = parse_strict_decimal(row.get(col_map["piece_count"]), decimal_sep=decimal_sep) if "piece_count" in col_map else (None, None)
    pal_h = _read_optional_length(row, col_map, "pallet_height_mm", errs, decimal_sep=decimal_sep)
    if errs:
        _record_issue(issues, source_name, "transport", row_idx, sku_id, "FAULT", errs[0][1], (errs[0][0],))
        return None
    if pal_h is None and proj is not None:
        pal_h = proj.pallet_height_mm

    t_cls, _ = parse_thermal_class_strict(row.get(col_map["thermal_class"])) if "thermal_class" in col_map else (None, None)
    hm_raw = _cell_str(row, col_map, "hazmat_class") or (pkg.unit.hazmat_class if pkg else None)
    food_b, _ = parse_bool_flag(row.get(col_map["is_food_grade"])) if "is_food_grade" in col_map else (None, None)
    abs_b, _ = parse_bool_flag(row.get(col_map["absorbs_odors"])) if "absorbs_odors" in col_map else (None, None)
    emit_b, _ = parse_bool_flag(row.get(col_map["emits_strong_odors"])) if "emits_strong_odors" in col_map else (None, None)

    eff_t_cls = t_cls or (normalize_thermal_class(pkg.unit.thermal_class) if pkg else ThermalClass.DRY)
    pallets_req = int(pal_d) if pal_d is not None else (proj.pallets_required if proj else None)
    piece_cnt = _exact_pos_int(pcs_d) or (max(1, proj.cases_required) if proj else 1)
    footprint = (pkg.pallet.pallet_base_dims_mm.length_mm, pkg.pallet.pallet_base_dims_mm.width_mm) if (pkg and pkg.pallet) else None

    return _safe_build_cargo_line(
        source_name,
        row_idx,
        sku_id,
        issues,
        sku_id=sku_id,
        qty=qty_d,
        gross_weight_kg=gross,
        effective_volume_m3=vol,
        pallets_required=pallets_req,
        piece_count=piece_cnt,
        piece_dims_mm=piece_dims,
        pallet_height_mm=pal_h,
        pallet_footprint_mm=footprint,
        thermal_class=eff_t_cls,
        hazmat_class=hm_raw,
        is_food_grade=bool(food_b) if food_b is not None else (pkg.unit.is_food_grade if pkg else False),
        absorbs_odors=bool(abs_b) if abs_b is not None else (pkg.unit.absorbs_odors if pkg else False),
        emits_strong_odors=bool(emit_b) if emit_b is not None else (pkg.unit.emits_strong_odors if pkg else False),
    )


def parse_transport_rows(
    rows: Sequence[Mapping[str, object]],
    *,
    packaging_by_sku: Mapping[str, PackagingSpec] | None = None,
    source_name: str = "transport",
    params: Mapping[str, object] | None = None,
) -> TransportIntakeResult:
    """Agrupa líneas por despacho y construye ``TransportLoadInput`` y ``TransportLaneRecord``."""
    issues: list[IntakeRowIssue] = []
    if not rows:
        return TransportIntakeResult((), (), (), ())

    decimal_sep = _resolve_decimal_sep(params)
    pkg_map = packaging_by_sku or {}
    col_map = _map_domain_columns(_collect_headers(rows), _TRANSPORT_ALIASES, params)
    grouped: dict[str, list[tuple[int, Mapping[str, object]]]] = {}
    for idx, row in enumerate(rows):
        lid = _cell_str(row, col_map, "load_id") or "LOAD-1"
        grouped.setdefault(lid, []).append((idx, row))

    loads: list[TransportLoadInput] = []
    lanes_by_sku: dict[str, TransportLaneRecord] = {}
    equipments: list[TransportEquipment] = []
    default_jur = str((params or {}).get("jurisdiction") or "").strip().lower() or None

    for lid, items in grouped.items():
        first_idx = min(idx for idx, _ in items)
        hdr, hdr_errs, conflicts = _collect_group_header_values(
            items, col_map, _TRANSPORT_GROUP_FIELDS, decimal_sep=decimal_sep,
        )
        if conflicts:
            for fld in conflicts:
                _record_issue(issues, source_name, "transport", first_idx, lid, "FAULT", "CONFLICTING_GROUP_HEADER", (fld,))
            continue
        raw_eq = hdr["equipment_type"]
        if raw_eq is None:
            _record_issue(issues, source_name, "transport", first_idx, lid, "DEGRADED", "MISSING_REQUIRED_COLUMNS", ("equipment_type",))
            continue
        if "tractor_chassis_tare_kg" in hdr_errs:
            t_idx, t_code = hdr_errs["tractor_chassis_tare_kg"]
            _record_issue(issues, source_name, "transport", t_idx, lid, "FAULT", t_code, ("tractor_chassis_tare_kg",))
            continue

        jur = str(hdr["road_jurisdiction"] or default_jur or "cl").lower()
        try:
            eq = _build_equipment_spec(str(raw_eq), lid, jur)
            wb = _parse_weight_breaks_expr(hdr["weight_breaks"], decimal_sep=decimal_sep)
        except ValueError as exc:
            _record_issue(issues, source_name, "transport", first_idx, lid, "FAULT", "INVALID_TRANSPORT_EQUIPMENT", detail=str(exc))
            continue

        tare_d = hdr["tractor_chassis_tare_kg"]
        dist_d = hdr["lane_distance_km"]
        cost_d = hdr["equipment_trip_cost"]

        lines: list[CargoLine] = []
        for idx, row in items:
            sku_id = _cell_str(row, col_map, "sku_id") or f"{lid}-SKU-{idx}"
            line = _build_cargo_line_entry(row, col_map, idx, sku_id, pkg_map, source_name, issues, decimal_sep=decimal_sep)
            if line is None:
                continue
            lines.append(line)
            if sku_id not in lanes_by_sku:
                unit_gross = decimal_ctx().divide(line.gross_weight_kg, line.qty) if line.qty > _ZERO else line.gross_weight_kg
                pkg = pkg_map.get(sku_id)
                lanes_by_sku[sku_id] = TransportLaneRecord(
                    sku_id=sku_id,
                    unit_gross_weight_kg=unit_gross,
                    unit_net_weight_kg=pkg.unit.net_weight_kg if pkg else None,
                    lane_distance_km=dist_d,
                    default_equipment_id=eq.equipment_id,
                    packaging=pkg,
                    thermal_class=line.thermal_class.value,
                    hazmat_class=line.hazmat_class,
                    is_food_grade=line.is_food_grade,
                    equipment_trip_cost_e6=decimal_to_e6(cost_d) if cost_d is not None else None,
                )
        if lines:
            equipments.append(eq)
            loads.append(
                TransportLoadInput(
                    load_id=lid,
                    equipment=eq,
                    lines=tuple(lines),
                    road_jurisdiction=jur,
                    tractor_chassis_tare_kg=tare_d,
                    lane_distance_km=dist_d,
                    equipment_trip_cost_usd=cost_d,
                    weight_breaks=wb,
                )
            )
    return TransportIntakeResult(tuple(loads), tuple(lanes_by_sku.values()), tuple(equipments), tuple(issues))


# ── Objeto 4: ImportShipment & CustomsClock parser Nivel 0 ────────────────────


def _parse_port_brackets(
    raw: object,
    *,
    decimal_sep: Literal[".", ","] | None = None,
) -> tuple[PortFeeBracket, ...]:
    if _is_missing_cell(raw):
        return ()
    out: list[PortFeeBracket] = []
    for seg in str(raw).split(";"):
        clean = seg.strip()
        if not clean:
            continue
        rng, sep, rate_str = clean.partition(":")
        if not sep:
            raise ValueError(f"tramo portuario sin ':': {clean!r}")
        rng = rng.strip()
        rate_d, r_err = parse_strict_decimal(rate_str.strip(), decimal_sep=decimal_sep)
        if r_err or rate_d is None:
            raise ValueError(f"tarifa portuaria inválida: {rate_str!r}")
        rate_e6 = decimal_to_e6(rate_d)
        if rng.endswith("+"):
            from_d = int(rng[:-1])
            to_d: int | None = None
        elif "-" in rng:
            a, _, b = rng.partition("-")
            from_d, to_d = int(a.strip()), int(b.strip())
        else:
            from_d = to_d = int(rng)
        out.append(PortFeeBracket(from_day=from_d, to_day=to_d, daily_rate_e6=rate_e6))
    return tuple(out)


def _brackets_from_group_values(
    hdr: Mapping[str, Any],
    br_key: str,
    rate_key: str,
    *,
    decimal_sep: Literal[".", ","] | None = None,
) -> tuple[PortFeeBracket, ...]:
    if hdr.get(br_key) is not None:
        return _parse_port_brackets(hdr[br_key], decimal_sep=decimal_sep)
    if hdr.get(rate_key) is not None:
        return (PortFeeBracket(from_day=1, to_day=None, daily_rate_e6=decimal_to_e6(hdr[rate_key])),)
    return ()


def _parse_clock_for_group_values(
    sid: str,
    hdr: Mapping[str, Any],
    hdr_errs: Mapping[str, tuple[int, str]],
    row_idx: int,
    source_name: str,
    issues: list[IntakeRowIssue],
    *,
    decimal_sep: Literal[".", ","] | None = None,
) -> tuple[CustomsClock | None, date | None, date | None, int]:
    eta_d = hdr["eta_date"]
    dis_d = hdr["discharge_date"]
    gout_d = hdr["gate_out_date"]
    ret_d = hdr["empty_return_date"]
    eq_n = _exact_pos_int(hdr["equipment_count"]) or 1

    for coln in ("eta_date", "discharge_date", "gate_out_date", "empty_return_date"):
        if coln in hdr_errs:
            err_idx, code = hdr_errs[coln]
            _record_issue(issues, source_name, "comex", err_idx, sid, "FAULT", code, (coln,))

    if eta_d is None and dis_d is None and gout_d is None:
        return None, None, None, eq_n
    if eta_d is None and dis_d is not None:
        eta_d = dis_d
        _record_issue(issues, source_name, "comex", row_idx, sid, "DEGRADED", "MISSING_ETA_DATE", ("eta_date",))
    if eta_d is None:
        return None, gout_d, ret_d, eq_n

    try:
        dem_br = _brackets_from_group_values(hdr, "demurrage_brackets", "demurrage_daily_rate", decimal_sep=decimal_sep)
        det_br = _brackets_from_group_values(hdr, "detention_brackets", "detention_daily_rate", decimal_sep=decimal_sep)
        f_dem_d = hdr["free_days_demurrage"]
        f_det_d = hdr["free_days_detention"]
        rf_free_d = hdr["reefer_plugin_free_days"]
        rf_rate_d = hdr["reefer_plugin_daily_rate"]
        clock = CustomsClock(
            clock_id=f"CLK-{sid}",
            eta_date=eta_d,
            discharge_date=dis_d,
            free_days_demurrage=0 if f_dem_d is None else int(f_dem_d),
            combined_dd=bool(hdr["combined_dd"]),
            free_days_detention=None if f_det_d is None else int(f_det_d),
            demurrage_brackets=dem_br,
            detention_brackets=det_br,
            is_reefer=bool(hdr["is_reefer"]),
            reefer_plugin_free_days=0 if rf_free_d is None else int(rf_free_d),
            reefer_plugin_daily_rate_e6=None if rf_rate_d is None else decimal_to_e6(rf_rate_d),
            is_hazmat_direct_discharge=bool(hdr["is_hazmat_direct_discharge"]),
            currency=str(hdr["port_currency"] or "USD").upper(),
        )
        return clock, gout_d, ret_d, eq_n
    except (ValueError, TypeError) as exc:
        _record_issue(issues, source_name, "comex", row_idx, sid, "FAULT", "INVALID_CUSTOMS_CLOCK", detail=str(exc))
        return None, gout_d, ret_d, eq_n


def _parse_sanitary_flag(raw: object) -> tuple[bool, str, str | None]:
    if _is_missing_cell(raw):
        return False, "", None
    norm = " ".join(str(raw).strip().upper().split())
    if norm in _SANITARY_AUTHORITIES:
        return True, norm, None
    b_val, b_err = parse_bool_flag(raw)
    if b_err is not None:
        code = "INVALID_BOOLEAN_FLAG" if b_err == "INVALID_BOOL" else b_err
        return False, "", code
    return bool(b_val), "", None


def _parse_bool_strict(raw: object) -> tuple[bool, str | None]:
    if _is_missing_cell(raw):
        return False, None
    b_val, b_err = parse_bool_flag(raw)
    if b_err is not None:
        return False, ("INVALID_BOOLEAN_FLAG" if b_err == "INVALID_BOOL" else b_err)
    return bool(b_val), None


def _build_shipment_line(
    sid: str,
    row_idx: int,
    row: Mapping[str, object],
    col_map: Mapping[str, str],
    pkg_map: Mapping[str, PackagingSpec],
    source_name: str,
    issues: list[IntakeRowIssue],
    *,
    decimal_sep: Literal[".", ","] | None = None,
) -> ShipmentLine | None:
    sku_id = _cell_str(row, col_map, "sku_id") or f"{sid}-LINE-{row_idx + 1}"
    qty_d, qty_err = parse_strict_decimal(row.get(col_map["qty"]), decimal_sep=decimal_sep) if "qty" in col_map else (None, None)
    up_d, up_err = parse_strict_decimal(row.get(col_map["unit_price"]), decimal_sep=decimal_sep) if "unit_price" in col_map else (None, None)
    if qty_err or up_err:
        _record_issue(issues, source_name, "comex", row_idx, sku_id, "FAULT", qty_err or up_err or "MALFORMED_NUMERIC")
        return None
    if qty_d is None or up_d is None:
        miss = tuple(k for k, v in (("qty", qty_d), ("unit_price", up_d)) if v is None)
        _record_issue(issues, source_name, "comex", row_idx, sku_id, "DEGRADED", "MISSING_REQUIRED_COLUMNS", miss)
        return None

    errs: list[tuple[str, str]] = []
    gw = _read_weight_field(row, col_map, "gross_weight_kg", errs, decimal_sep=decimal_sep)
    cw = _read_weight_field(row, col_map, "chargeable_weight_kg", errs, decimal_sep=decimal_sep)
    vol = None
    if "volume_m3" in col_map:
        vol, v_err = parse_volume_to_m3(row.get(col_map["volume_m3"]), col_map["volume_m3"], default_unit="m3", decimal_sep=decimal_sep)
        if v_err:
            errs.append(("volume_m3", v_err))
    duty_d = None
    if "duty_rate" in col_map:
        duty_d, d_err = parse_strict_decimal(row.get(col_map["duty_rate"]), allow_percent=True, decimal_sep=decimal_sep)
        if d_err:
            errs.append(("duty_rate", d_err))
    if errs:
        _record_issue(issues, source_name, "comex", row_idx, sku_id, "FAULT", errs[0][1], (errs[0][0],))
        return None

    tlc_b, _ = parse_bool_flag(row.get(col_map["tlc_origin_certified"])) if "tlc_origin_certified" in col_map else (False, None)
    san_b, san_auth, san_err = (
        _parse_sanitary_flag(row.get(col_map["requires_sanitary_clearance"]))
        if "requires_sanitary_clearance" in col_map
        else (False, "", None)
    )
    if san_err is not None:
        _record_issue(issues, source_name, "comex", row_idx, sku_id, "FAULT", san_err, ("requires_sanitary_clearance",))
        return None
    hm_b, hm_err = _parse_bool_strict(row.get(col_map["is_hazmat"])) if "is_hazmat" in col_map else (False, None)
    if hm_err is not None:
        _record_issue(issues, source_name, "comex", row_idx, sku_id, "FAULT", hm_err, ("is_hazmat",))
        return None

    try:
        return ShipmentLine(
            sku_id=sku_id,
            qty=qty_d,
            invoice_unit_price_e6=decimal_to_e6(up_d),
            gross_weight_kg=gw,
            volume_m3=vol,
            chargeable_weight_kg=cw,
            packaging=pkg_map.get(sku_id),
            hs_code=_cell_str(row, col_map, "hs_code"),
            duty_rate=duty_d,
            tlc_origin_certified=bool(tlc_b),
            requires_sanitary_clearance=san_b,
            sanitary_authority=san_auth,
            is_hazmat=hm_b,
        )
    except (ValueError, TypeError) as exc:
        code = "NEGATIVE_MEASURE" if "debe ser >= 0" in str(exc) else "INVALID_SHIPMENT_LINE"
        _record_issue(issues, source_name, "comex", row_idx, sku_id, "FAULT", code, detail=str(exc))
        return None


def _normalize_freight_mode(raw: str | None) -> FreightMode:
    if raw is None:
        return "FCL"
    u = raw.strip().upper()
    if u in ("FCL", "LCL", "AIR", "COURIER"):
        return u  # type: ignore[return-value]
    if "AER" in u or "AIR" in u:
        return "AIR"
    if "COUR" in u or "PARCEL" in u or "DHL" in u or "FEDEX" in u:
        return "COURIER"
    if "LCL" in u or "CONSOL" in u:
        return "LCL"
    return "FCL"


def _check_comex_freight_ins(
    sid: str,
    hdr: Mapping[str, Any],
    hdr_errs: Mapping[str, tuple[int, str]],
    head_idx: int,
    source_name: str,
    issues: list[IntakeRowIssue],
    uneval_headers: list[tuple[str, tuple[str, ...]]],
) -> tuple[Decimal | None, Decimal | None, bool]:
    fr_err = hdr_errs.get("international_freight")
    ins_err = hdr_errs.get("international_insurance")
    if fr_err or ins_err:
        bad_cols = tuple(c for c, e in (("international_freight", fr_err), ("international_insurance", ins_err)) if e is not None)
        first_e = fr_err or ins_err
        assert first_e is not None
        _record_issue(issues, source_name, "comex", first_e[0], sid, "FAULT", first_e[1], bad_cols)
        uneval_headers.append((sid, bad_cols))
        return None, None, False
    fr_d = hdr["international_freight"]
    ins_d = hdr["international_insurance"]
    neg_cols = tuple(
        c for c, v in (("international_freight", fr_d), ("international_insurance", ins_d)) if v is not None and v < _ZERO
    )
    if neg_cols:
        _record_issue(issues, source_name, "comex", head_idx, sid, "FAULT", "NEGATIVE_MEASURE", neg_cols)
        uneval_headers.append((sid, neg_cols))
        return None, None, False
    if "uninsured" in hdr_errs:
        u_idx, u_code = hdr_errs["uninsured"]
        _record_issue(
            issues, source_name, "comex", u_idx, sid, "FAULT",
            "INVALID_BOOLEAN_FLAG" if u_code == "INVALID_BOOL" else u_code, ("uninsured",),
        )
        uneval_headers.append((sid, ("uninsured",)))
        return None, None, False
    return fr_d, ins_d, True


def _safe_build_import_shipment(
    sid: str,
    head_idx: int,
    inc: str,
    curr: str,
    lines: list[ShipmentLine],
    fr_d: Decimal | None,
    ins_d: Decimal | None,
    hdr: Mapping[str, Any],
    hdr_errs: Mapping[str, tuple[int, str]],
    params: Mapping[str, object] | None,
    source_name: str,
    issues: list[IntakeRowIssue],
    uneval_headers: list[tuple[str, tuple[str, ...]]],
    *,
    decimal_sep: Literal[".", ","] | None = None,
) -> ComexShipmentInput | None:
    rep_curr = str(hdr["reporting_currency"] or (params or {}).get("reporting_currency") or curr).upper()
    quote_curr = str(hdr["fx_quote_currency"] or rep_curr).upper()
    fx_c_d = hdr["customs_fx_rate"]
    fx_s_d = hdr["spot_fx_rate"]
    if fx_c_d is not None and fx_s_d is None and curr.upper() != quote_curr:
        _record_issue(
            issues, source_name, "comex", head_idx, sid, "DEGRADED", "MISSING_SPOT_FX_RATE",
            ("spot_fx_rate",), f"{sid}: sin TC spot explícito; usando TC aduanero como proxy de spot.",
        )

    loc_d = hdr["destination_local_charges"]
    brk_d = hdr["broker_fee"]
    pre_d = hdr["origin_precarriage"]
    inland_d = hdr["post_import_inland"]
    ddp_d = hdr["post_import_duties"]
    cw_d = hdr["clearance_week"]
    loc_curr = str(hdr["local_charges_currency"] or quote_curr).upper()
    brk_curr = str(hdr["broker_fee_currency"] or quote_curr).upper()
    clock, gout_d, ret_d, eq_n = _parse_clock_for_group_values(
        sid, hdr, hdr_errs, head_idx, source_name, issues, decimal_sep=decimal_sep,
    )

    try:
        fx_snap = (
            FxSnapshot(curr.upper(), quote_curr, customs_rate=fx_c_d, spot_rate=fx_s_d or fx_c_d)
            if (fx_c_d is not None and fx_c_d > _ZERO and curr.upper() != quote_curr)
            else None
        )
        sh = ImportShipment(
            shipment_id=sid,
            mode=hdr["mode"] or "FCL",
            incoterm=inc,
            currency=curr,
            lines=tuple(lines),
            international_freight_e6=None if fr_d is None else decimal_to_e6(fr_d),
            international_insurance_e6=None if ins_d is None else decimal_to_e6(ins_d),
            uninsured=bool(hdr["uninsured"]),
            origin_precarriage_e6=0 if pre_d is None else decimal_to_e6(pre_d),
            post_import_inland_deduction_e6=0 if inland_d is None else decimal_to_e6(inland_d),
            post_import_duties_included_e6=0 if ddp_d is None else decimal_to_e6(ddp_d),
            destination_local_charges=None if loc_d is None else MoneyE6(decimal_to_e6(loc_d), loc_curr),
            broker_fee=None if brk_d is None else MoneyE6(decimal_to_e6(brk_d), brk_curr),
            fx=fx_snap,
            clearance_week=None if cw_d is None else int(cw_d),
            customs_clock=clock,
            threshold_rule=CL_LEY_21713_RULE,
        )
        return ComexShipmentInput(sh, gout_d, ret_d, eq_n, rep_curr)
    except (ValueError, TypeError) as exc:
        msg = str(exc)
        code = "INVALID_CURRENCY" if "moneda" in msg.lower() else "INVALID_COMEX_SHIPMENT"
        _record_issue(issues, source_name, "comex", head_idx, sid, "FAULT", code, detail=msg)
        uneval_headers.append((sid, ("shipment",)))
        return None


def parse_comex_shipment_rows(
    rows: Sequence[Mapping[str, object]],
    *,
    packaging_by_sku: Mapping[str, PackagingSpec] | None = None,
    source_name: str = "comex",
    params: Mapping[str, object] | None = None,
) -> ComexIntakeResult:
    """Agrupa filas por embarque y construye ``ComexShipmentInput`` sin inventar 0.0."""
    issues: list[IntakeRowIssue] = []
    if not rows:
        return ComexIntakeResult((), ())

    p_map = params or {}
    decimal_sep = _resolve_decimal_sep(p_map)
    date_fmt = str(p_map.get("date_format")) if p_map.get("date_format") else None
    zero_sent = bool(p_map.get("zero_sentinel_missing", False))
    pkg_map = packaging_by_sku or {}
    col_map = _map_domain_columns(_collect_headers(rows), _COMEX_ALIASES, params)
    grouped: dict[str, list[tuple[int, Mapping[str, object]]]] = {}
    for idx, row in enumerate(rows):
        sid = _cell_str(row, col_map, "shipment_id") or "SHIP-1"
        grouped.setdefault(sid, []).append((idx, row))

    shipments: list[ComexShipmentInput] = []
    uneval_headers: list[tuple[str, tuple[str, ...]]] = []
    for sid, items in grouped.items():
        head_idx = min(idx for idx, _ in items)
        hdr, hdr_errs, conflicts = _collect_group_header_values(
            items,
            col_map,
            _COMEX_GROUP_FIELDS,
            decimal_sep=decimal_sep,
            date_format=date_fmt,
            zero_sentinel_missing=zero_sent,
        )
        if conflicts:
            for fld in conflicts:
                _record_issue(issues, source_name, "comex", head_idx, sid, "FAULT", "CONFLICTING_GROUP_HEADER", (fld,))
            uneval_headers.append((sid, tuple(conflicts)))
            continue

        inc, curr = hdr["incoterm"], hdr["currency"]
        if inc is None or curr is None:
            miss_h = tuple(k for k, v in (("incoterm", inc), ("currency", curr)) if v is None)
            _record_issue(issues, source_name, "comex", head_idx, sid, "DEGRADED", "MISSING_REQUIRED_COLUMNS", miss_h)
            uneval_headers.append((sid, miss_h))
            continue
        if not (curr.isalpha() and len(curr) == 3):
            _record_issue(issues, source_name, "comex", head_idx, sid, "FAULT", "INVALID_CURRENCY", ("currency",), f"{sid}: moneda inválida {curr!r}")
            uneval_headers.append((sid, ("currency",)))
            continue

        lines = [
            ln
            for idx, row in items
            if (ln := _build_shipment_line(sid, idx, row, col_map, pkg_map, source_name, issues, decimal_sep=decimal_sep)) is not None
        ]
        if not lines:
            uneval_headers.append((sid, ("shipment_lines",)))
            continue

        fr_d, ins_d, ok_hdr = _check_comex_freight_ins(sid, hdr, hdr_errs, head_idx, source_name, issues, uneval_headers)
        if not ok_hdr:
            continue

        built = _safe_build_import_shipment(
            sid, head_idx, inc, curr, lines, fr_d, ins_d, hdr, hdr_errs, params, source_name, issues, uneval_headers, decimal_sep=decimal_sep,
        )
        if built is not None:
            shipments.append(built)

    return ComexIntakeResult(tuple(shipments), tuple(issues), unevaluable_headers=tuple(uneval_headers))


# ── Puente al Tronco Operativo Canónico ───────────────────────────────────────


def build_world_state_from_level0(
    bundle: Level0PhysicalBundle,
    packaging_res: PackagingIntakeResult,
    zone_res: StorageZoneIntakeResult,
    transport_res: TransportIntakeResult,
    comex_res: ComexIntakeResult,
    *,
    params: Mapping[str, object] | None = None,
) -> CanonicalWorldState | None:
    """Compila el bundle Nivel 0 + los 4 objetos físicos en ``CanonicalWorldState``."""
    stock_rows = list(bundle.stock_rows)
    if not stock_rows and not bundle.sales_rows:
        sku_set: list[str] = []
        for s in packaging_res.specs:
            if s not in sku_set:
                sku_set.append(s)
        for c in comex_res.shipments:
            for ln in c.shipment.lines:
                if ln.sku_id not in sku_set:
                    sku_set.append(ln.sku_id)
        for ln_rec in transport_res.lanes:
            if ln_rec.sku_id not in sku_set:
                sku_set.append(ln_rec.sku_id)
        if not sku_set:
            return None
        stock_rows = [{"product_id": s} for s in sku_set]

    road_jur = str((params or {}).get("jurisdiction") or "").strip().lower() or None
    if road_jur is None and transport_res.loads:
        road_jur = transport_res.loads[0].road_jurisdiction

    return load_level0_from_rows(
        sales_rows=bundle.sales_rows,
        stock_rows=stock_rows,
        receipts_rows=bundle.receipts_rows or None,
        cycle_count_rows=bundle.cycle_count_rows or None,
        space_rows=bundle.space_rows or None,
        dock_rows=bundle.dock_rows or None,
        cash_rows=bundle.cash_rows or None,
        source_files=bundle.source_files,
        packaging_specs=packaging_res.specs,
        sku_zone_profiles=packaging_res.sku_zone_profiles,
        storage_zones=zone_res.zones,
        transport_lanes=transport_res.lanes,
        transport_equipments=transport_res.equipments,
        road_jurisdiction=road_jur,
        comex_shipments=[c.shipment for c in comex_res.shipments],
        customs_clocks=[c.shipment.customs_clock for c in comex_res.shipments if c.shipment.customs_clock is not None],
    )


__all__ = [
    "ComexIntakeResult",
    "ComexShipmentInput",
    "DomainName",
    "IntakeRowIssue",
    "IssueSeverity",
    "Level0PhysicalBundle",
    "PackagingFaultRecord",
    "PackagingIntakeResult",
    "StorageZoneIntakeResult",
    "TableHygieneSummary",
    "TransportIntakeResult",
    "TransportLoadInput",
    "build_world_state_from_level0",
    "discover_level0_bundle",
    "parse_bool_flag",
    "parse_comex_shipment_rows",
    "parse_date_flexible",
    "parse_hold_status_strict",
    "parse_length_to_mm",
    "parse_packaging_rows",
    "parse_storage_zone_rows",
    "parse_strict_decimal",
    "parse_thermal_class_strict",
    "parse_transport_rows",
    "parse_volume_to_m3",
    "parse_weight_to_kg",
]
