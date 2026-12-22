"""Intake adapter — map arbitrary client demand data to the canonical schema.

Real client files (ERP exports, transaction logs, Kaggle-style sets) arrive in
their own shapes. This detects the date / product / quantity (and optional unit
cost / lead time) columns by header aliases, then normalizes to one row per
product per period (weekly by default) ready for the engine.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

import pandas as pd

from jobs.quantity_audit import DEFAULT_NEGATIVE_THRESHOLD, FLOW, QuantityAudit, audit_quantities
from src import excel_hygiene
from src.columns import normalize_header
from src.csv_io import read_client_csv

AMBIGUOUS_MONEY_ALIASES: tuple[str, ...] = (
    "precio",
    "precio_unitario",
    "preco",
    "preco_unitario",
    "unit_price",
    "unitprice",
)
_AMBIGUOUS_MONEY_NORM: frozenset[str] = frozenset(normalize_header(x) for x in AMBIGUOUS_MONEY_ALIASES)

CANONICAL_REQUIRED = ("date", "product_id", "quantity")
# ``revenue`` is detected but never emitted: it exists only to recover a real
# unit cost (revenue / quantity) from files that carry money but no cost column.
# ``moq`` and ``order_multiple`` are the supplier's terms (minimum order quantity,
# case-pack multiple). Detected and emitted ONLY when the file carries them: a
# file without them keeps the exact six-column frame it always produced, and a
# SKU without a rule is a SKU without a rule, not one with an invented zero.
CANONICAL_OPTIONAL = (
    "unit_cost", "lead_time_days", "lead_time_std", "revenue", "moq", "order_multiple",
)
#: The two supplier-terms columns above, in the order they are appended.
SUPPLIER_TERMS_COLUMNS = ("moq", "order_multiple")

# Cuatro alias (`dia`, `producto`, `demanda`, `plazo_de_entrega`) vienen de
# jobs/column_mapping.py, un segundo normalizador muerto -- sin un solo
# importador fuera de su propio test -- que se borro en este commit. Eran los
# unicos que tenia y esta tabla no: encabezados en espanol pelado, que es
# justo lo que exporta un ERP de LatAm. Dos de los suyos NO se portaron:
# `entrega` es ambiguo (puede ser una fecha de entrega, no un plazo en dias, y
# confundirlas es el error que RECEIPT_REQUIRED existe para evitar), y
# `lead_time_std` estaba listado alli bajo lead_time_days, que es un defecto:
# aca la dispersion es su propio canonico.
ALIASES: dict[str, list[str]] = {
    "date": ["date", "order_date", "orderdate", "invoicedate", "invoice_date", "week", "period", "ds", "day", "timestamp", "datetime", "fecha", "fecha_documento", "fecha_venta", "fecha_factura", "data", "data_emissao", "dia", "fecha_emision", "fec_emision", "data_venda"],
    "product_id": ["product_id", "productid", "sku", "item", "item_id", "itemid", "stockcode", "stock_code", "product", "material", "article", "part_number", "upc", "codigo", "codigo_producto", "cod_producto", "articulo", "codigo_articulo", "referencia", "clave_producto", "produto", "codigo_produto", "producto", "cod_prod", "cod_art", "codigo_interno", "id_producto", "item_code", "cod_produto"],
    "quantity": ["quantity", "qty", "sales", "demand", "units", "unit_sales", "unitsales", "order_qty", "orderqty", "volume", "sold", "units_sold", "cantidad", "cant", "cantidad_vendida", "unidades", "quantidade", "demanda", "qtde", "qtd", "ctd"],
    "unit_cost": ["unit_cost", "unitcost", "cost", "cogs", "buy_price", "purchase_price", "costo", "costo_unitario", "custo", "custo_unitario"],
    "lead_time_days": ["lead_time_days", "leadtimedays", "lead_time", "leadtime", "lead", "lt_days", "supplier_lead_time", "declared_lead_time_days", "promised_lead_time_days", "planned_lead_time", "plazo", "plazo_dias", "plazo_entrega", "plazo_de_entrega", "plazo_declarado", "dias_entrega", "prazo", "prazo_entrega"],
    # Lead-time dispersion (sigma_LT). Same alias set jobs/launch_readiness_job.py
    # already accepts, so a file that works there works here too.
    "lead_time_std": ["lead_time_std", "leadtimestd", "lead_std", "sigma_lead", "sigma_l"],
    "revenue": ["revenue", "sales", "sales_amount", "amount", "net_sales", "line_total", "total"],
    # Precio de VENTA, canonico propio alineado con jobs/pricing.py.
    # Terminos ambiguos como `precio`, `precio_unitario`, `preco` o `unit_price`
    # quedan fuera a proposito (AMBIGUOUS_MONEY_ALIASES) para fallar cerrado y
    # exigir `overrides` en vez de mezclar costo con precio de venta.
    "price": ["price", "sale_price", "saleprice", "sales_price", "sell_price", "sellprice", "selling_price", "retail_price", "list_price", "precio_venta", "preco_venda", "pvp"],
    # Below: added for jobs/intake_scan_job.py (the intake_scan folder-audit job),
    # which maps headers against a wider canonical set (src.intake_scan.PROFILES)
    # than the demand-normalization set above. "sku" is NOT one of these entries:
    # it is not a distinct canonical name anywhere in this codebase, it is a
    # header alias for "product_id" (already listed above) -- a client's "sku"
    # column maps straight to canonical product_id, same as "item_id"/"upc"/etc.
    "name": ["name", "product_name", "item_name", "description", "desc", "nombre", "nombre_producto", "descripcion", "detalle", "glosa", "nome", "descricao"],
    "gtin": ["gtin", "ean", "upc_code", "barcode", "gtin_code"],
    "on_hand": ["on_hand", "onhand", "stock_on_hand", "qty_on_hand", "inventory_on_hand", "current_stock", "stock_qty", "stock_quantity", "stock", "stock_actual", "existencia", "existencias", "saldo", "disponible", "estoque"],
    # Spanish added 2026-08-21: a LatAm export ("demanda_diaria") reached
    # detect_columns and matched product_id/on_hand/unit_cost, then died on this
    # one field. The table was rich in Spanish everywhere except the two below.
    "daily_demand": ["daily_demand", "avg_daily_demand", "demand_daily", "mean_daily_demand", "demanda_diaria", "demanda_media_diaria", "consumo_diario", "consumo_medio_diario"],
    "days_since_last_sale": ["days_since_last_sale", "days_since_sale", "last_sale_days", "dsls", "dias_sin_venta", "dias_sin_movimiento", "dias_sin_rotacion"],
    "cogs": ["cogs", "cost_of_goods_sold", "cost_of_goods"],
    "avg_inventory_value": ["avg_inventory_value", "average_inventory_value", "avg_inv_value", "inventory_value_avg"],
    "gross_margin": ["gross_margin", "grossmargin", "margin"],
    "units_sold": ["units_sold", "unitssold", "qty_sold"],
    "units_on_hand": ["units_on_hand", "unitsonhand"],
    "net_sales": ["net_sales", "netsales", "net_revenue", "venta_neta", "importe_neto"],
    # Abajo: el export de RECEPCIONES (webapp/demo_lead_time_scan.py). Son campos
    # canonicos propios y no alias de los de arriba porque la distincion es justo
    # la que da valor: `date` acepta un "date" pelado, y en un export de compras
    # esa columna tanto puede ser la fecha de la orden como la de la recepcion.
    # Confundirlas invierte el signo del plazo medido, asi que ninguna de las dos
    # acepta un encabezado ambiguo: o el archivo las nombra, o no se mide.
    "supplier": ["supplier", "supplier_name", "supplier_id", "vendor", "vendor_name", "partner_id", "proveedor", "nombre_proveedor", "razon_social_proveedor", "fornecedor", "nome_fornecedor"],
    "order_date": ["order_date", "orderdate", "po_date", "podate", "issue_date", "date_order", "ordered_at", "fecha_orden", "fecha_pedido", "fecha_oc", "fecha_emision_oc", "emision_oc", "fecha_compra", "data_pedido", "data_emissao_pedido"],
    "receipt_date": ["receipt_date", "received_date", "receipt_dt", "delivery_date", "actual_delivery_date", "date_done", "fecha_recepcion", "fecha_recibido", "fecha_ingreso", "fecha_guia", "fecha_entrega", "fecha_llegada", "data_recebimento"],
    "po_id": ["po_id", "po", "po_number", "order_id", "purchase_order", "purchase_order_id", "numero_oc", "nro_oc", "num_oc", "orden_compra", "folio", "pedido", "numero_pedido", "num_pedido"],
    # -- Lote 2: inventario y politica de reposicion --------------------------
    # Cada alias de aca sale de la tupla `_*_COLS` del job que declara la columna,
    # nunca inventado. Tres reglas al portarlas, porque una tabla de alias mal
    # armada produce el falso VERDE que el scan existe para evitar:
    #
    #  1. Un termino que ya pertenece a un canonico de arriba no se repite: en
    #     `_map_headers` gana el canonico que aparece primero, asi que repetirlo
    #     no se lo quita, solo pone dos duenos para el mismo encabezado. Por eso
    #     `lead_time`/`lead` quedan con `lead_time_days`, `period`/`week` con
    #     `date`, y `demand` con `quantity`. El nombre canonico exacto igual
    #     resuelve: los nombres exactos se reclaman antes que los alias.
    #  2. Nada de alias de una o dos letras (`h`, `R`, `lt`, `ss`, `vf`). Una
    #     columna llamada "h" en un archivo de cliente es casi seguro otra cosa.
    #     El sniffer del job los sigue aceptando cuando la tool corre de verdad;
    #     esta tabla solo gobierna el scan.
    #  3. Los terminos que se disputan DOS canonicos nuevos se arbitran aca, no
    #     por orden de iteracion: `lot` es de `lot_id` y `moq` es de `moq`. Y
    #     `location`/`node` no van a ninguno -- los reclamaban `stage` y `branch`
    #     por igual, y elegir uno haria que una tool salga verde con el archivo
    #     de la otra.
    # La fecha de fin de vida comercial del SKU: discontinuacion, fin de temporada,
    # cierre de ventana promocional. Canonico propio y NUNCA alias de `date` ni de
    # `receipt_date`: confundir "la fecha de esta fila" con "la fecha en que este
    # producto deja de venderse" apagaria la reposicion de toda una cartera. Por eso la
    # lista no acepta un `fecha` ni un `end` pelados -- o el archivo la nombra sin
    # ambiguedad, o el SKU no trae fecha, que es el caso normal.
    "end_date": ["end_date", "enddate", "end_of_life", "eol_date", "discontinuation_date", "discontinued_date", "discontinue_on", "sunset_date", "season_end", "season_end_date", "fecha_fin", "fecha_de_fin", "fecha_fin_venta", "fecha_discontinuacion", "fecha_descontinuacion", "fecha_baja", "fin_temporada", "fecha_fin_temporada", "data_fim", "data_descontinuacao"],
    "mean_demand": ["mean_demand", "mean", "avg_demand", "demand_mean", "expected_demand", "forecast"],
    "std_demand": ["std_demand", "std", "sigma", "demand_std", "stdev", "demand_sigma"],
    "salvage_value": ["salvage_value", "salvage"],
    "goodwill": ["goodwill", "shortage_penalty", "stockout_penalty"],
    # Simulation measures its lead time in PERIODS, not days, so it gets its own
    # canonical rather than sharing `lead_time_days`: the two are different
    # quantities and merging them would silently reinterpret a client's days as
    # periods. It is deliberately NOT called `lead_time`: a canonical by that name
    # exact-matches the generic header "Lead Time" and takes it away from
    # `lead_time_days`, which is what almost every other tool needs -- a regression
    # this table shipped for exactly one commit.
    "lead_time_periods": ["lead_time_periods"],
    "holding_cost": ["holding_cost", "holding_cost_per_period", "holding"],
    "order_cost": ["order_cost", "fixed_order_cost", "ordering_cost", "setup_cost"],
    "backorder_cost": ["backorder_cost", "shortage_cost", "stockout_cost", "penalty"],
    "review_period": ["review_period", "review"],
    "stage": ["stage", "echelon"],
    "branch": ["branch", "warehouse", "site"],
    "period": ["period", "month", "bucket"],
    "safety_stock": ["safety_stock", "safety"],
    "lot_size": ["lot_size"],
    "adu": ["adu", "avg_daily_usage", "average_daily_usage", "daily_usage"],
    "dlt": ["dlt", "decoupled_lead_time"],
    "ltf": ["ltf", "lead_time_factor"],
    "vf": ["vf", "variability_factor"],
    # Terminos del proveedor. `moq` ya existia para intake_scan; ahora tambien lo
    # emite el normalizador de demanda, junto con `order_multiple` (multiplo de
    # caja / case pack). Los alias en espanol son los que exporta un maestro de
    # proveedores de LatAm; "lote_minimo" es un minimo de pedido, no un lot_size.
    "moq": ["moq", "min_order_qty", "minimum_order_quantity", "min_order_quantity",
            "minimum_order_qty", "moq_units", "cantidad_minima", "cantidad_minima_pedido",
            "pedido_minimo", "lote_minimo", "minimo_de_compra"],
    "order_multiple": ["order_multiple", "order_multiples", "case_pack", "case_pack_qty",
                       "pack_size", "units_per_case", "multiplo", "multiplo_de_pedido",
                       "multiplo_pedido", "multiplo_de_caja", "unidades_por_caja",
                       "lote_multiplo"],
    "order_cycle_days": ["order_cycle_days", "order_cycle", "order_cycle_period"],
    # Stock ya comprado y en camino. Los encabezados salen de exports reales en los
    # dos idiomas (los mismos que acepta jobs/excel_replenishment_job.py). "pedido"
    # pelado NO esta, a proposito: es la columna de SALIDA de la planilla
    # ("Pedir (Kern)") y un plan que la leyera como suministro entrante se netearia
    # contra si mismo hasta colapsar a cero en la segunda corrida.
    "on_order": ["on_order", "onorder", "on_order_qty", "qty_on_order", "open_po", "open_pos",
                 "open_orders", "open_purchase_orders", "in_transit", "intransit", "inbound",
                 "incoming", "en_transito", "stock_en_transito", "en_camino", "por_recibir",
                 "oc_pendiente", "oc_pendientes", "oc_abierta", "oc_abiertas"],
    "qualified_demand": ["qualified_demand", "qualified", "open_demand", "sales_orders"],
    "lot_id": ["lot_id", "lot", "batch", "batch_id"],
    # "days" a secas queda afuera a proposito: es de la tupla de fefo, pero un
    # encabezado llamado "days" en una carpeta cualquiera no es evidencia de nada.
    "days_to_expiry": ["days_to_expiry", "shelf_life_days", "days_left", "ttl_days"],
    # -- Lote 3: deposito, conteo y auditoria ---------------------------------
    # Mismas tres reglas del lote 2. Ademas se podan los terminos genericos de una
    # palabra que en un archivo de cliente pueden ser cualquier cosa: "count" (puede
    # ser un conteo de filas), "actual", "system", "book", "order". Y "category"
    # queda AFUERA de `reason` aunque este en la tupla de returns: en un maestro de
    # productos una columna `category` es la categoria del producto, no el motivo de
    # una devolucion, y aceptarla es exactamente el falso verde que el scan evita.
    "system_qty": ["system_qty", "book_qty", "on_hand_system"],
    "physical_qty": ["physical_qty", "physical", "counted"],
    "returned_units": ["returned_units", "returns"],
    "reason": ["reason", "return_reason"],
    "resale_value": ["resale_value", "resale"],
    "sellable": ["sellable", "resellable"],
    "order_id": ["order_id", "invoice", "basket"],
    "unit_volume": ["unit_volume", "required_space", "cube"],
    # -- Lote 4: red, geometria y flujo ---------------------------------------
    # Un matiz de la regla 1 que aparecio aca: un canonico que figura en esta tabla
    # pero que NINGUNA tool declara no participa de `_map_headers` -- el juego
    # canonico del scan son los perfiles mas lo declarado por el registry, y hoy
    # `receipt_date`, `order_date` y `po_id` quedan afuera (los usa
    # `detect_columns` con una lista explicita, otro camino). Por eso `fecha_llegada`
    # puede darse a `arrival_date` sin conflicto vivo, aunque `receipt_date` tambien
    # lo liste. Si alguna vez una tool declara `receipt_date`, ESTE es el par a
    # resolver: en un export de recepciones esa fecha es la del PO, y en uno de
    # movimientos es la llegada de la pierna. Queda anotado, no escondido.
    "longitude": ["longitude", "lon", "x_coord", "easting"],
    "latitude": ["latitude", "lat", "y_coord", "northing"],
    "role": ["role", "node_type"],
    "fixed_cost": ["fixed_cost", "open_cost", "annual_cost"],
    "capacity": ["capacity", "throughput", "max_load"],
    "weight_kg": ["weight_kg", "weight", "gross_weight"],
    "distance_km": ["distance_km", "distance", "lane_km"],
    "shipment_id": ["shipment_id", "shipment"],
    # `destination` se lo lleva el canonico de flow_map, no el `lane` de
    # transportation: un destino es un lugar y una lane es un par origen-destino.
    "lane": ["lane", "route", "origin_dest"],
    "order_value": ["order_value"],
    "departure_date": ["departure_date", "fecha_salida", "fecha_despacho", "dispatch_date", "ship_date"],
    "arrival_date": ["arrival_date", "fecha_llegada"],
    "origin": ["origin", "origen", "desde", "from_location"],
    "destination": ["destination", "destino", "hacia", "to_location"],
    # -- Lote 5: proveedores y abastecimiento ---------------------------------
    # `origin` queda con el canonico de flow_map (un origen es un punto de una
    # pierna, no el pais de un proveedor), y de `annual_value` se poda "value" y
    # "spend" pelados: en un maestro cualquiera una columna `value` puede ser
    # cualquier plata.
    "country": ["country", "pais", "hq_country", "region"],
    "annual_value": ["annual_value", "annual_spend", "spend_usd", "annual_value_usd", "purchase_value", "gasto_anual"],
    "on_time": ["on_time", "on_time_delivery", "ontime"],
    "in_full": ["in_full", "infull"],
    "defects": ["defects", "rejects", "ppm_defects", "defective_units"],
    "aql": ["aql", "acceptable_quality"],
    "ltpd": ["ltpd", "rejectable_quality", "rql"],
    "freight": ["freight", "shipping", "shipping_cost"],
    "insurance": ["insurance"],
    "duty_rate": ["duty_rate", "duty", "tariff_rate"],
    "handling": ["handling"],
    "broker_fee": ["broker_fee", "broker", "customs_fee"],
    "incoterm": ["incoterm"],
    "single_source": ["single_source", "sole_source", "single_sourced", "sole_sourced"],
    "defect_ppm": ["defect_ppm", "defect_rate", "reject_rate"],
    "financial_risk": ["financial_risk", "credit_risk", "supplier_financial_risk"],
    "geo_risk": ["geo_risk", "country_risk", "geopolitical_risk"],
    # -- Lote 6: ops, proyecto, riesgo y analisis -----------------------------
    # Este lote es el que mas terminos genericos trae en sus tuplas, y casi
    # ninguno sobrevive: "value" lo querian `impact_value` y `base`, "rate" lo
    # querian `learning_rate` y `service_rate`, "time" lo queria
    # `processing_time`, y "min"/"max" los querian `low`/`high`. Un encabezado
    # llamado `value` o `rate` en la carpeta de un cliente no es evidencia de
    # nada, y darselo a uno de los dos seria decidirlo por orden de iteracion.
    # "task" queda con `task` y no con `job`, y "name" no va a ninguno: lo
    # reclamaban cuatro tuplas distintas y ya significa nombre de producto.
    "task": ["task", "work_package", "activity"],
    "planned_value": ["planned_value", "planned", "bcws", "budget"],
    "earned_value": ["earned_value", "earned", "bcwp"],
    "actual_cost": ["actual_cost", "actual", "acwp", "spent"],
    "first_unit_cost": ["first_unit_cost", "first_unit", "first_cost"],
    "learning_rate": ["learning_rate", "curve"],
    "planned_volume": ["planned_volume"],
    "station": ["station", "resource"],
    "arrival_rate": ["arrival_rate", "arrivals", "lambda", "demand_rate"],
    "service_rate": ["service_rate", "service"],
    "wait_cost": ["wait_cost", "waiting_cost", "downtime_cost"],
    "server_cost": ["server_cost", "labor_cost", "staffing_cost"],
    "job": ["job", "job_id"],
    "processing_time": ["processing_time", "processing", "duration"],
    "due_date": ["due_date", "due", "deadline", "due_in"],
    "risk_name": ["risk_name", "risk", "factor"],
    "likelihood": ["likelihood", "probability", "prob", "annual_probability"],
    "impact_value": ["impact_value", "impact", "impact_usd", "loss"],
    "risk_category": ["risk_category"],
    "exposure": ["exposure", "exposed_value"],
    "velocity_days": ["velocity_days", "velocity"],
    "detectability_days": ["detectability_days", "detectability", "detection_days"],
    "time_to_recover": ["time_to_recover", "ttr", "recovery_days"],
    "driver": ["driver", "parameter", "assumption"],
    "low": ["low", "lower"],
    "high": ["high", "upper"],
    "base": ["base", "baseline", "expected"],
    "unit": ["unit"],
    "segment": ["segment", "customer_segment", "channel"],
    # -- Lote 7: precios de competencia ---------------------------------------
    # "url" y "link" pelados quedan afuera: en un maestro de productos una columna
    # `url` es la ficha propia, no la del competidor, y confundirlas haria que
    # price_intelligence salga verde sobre el catalogo del propio cliente.
    "competitor_url": ["competitor_url", "competitor_ref", "competitor_link"],
    "competitor_site": ["competitor_site", "domain"],
    "our_price": ["our_price", "client_price", "current_price"],
}

#: La tabla de alias que un mapeo usa. Normalmente ``ALIASES``, o
#: ``VerticalProfile.merged_aliases(ALIASES)`` cuando el cliente declaro un rubro.
#: ``None`` en cada firma de abajo significa "usa la del modulo".
AliasTable = Mapping[str, Sequence[str]]

#: Los campos que `webapp/demo_lead_time_scan.py` le pide a `detect_columns`.
#: `lead_time_days` entra como OPCIONAL y significa el plazo DECLARADO: en un
#: export de recepciones esa columna es lo que el sistema promete, nunca lo que
#: se observo -- lo observado se calcula de las dos fechas y de ningun otro lado.
RECEIPT_REQUIRED = ("supplier", "order_date", "receipt_date")
RECEIPT_OPTIONAL = ("lead_time_days", "product_id", "po_id")


#: Header -> comparison key. Vive en ``src/columns.py`` (lo usa tambien el motor, que no
#: puede importar de ``jobs/``) y se reexporta con su nombre de siempre: siete jobs lo
#: importan de aca.
_norm = normalize_header


#: A slash/dash-delimited all-numeric date. Only these are ambiguous: an ISO
#: date puts the year first and settles its own order.
_SLASH_DATE_RE = re.compile(r"^\s*(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\s*$")


def _slash_date_order(series: pd.Series) -> bool | None:
    """Day-first or month-first for the SLASH dates in this column, or None.

    A slash date whose FIRST component is > 12 can only be a day, and one whose
    SECOND is > 12 can only be a month. Either settles the convention for the
    whole column, because an export does not switch convention mid-column --
    and one unambiguous row is enough to read every ambiguous one correctly.

    This is what makes the narrow ``dayfirst`` below safe where a blanket one
    was not (see ``_parse_dates``): the evidence comes from the slash dates
    themselves, and the answer is applied to nothing else.

    Returns None when no row decides (every slash date has both components
    <= 12) or when rows CONTRADICT each other -- a column carrying both
    "13/01" and "01/13" has no single convention, and guessing one would
    corrupt half of it. The caller then falls back to per-value inference.
    """
    day_first = month_first = False
    for value in series.dropna().astype(str):
        match = _SLASH_DATE_RE.match(value)
        if match is None:
            continue
        first, second = int(match.group(1)), int(match.group(2))
        day_first |= first > 12
        month_first |= second > 12
    if day_first == month_first:
        return None
    return day_first


def _parse_dates(series: pd.Series) -> pd.Series:
    """Parse a date column, reading its slash-date convention from the column.

    ``_parse_mixed`` below infers a format PER VALUE, which defaults an
    ambiguous "06/01/2025" to month-first. That is a defensible reading of that
    row alone -- and it was measured to be far more than one row's worth of
    damage. On the scoreboard's cosmetic dirt level, a single ambiguous date
    landing five months away stretched the resampled weekly grid from 4 periods
    to 21, padded the rest with zeros that no one measured, and carried the
    series across ``MIN_PERIODS_FOR_POLICY`` -- so the engine stopped REFUSING
    to size and confidently emitted a policy ~70x too small, built on a series
    it had invented. The declared blast radius was "one row mislabelled"; the
    measured one was "the refusal gate stops firing".

    So the order is read from the column instead of assumed: if any slash date
    in it is unambiguous, its convention decides the ambiguous ones, and the
    ``dayfirst`` is applied ONLY to slash-shaped values. That is the difference
    from the reverted blanket ``dayfirst=True`` retry, which swapped month/day
    on ~39% of ISO dates whenever a mixed column locked onto a slash format
    first: ISO values never enter this path.
    """
    order = _slash_date_order(series)
    if order is None:
        return _parse_mixed(series)
    text = series.astype(str)
    is_slash = text.str.match(_SLASH_DATE_RE) & series.notna()
    if not is_slash.any():
        return _parse_mixed(series)
    parsed = pd.Series(pd.NaT, index=series.index, dtype="datetime64[ns]")
    parsed.loc[is_slash] = pd.to_datetime(
        text[is_slash], errors="coerce", format="mixed", dayfirst=order)
    rest = ~is_slash
    if rest.any():
        parsed.loc[rest] = _parse_mixed(series[rest])
    return parsed


def _parse_mixed(series: pd.Series) -> pd.Series:
    """Parse a date column, tolerating a genuinely mixed-format column.

    ``pd.to_datetime`` without ``format="mixed"`` locks onto whichever format
    it infers from the column and silently turns every row in a DIFFERENT
    format into NaT -- a real failure mode for messy client exports that mix
    ISO and slash-delimited dates in the same column, not a hypothetical.
    ``format="mixed"`` infers the format PER VALUE instead of once for the
    whole column, so it does not drop rows just because an earlier row set a
    different format.

    Known, accepted limitation: a slash-delimited date where BOTH components
    are <= 12 (e.g. "06/01/2025") is genuinely ambiguous without locale
    context, and this defaults to month-first (the international/US
    convention) absent one. ``_parse_dates`` now supplies that context from
    the column itself where the column contains it, so this default only
    stands when NO slash date in the column is unambiguous. That is a narrow, honest ambiguity -- it never
    drops a row and it never corrupts an already-unambiguous date (ISO, or
    any slash date with a component > 12) the way an earlier, reverted
    ``dayfirst=True`` retry was found to do (it silently swapped month/day on
    ~39% of ISO dates whenever a mixed column happened to lock onto a slash
    format first).

    A separate failure mode: a column mixing timezone-naive values (e.g.
    "2025-01-06") with timezone-aware ones at different offsets (e.g.
    "2025-01-07T10:00:00-05:00") cannot be homogenized into one dtype, and
    pandas treats that as a structural failure rather than a per-value parse
    failure that ``errors="coerce"`` can turn into NaT. On pandas>=3 this
    raises ``ValueError: Mixed timezones detected`` before coercion ever
    runs; on pandas 2.x (the repo's declared floor) it instead silently
    returns an object-dtype Series with the aware value un-coerced, which
    crashes the very next ``.dt`` access downstream. Both are recovered the
    same way: re-parse with ``utc=True`` (which lets per-value coercion run
    normally, converting every value -- naive or aware -- to its UTC
    instant) and drop the tz so the result matches the naive dtype the rest
    of this module assumes.
    """
    try:
        parsed = pd.to_datetime(series, errors="coerce", format="mixed")
    except ValueError as exc:
        if "mixed timezone" not in str(exc).lower():
            raise
        parsed = None
    if parsed is None or parsed.dtype == object:
        parsed = pd.to_datetime(series, errors="coerce", format="mixed", utc=True).dt.tz_localize(None)
    return parsed


_LATAM_NUMBER_RE = re.compile(r"^-?\d{1,3}(?:\.\d{3})+,\d+$|^-?\d{1,3},(?:\d{1,2}|\d{4,})$")
_US_THOUSANDS_NUMBER_RE = re.compile(r"^-?\d{1,3}(?:,\d{3})+\.\d+$")


def _parse_quantities(series: pd.Series) -> pd.Series:
    """Parsea la columna de cantidad, tolerando dos convenciones de separador
    de miles/decimal ademas del punto decimal simple que ``pd.to_numeric``
    ya entiende por su cuenta.

    ``pd.to_numeric`` sin mas no reconoce NINGUNA convencion real de
    separador de miles -- ni la europea/LATAM (punto de miles, coma decimal:
    ``"1.234,56"``) ni la anglosajona (coma de miles, punto decimal:
    ``"1,234.56"``) -- y las descarta en silencio como cantidad invalida.
    Real, no hipotetico: un archivo con cantidades en formato LATAM (un
    patron de suciedad "cosmetico" del arnes de pruebas) perdio el 31.67% de
    sus filas en una corrida real, con cero perdida de fecha.

    Primera pasada: el comportamiento actual, sin cambios -- riesgo cero de
    regresion para cualquier valor que ya se parseaba bien. Segunda pasada:
    reintenta SOLO los valores que fallaron, usando dos patrones mutuamente
    excluyentes.

    El patron LATAM tiene DOS ramas deliberadas: (a) al menos un grupo de
    miles real (``\\.\\d{3}`` una o mas veces) seguido de coma decimal -- sin
    ambiguedad posible; (b) sin ningun punto, una coma seguida de 1-2 o 4+
    digitos -- tambien sin ambiguedad, porque un separador de miles
    anglosajon real SIEMPRE trae grupos de EXACTAMENTE 3 digitos. La rama
    (b) excluye a proposito el shape ``coma + exactamente 3 digitos``
    (ej. ``"1,234"``): ese es el unico caso genuinamente ambiguo sin contexto
    de locale (miles anglosajon sin parte decimal, o decimal LATAM de 3
    cifras) y se deja caer como cantidad invalida en vez de adivinar -- la
    misma disciplina que ``_parse_dates`` aplica a sus propias fechas
    ambiguas. (Una version anterior de este patron con ``(?:\\.\\d{3})*``
    -- cero o mas grupos -- degeneraba con cero grupos a aceptar
    ``"1,234"`` como LATAM, precisamente el caso que se queria excluir; el
    ``+`` en la rama (a) y la rama (b) separada cierran ese hueco.)
    """
    parsed = pd.to_numeric(series, errors="coerce")
    unresolved = parsed.isna() & series.notna()
    if not unresolved.any():
        return parsed

    candidates = series[unresolved].astype(str)

    is_latam = candidates.str.match(_LATAM_NUMBER_RE)
    if is_latam.any():
        fixed = (
            candidates[is_latam]
            .str.replace(".", "", regex=False)
            .str.replace(",", ".", regex=False)
        )
        parsed.loc[fixed.index] = pd.to_numeric(fixed, errors="coerce")

    still_unresolved = parsed.isna() & series.notna()
    remaining = series[still_unresolved].astype(str)
    is_us_thousands = remaining.str.match(_US_THOUSANDS_NUMBER_RE)
    if is_us_thousands.any():
        fixed2 = remaining[is_us_thousands].str.replace(",", "", regex=False)
        parsed.loc[fixed2.index] = pd.to_numeric(fixed2, errors="coerce")

    return parsed


@dataclass(frozen=True)
class IntakeQuality:
    """How much of the raw file survived cleaning, and why the rest didn't.

    ``normalize()`` silently drops unusable rows (bad date, missing quantity,
    negative quantity) so the engine never chokes on them — but "silently" means
    a client-facing deliverable could be built on a shrunken, unrepresentative
    slice of the real data with no signal anywhere that it happened. This is
    that signal, tracked alongside (not instead of) the plain cleaned frame —
    see ``normalize_tracked``/``prepare_tracked``.
    """

    n_raw: int
    n_dropped_bad_date: int
    n_dropped_bad_quantity: int
    n_dropped_negative_quantity: int
    # Canonical column -> how many cells were filled from a default rather than read
    # from the file. Dropped rows were never the only way a deliverable could rest on
    # data that is not the client's: a column absent from the source is synthesized
    # wholesale, and counting rows alone reports that as perfect quality.
    synthesized: tuple[tuple[str, int], ...] = ()
    n_canonical_rows: int = 0
    # What Kern took the file to MEAN (mapping, sheet, hygiene). Distinct from
    # the drop counts above: those are how much survived. This is the decisions
    # that happened before a row could even be counted. None on the untracked
    # ``normalize()`` path and on hand-built records; ``normalize_tracked``
    # always fills it.
    reading: IntakeReading | None = None
    # Canonical label -> the other spellings folded into it. Two codes that differ
    # only in case or spacing are one product (``_fold_ids``), and merging them is
    # the right default -- but a merge nobody can see is how a catalog that really
    # distinguishes them loses a product without a single signal.
    folded_ids: tuple[tuple[str, tuple[str, ...]], ...] = ()
    quantity_audit: QuantityAudit | None = None

    @property
    def n_dropped(self) -> int:
        return self.n_dropped_bad_date + self.n_dropped_bad_quantity + self.n_dropped_negative_quantity

    @property
    def dropped_fraction(self) -> float:
        return self.n_dropped / self.n_raw if self.n_raw else 0.0

    @property
    def fully_synthesized_columns(self) -> tuple[str, ...]:
        """Columns where every single cell came from a default."""
        if not self.n_canonical_rows:
            return ()
        return tuple(
            name for name, count in self.synthesized if count >= self.n_canonical_rows
        )


@dataclass(frozen=True)
class IntakeReading:
    """What Kern took the client's file to MEAN.

    Distinct from :class:`IntakeQuality`: quality is how much survived
    cleaning; this is the mapping, the sheet, and the hygiene -- the
    decisions that happened before a row could even be counted as survived
    or dropped. It exists so the deliverable can tell the client how their
    own file was read, the same reason :class:`excel_hygiene.HygieneReport`
    is not allowed to be silent.

    English on purpose: this text lands in the inventory deck, which is
    English by default. The Spanish demo workbook writes its own labels
    from the same fields.
    """

    mapping: tuple[tuple[str, str], ...] = ()
    sheet: str | None = None
    header_row: int | None = None
    source_kind: str = "csv"
    hygiene: excel_hygiene.HygieneReport | None = None
    #: ``ColumnMapping.header_collisions``: encabezados que se leen igual, gano el ultimo.
    header_collisions: tuple[tuple[str, ...], ...] = ()
    ambiguous_money_columns: tuple[str, ...] = ()

    def ambiguous_money_text(self) -> str:
        """Unmapped ambiguous money columns left unselected so cost and price never mix."""
        cols = ", ".join(repr(c) for c in self.ambiguous_money_columns)
        return (
            f"ambiguous money header(s) left unmapped ({cols}); "
            "pass column_overrides={'unit_cost': ...} or {'price': ...} to disambiguate"
        )

    def collisions_text(self) -> str:
        """``'SKU' and 'sku ' read as the same column; Kern used 'sku ' (the last one)``."""
        return "; ".join(
            f"{' and '.join(repr(h) for h in grupo)} read as the same column; "
            f"Kern used {grupo[-1]!r} (the last one)"
            for grupo in self.header_collisions
        )

    def mapping_text(self) -> str:
        """``date <- 'Fecha'; product_id <- 'SKU'`` -- auditable against the file."""
        return "; ".join(f"{canon} <- '{src}'" for canon, src in self.mapping)

    def location_text(self) -> str:
        """Where in the file the header was found, in the client's own terms.

        Excel rows are 1-based here: the client opens the workbook, not pandas.
        """
        if self.source_kind != "excel":
            return "CSV, first row as header"
        sheet = self.sheet if self.sheet is not None else "(first sheet)"
        excel_row = (self.header_row + 1) if self.header_row is not None else 1
        return f"Excel sheet {sheet!s}, header on row {excel_row}"

    def hygiene_text(self) -> str:
        """What was taken off the spreadsheet, or that nothing was."""
        h = self.hygiene
        if h is None:
            return "spreadsheet hygiene did not run (CSV, or no product column recognised)"
        parts: list[str] = []
        n_total = int(h.dropped.get("fila_de_total") or 0)
        n_blank = int(h.dropped.get("fila_vacia") or 0)
        if n_total:
            parts.append(f"{n_total} total/summary row(s) excluded")
        if n_blank:
            parts.append(f"{n_blank} blank separator row(s) excluded")
        if h.dropped_columns:
            parts.append(
                f"{len(h.dropped_columns)} empty unnamed column(s) dropped"
            )
        n_filled = sum(h.filled.values()) if h.filled else 0
        if n_filled:
            cols = ", ".join(f"'{c}'" for c in h.filled)
            parts.append(
                f"{n_filled} cell(s) filled from merged cells ({cols})"
            )
        if not parts:
            return (
                f"no rows or columns removed; {h.rows_in} row(s) in the sheet after the header"
            )
        return "; ".join(parts)

    def noteworthy_hygiene(self) -> bool:
        """Whether the deliverable should spend a row on hygiene.

        A silent cleaner is the defect this report exists to prevent, but a
        row that always says "nothing happened" is how the map of sources
        stops being read. Merged-cell fills count even when ``HygieneReport.clean``
        is True -- that flag ignores fills.
        """
        h = self.hygiene
        if h is None:
            return False
        return (not h.clean) or bool(h.filled)


def reading_from(raw: pd.DataFrame, mapping: ColumnMapping) -> IntakeReading:
    """Build the reading off the frame ``load_table`` returned and the mapping it produced."""
    kind = "excel" if SHEET_ATTR in raw.attrs else "csv"
    sheet = raw.attrs.get(SHEET_ATTR)
    header = raw.attrs.get(HEADER_ATTR)
    return IntakeReading(
        mapping=tuple(sorted(mapping.mapping.items())),
        sheet=None if sheet is None else str(sheet),
        header_row=None if header is None else int(header),
        source_kind=kind,
        hygiene=raw.attrs.get(HYGIENE_ATTR),
        header_collisions=mapping.header_collisions,
        ambiguous_money_columns=mapping.ambiguous_money_columns,
    )


@dataclass(frozen=True)
class ColumnMapping:
    """Canonical-field -> source-column, plus any required fields not found."""

    mapping: dict[str, str]
    unmatched_required: list[str]
    #: Grupos de encabezados que se leen igual (``_norm``) y de los que el mapeo uso uno:
    #: gana el ULTIMO, como siempre, pero ya no en silencio. En el orden del archivo.
    header_collisions: tuple[tuple[str, ...], ...] = ()
    ambiguous_money_columns: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.unmatched_required


def detect_columns(
    df: pd.DataFrame,
    overrides: dict[str, str] | None = None,
    *,
    required: tuple[str, ...] = CANONICAL_REQUIRED,
    optional: tuple[str, ...] = CANONICAL_OPTIONAL,
    aliases: AliasTable | None = None,
) -> ColumnMapping:
    """Heuristically map canonical fields to the client's column names.

    ``required``/``optional`` default al juego de demanda, que es lo que pedian
    todos los llamadores previos. Se parametrizan porque el mismo mapeo por alias
    sirve a otros formularios de entrada -- recepciones, por ejemplo -- y
    duplicar la tabla de alias por cada uno es como se termina con cinco
    normalizadores que divergen (`RECEIPT_REQUIRED` arriba es el segundo juego).

    ``aliases`` es la tabla a usar; ``None`` significa la del modulo. El pack por
    vertical llega por aqui y por ningun otro lado -- ver :data:`AliasTable`.
    ``VerticalProfile.merged_aliases(ALIASES)`` devuelve esta misma tabla con los
    alias del rubro ADELANTE -- el export de una constructora trae `partida` y
    `faena`, el de un distribuidor trae `local` y `guia de despacho`, y ninguno
    de esos encabezados esta ni puede estar en una tabla generica. Como el
    recorrido de abajo toma el PRIMER alias que pega, el orden de la tabla es
    parte de su significado: quien la construya tiene que prependear, no anexar.

    **Precedencia**, por campo canonico: cuanto mas estrecha la poblacion sobre
    la que la afirmacion habla, mas arriba queda. Un ``overrides`` que nombra una
    columna que existe en ESTE archivo gana; despues los alias del rubro (una
    afirmacion sobre una industria); despues los genericos (sobre todos los
    archivos). Entre campos canonicos no arbitra nadie: sigue mandando el orden
    de ``(*required, *optional)``, que este cambio no toca.
    """
    if aliases is not None and not aliases:
        raise ValueError(
            "aliases={} esta vacia: pasa None para la tabla del modulo, o "
            "vertical.merged_aliases(jobs.intake.ALIASES) para un pack. Pasar "
            "VerticalProfile.aliases crudo es el error que esto atrapa: tiene la "
            "forma correcta y no fallaria, solo dejaria de detectar casi todo."
        )
    table = ALIASES if aliases is None else aliases
    overrides = overrides or {}
    # El branch de overrides vive DENTRO del bucle, asi que una clave fuera de
    # required|optional se evapora en silencio -- la capa de mayor precedencia
    # fallando de la forma mas callada. Se valida antes de empezar.
    #
    # Va ANTES del chequeo de la tabla a proposito: quien escribe
    # `overrides={"equipment_id": ...}` con los juegos por defecto tiene un error
    # de llamada, y el mensaje util nombra el override, no la tabla de alias.
    desconocidas = sorted(set(overrides) - set(required) - set(optional))
    if desconocidas:
        raise ValueError(
            f"overrides nombra campos canonicos que esta llamada no detecta: {desconocidas}; "
            f"required={list(required)} optional={list(optional)}"
        )
    # Un canonico pedido que la tabla no conoce se dice, no se ignora. Antes esto
    # era un `ALIASES[canon]` pelado, cuyo KeyError decia el nombre y nada mas; y
    # con tablas de rubro el error deja de ser siempre un typo -- tambien puede
    # ser un pack al que le falta un campo que el llamador da por hecho.
    #
    # Se rechaza aqui y no con un `table.get(canon, (canon,))` mas abajo. Ese
    # default INVENTA un alias -- el propio nombre canonico -- y convierte un
    # pack incompleto en "columna no encontrada", que es la respuesta correcta a
    # otra pregunta. `required` y `optional` los fija el codigo, nunca el
    # visitante, asi que esto solo se dispara por un bug o por un pack mal
    # armado, y en los dos casos hay que verlo. Si algun dia un endpoint pasa una
    # canonica de pack en `required`, este KeyError sale por el manejador de 500:
    # ahi se envuelve en la capa que llama, no se ablanda la guarda.
    missing = [c for c in (*required, *optional) if c not in table]
    if missing:
        raise KeyError(
            f"detect_columns: la tabla de alias no tiene entrada para {missing} "
            f"(pedidos: required={list(required)}, optional={list(optional)})")
    by_norm = {_norm(c): c for c in df.columns}
    mapping: dict[str, str] = {}
    for canon in (*required, *optional):
        if canon in overrides:
            # Exacto o un error que lo nombra. Antes, uno que no existia caia a los
            # alias y tomaba OTRA columna: el operador decia `cantidad_real` y Kern
            # leia `quantity`, 999 en vez de 3, sin decir nada.
            if overrides[canon] not in df.columns:
                raise _not_a_column(canon, overrides[canon], df.columns)
            mapping[canon] = overrides[canon]
            continue
        # Corchete y no `.get`: la guarda de `missing` de arriba ya garantiza la
        # clave, y un default aqui volveria a inventar el alias que aquella
        # rechaza.
        for alias in table[canon]:
            hit = by_norm.get(_norm(alias))
            if hit is not None:
                mapping[canon] = hit
                break
    unmatched = [c for c in required if c not in mapping]
    ambiguous_money: tuple[str, ...] = ()
    if any(
        k in (*required, *optional) and k not in mapping and k not in overrides
        for k in ("unit_cost", "price")
    ):
        used_cols = set(mapping.values())
        ambiguous_money = tuple(
            str(col)
            for col in df.columns
            if col not in used_cols and _norm(col) in _AMBIGUOUS_MONEY_NORM
        )
    return ColumnMapping(
        mapping=mapping, unmatched_required=unmatched,
        header_collisions=_collisions(df.columns, set(mapping.values())),
        ambiguous_money_columns=ambiguous_money,
    )


def _collisions(columns, used: set[str]) -> tuple[tuple[str, ...], ...]:
    """Los grupos de encabezados con la misma ``_norm`` cuyo sobreviviente (el ultimo)
    el mapeo uso. Un choque entre dos columnas que nadie lee no cambia la lectura."""
    grupos: dict[str, list[str]] = {}
    for columna in columns:
        grupos.setdefault(_norm(columna), []).append(str(columna))
    return tuple(tuple(g) for g in grupos.values() if len(g) > 1 and g[-1] in used)


def _overrides_for(
    overrides: dict[str, str] | None, required: tuple[str, ...], optional: tuple[str, ...],
) -> dict[str, str]:
    """Lo que le toca a UN lector de ``column_overrides``.

    El mismo diccionario va a los cuatro lectores del archivo (demanda, servicio,
    posicion, fecha de fin), y ``detect_columns`` rechaza toda clave que no detecta: hasta
    el 2026-11-14 mapear ``on_hand`` tumbaba la lectura de la DEMANDA. Cada lector toma lo
    suyo, y antes valida el diccionario ENTERO contra el archivo (:func:`_load_checked`).
    """
    propios = {*required, *optional}
    return {k: v for k, v in (overrides or {}).items() if k in propios}


def _not_a_column(field: str, column: object, columns) -> ValueError:
    return ValueError(
        f"column_overrides maps {field!r} to {column!r}, which is not a column of this "
        f"file; columns are {list(columns)[:12]}"
    )


def validate_column_overrides(overrides: dict[str, str] | None, columns=None) -> None:
    """Una clave que ningun lector del archivo detecta es un error que la nombra; con
    ``columns`` (los encabezados del archivo), tambien una columna que no esta en el."""
    conocidos = {
        *CANONICAL_REQUIRED, *CANONICAL_OPTIONAL, "price",
        *SERVICE_OPTIONAL, *POSITION_OPTIONAL, *HORIZON_OPTIONAL,
    }
    desconocidas = sorted(set(overrides or {}) - conocidos)
    if desconocidas:
        raise ValueError(
            f"column_overrides names field(s) no reader of this file detects: {desconocidas}; "
            f"known fields: {sorted(conocidos)}"
        )
    if columns is None:
        return
    presentes = set(columns)
    for campo, columna in sorted((overrides or {}).items()):
        if columna not in presentes:
            raise _not_a_column(campo, columna, columns)


def _load_checked(
    path: str | Path, overrides: dict[str, str] | None, aliases: AliasTable | None,
) -> pd.DataFrame:
    """``load_table`` con el mapeo explicito validado ENTERO contra este archivo.

    Cada lector valida todo el diccionario, no solo sus claves, porque en el agente tres
    de los cuatro van envueltos (``scm_agent/tools.py::_inventory_prepare``: un extra que
    falla no tumba la politica). Un mapeo de ``on_hand`` a una columna inexistente lo
    rechazaba solo el lector de posicion, el agente se tragaba ese ``ValueError`` y la
    corrida salia ``ok`` como si el archivo no trajera estante. Validando aca, el lector
    de demanda -- el que no va envuelto -- lo dice primero, y ningun lector depende de que
    otro haya corrido antes.
    """
    validate_column_overrides(overrides)  # sin leer el archivo: un campo mal escrito
    raw = load_table(path, aliases=aliases)
    validate_column_overrides(overrides, raw.columns)
    return raw


#: Cuantas filas de arriba se miran buscando el encabezado real. Doce cubre el
#: titulo + logo + filtros + linea en blanco de un export de ERP sin volverse un
#: escaneo del archivo entero.
HEADER_SCAN_ROWS = 12

#: Sufijos que van por ``pd.read_excel``. El resto se lee como CSV.
_EXCEL_SUFFIXES = (".xlsx", ".xlsm", ".xls")


#: Largo minimo de un alias para poder votar por la fila de encabezado. `ot`
#: (orden de trabajo, del pack de repuestos) tiene dos caracteres y aparece como
#: VALOR en cualquier export con una columna "Tipo Documento": cada fila de datos
#: se llevaria un punto gratis en `_header_score`, y los empates van a la fila mas
#: arriba, asi que la primera fila de datos le ganaria al encabezado real. Medido,
#: el piso descarta exactamente `ds` y `po` de la tabla base y `ot` del pack.
_MIN_ALIAS_KEY = 3


def _alias_keys(aliases: AliasTable | None = None) -> frozenset[str]:
    """Todo alias conocido, normalizado, para puntuar una fila candidata.

    ``ALIASES`` **no se muta nunca**: el pack por vertical llega por el parametro
    y por ningun otro camino. La alternativa -- un `ALIASES.update(...)` global --
    seria un bug de concurrencia, no un atajo: webapp/app.py corre los jobs en
    `asyncio.to_thread` sobre un unico orquestador y con el servidor MCP montado
    encima, asi que la tabla mutada para un cliente de mineria re-mapearia la
    subida simultanea del siguiente cliente de distribucion. Daria un numero
    equivocado, no un error, y no seria reproducible.
    """
    table = ALIASES if aliases is None else aliases
    return frozenset(
        k
        for entries in table.values()
        for alias in entries
        if len(k := _norm(alias)) >= _MIN_ALIAS_KEY
    )


def _header_score(row: pd.Series, keys: frozenset[str]) -> int:
    """Cuantos encabezados CANONICOS DISTINTOS reconoce esta fila.

    Distintos, no totales: una fila de relleno con la misma palabra repetida no
    puede ganarle a un encabezado de verdad.
    """
    return len({k for cell in row if (k := _norm(cell)) and k in keys})


def detect_sheet_and_header(
    path: str | Path, *, aliases: AliasTable | None = None
) -> tuple[object, int]:
    """(hoja, fila de encabezado) del libro: la combinacion que reconoce mas columnas.

    ``pd.read_excel(p)`` a secas asume PRIMERA HOJA y FILA 0, y las dos son
    falsas en la planilla que manda un cliente: un titulo arriba ("Reporte de
    Recepciones 2026") desplaza el encabezado, y media docena de ERPs exportan
    una portada con el logo y dejan los datos en la segunda hoja. Medido, esos
    dos casos mapeaban CERO columnas y salian por el 400 -- friccion en el paso
    que el embudo self-serve necesita que sea de cero contacto.

    Se puntua por evidencia: la fila que mas alias conocidos reconoce gana. No
    se adivina por posicion ni por nombre de hoja ("Datos", "Hoja1") porque eso
    es una heuristica sobre la convencion de quien exporto, no sobre el archivo.

    Empates -> la hoja mas a la izquierda y la fila mas arriba, para que dos
    corridas sobre el mismo archivo den lo mismo. Si NINGUNA fila de ninguna
    hoja reconoce un solo alias, devuelve ``(0, 0)`` -- el comportamiento previo
    exacto, para que un archivo que hoy es un 400 explicito lo siga siendo en
    vez de convertirse en un mapeo inventado.
    """
    probe = pd.read_excel(path, sheet_name=None, header=None, nrows=HEADER_SCAN_ROWS)
    keys = _alias_keys(aliases)
    best: tuple[int, object, int] | None = None
    for name, frame in probe.items():
        for row_idx in range(len(frame)):
            score = _header_score(frame.iloc[row_idx], keys)
            if score and (best is None or score > best[0]):
                best = (score, name, row_idx)
    if best is None:
        return 0, 0
    return best[1], best[2]


#: Donde ``load_table`` deja el informe de higiene de un Excel, para que el
#: entregable pueda decirle al cliente que le sacaron a su planilla.
HYGIENE_ATTR = "excel_hygiene"
#: Hoja y fila de encabezado (0-based) que gano ``detect_sheet_and_header``.
#: Viajan en ``attrs`` por el mismo motivo que la higiene: ``load_table`` no
#: puede cambiar de firma, y el entregable tiene que poder decir "lei la hoja
#: X, fila Y" en vez de dejar que el cliente adivine.
SHEET_ATTR = "excel_sheet"
HEADER_ATTR = "excel_header_row"


def _key_column(frame: pd.DataFrame, aliases: AliasTable | None) -> str | None:
    """La columna de producto del archivo, o ``None`` si no se reconoce ninguna."""
    tabla = aliases if aliases is not None else ALIASES
    conocidos = {_norm(a) for a in tabla.get("product_id", ())}
    for columna in frame.columns:
        if _norm(columna) in conocidos:
            return str(columna)
    return None


def load_table(path: str | Path, *, aliases: AliasTable | None = None) -> pd.DataFrame:
    """Read a client file (CSV or Excel) into a DataFrame.

    Excel pasa por :func:`detect_sheet_and_header` en vez de asumir la primera
    hoja y la fila 0. El camino CSV queda igual: ahi un titulo arriba rompe el
    parseo con un error de columnas desparejas en vez de mapear en silencio, y
    es otra clase de arreglo.
    """
    p = Path(path)
    if p.suffix.lower() not in _EXCEL_SUFFIXES:
        return read_client_csv(p)

    sheet, header = detect_sheet_and_header(p, aliases=aliases)
    crudo = pd.read_excel(p, sheet_name=sheet, header=header)
    # Hoja y fila viajan siempre, incluso cuando no hay columna de producto:
    # el entregable tiene que poder decir donde miro, no solo que no limpio.
    crudo.attrs[SHEET_ATTR] = sheet
    crudo.attrs[HEADER_ATTR] = header
    clave = _key_column(crudo, aliases)
    if clave is None:
        # Sin una columna de producto reconocible no hay donde buscar la etiqueta
        # de total ni que fila es un separador. Se devuelve el crudo: el mapeo va
        # a fallar mas adelante con un mensaje que nombra las columnas, que es
        # mejor diagnostico que una limpieza adivinada sobre un archivo ajeno.
        return crudo

    limpio = excel_hygiene.read_clean_table(p, key_column=clave, sheet=sheet, header_row=header)
    frame = limpio.frame
    # El informe viaja en `attrs` y no en el tipo de retorno: `load_table` lo
    # llaman el intake, pricing y la subida del webapp, y cambiarle la firma
    # obligaria a tocar los tres. `attrs` lo ignora quien no lo mira y lo
    # encuentra quien tiene donde mostrarlo -- que es lo que impide que esto sea
    # una limpieza silenciosa.
    frame.attrs[HYGIENE_ATTR] = limpio.report
    frame.attrs[SHEET_ATTR] = sheet
    frame.attrs[HEADER_ATTR] = header
    return frame


def _fold_ids(ids: pd.Series) -> tuple[pd.Series, tuple[tuple[str, tuple[str, ...]], ...]]:
    """One product, one identity: fold spellings that differ only in case/spacing.

    ``.str.strip()`` alone already handled " SKU-1", but not "sku-1" -- so a file
    that writes the same code both ways became TWO products, each carrying half
    the history. Measured on the scoreboard's cosmetic dirt level, that is not
    cosmetic at all: 8 SKUs became 16, every series lost half its rows, and with
    each twin below ``MIN_PERIODS_FOR_POLICY`` the engine sized from a fraction
    of the real demand.

    The label kept is the spelling that appears MOST, so the deliverable shows
    the client the code as their file mostly writes it. Ties break
    alphabetically rather than by row order: the same file has to produce the
    same label twice, or two runs disagree about what a product is called.

    What is folded is reported (``IntakeQuality.folded_ids``) and never assumed:
    a catalog that really does distinguish "ab-100" from "AB-100" is rare but
    possible, and the one thing that must not happen is merging them in silence.
    """
    if ids.empty:
        return ids, ()
    key = ids.str.casefold().str.replace(r"\s+", " ", regex=True)
    label: dict[str, str] = {}
    folded: list[tuple[str, tuple[str, ...]]] = []
    for value, group in ids.groupby(key, sort=True):
        counts = group.value_counts()
        kept = sorted(counts.index[counts == counts.max()])[0]
        label[value] = kept
        others = tuple(sorted(set(group) - {kept}))
        if others:
            folded.append((kept, others))
    return key.map(label), tuple(folded)


def _normalize_core(
    df: pd.DataFrame,
    mapping: ColumnMapping,
    *,
    period: str,
    default_lead_days: float,
    default_unit_cost: float,
    negative_quantity_threshold: float = DEFAULT_NEGATIVE_THRESHOLD,
) -> tuple[pd.DataFrame, IntakeQuality]:
    """Shared engine behind ``normalize``/``normalize_tracked`` — identical
    cleaning + aggregation, plus a per-reason count of every row dropped along
    the way. Each row is attributed to the FIRST filter that removes it (bad
    date -> bad quantity -> negative quantity), matching the actual left-to-right
    elimination order below, so counts never double-count a single bad row.
    """
    if not mapping.ok:
        raise ValueError(f"could not detect required columns: {mapping.unmatched_required}")

    m = mapping.mapping
    out = pd.DataFrame()
    out["date"] = _parse_dates(df[m["date"]])
    out["product_id"], folded_ids = _fold_ids(
        df[m["product_id"]].astype(str).str.strip())
    out["quantity"] = _parse_quantities(df[m["quantity"]])
    if "unit_cost" in m:
        out["unit_cost"] = pd.to_numeric(df[m["unit_cost"]], errors="coerce")
    elif "revenue" in m and m["revenue"] != m["quantity"]:
        # No cost column, but the file carries money: recover the real unit cost
        # rather than falling back to a flat default (which makes any value-based
        # ranking collapse onto units). Guarded against revenue *being* the
        # quantity column -- 'sales' is an alias of both.
        revenue = pd.to_numeric(df[m["revenue"]], errors="coerce")
        qty = out["quantity"]
        out["unit_cost"] = (revenue / qty.where(qty != 0)).replace(
            [float("inf"), float("-inf")], None
        )
    if "lead_time_days" in m:
        out["lead_time_days"] = pd.to_numeric(df[m["lead_time_days"]], errors="coerce")
    if "lead_time_std" in m:
        out["lead_time_std"] = pd.to_numeric(df[m["lead_time_std"]], errors="coerce")
    for col in SUPPLIER_TERMS_COLUMNS:
        if col in m:
            out[col] = pd.to_numeric(df[m[col]], errors="coerce")

    n_raw = len(out)
    after_date = out.dropna(subset=["date"])
    n_dropped_bad_date = n_raw - len(after_date)
    after_quantity = after_date.dropna(subset=["quantity"])
    n_dropped_bad_quantity = len(after_date) - len(after_quantity)
    q_audit = audit_quantities(
        after_quantity,
        quantity_col="quantity",
        product_col="product_id",
        kind=FLOW,
        threshold=negative_quantity_threshold,
    )
    out = after_quantity[after_quantity["quantity"] >= 0].copy()
    n_dropped_negative_quantity = len(after_quantity) - len(out)
    quality = IntakeQuality(
        n_raw=n_raw,
        n_dropped_bad_date=n_dropped_bad_date,
        n_dropped_bad_quantity=n_dropped_bad_quantity,
        n_dropped_negative_quantity=n_dropped_negative_quantity,
        folded_ids=folded_ids,
        quantity_audit=q_audit,
    )
    if out.empty:
        raise ValueError("no usable rows after cleaning (check date/quantity columns)")

    out["bucket"] = out["date"].dt.to_period(period).dt.start_time
    agg: dict[str, str] = {"quantity": "sum"}
    if "unit_cost" in out.columns:
        agg["unit_cost"] = "mean"
    if "lead_time_days" in out.columns:
        agg["lead_time_days"] = "median"
    if "lead_time_std" in out.columns:
        agg["lead_time_std"] = "median"
    for col in SUPPLIER_TERMS_COLUMNS:
        if col in out.columns:
            # The strictest term seen wins: a SKU whose rows disagree on the MOQ
            # has to be ordered to the largest one or some rows' supplier says no.
            agg[col] = "max"

    grouped = out.groupby(["product_id", "bucket"], as_index=False).agg(agg).rename(columns={"bucket": "date"})
    synthesized: dict[str, int] = {}

    def _fill(column: str, default: float) -> None:
        """Fill a missing/blank optional column and record how many cells we invented."""
        if column not in grouped.columns:
            synthesized[column] = len(grouped)
            grouped[column] = default
            return
        blank = int(grouped[column].isna().sum())
        if blank:
            synthesized[column] = blank
            grouped[column] = grouped[column].fillna(default)

    _fill("unit_cost", default_unit_cost)
    _fill("lead_time_days", default_lead_days)
    # 0.0 = "no dispersion known", which is what the engine assumed before this
    # column existed — so a file without it behaves exactly as it did.
    _fill("lead_time_std", 0.0)
    # 0.0 = "no rule declared for this SKU". Only filled when the column exists:
    # `_fill` on an absent column would ADD it and count every row as invented.
    for col in SUPPLIER_TERMS_COLUMNS:
        if col in grouped.columns:
            _fill(col, 0.0)
            grouped[col] = grouped[col].clip(lower=0.0)

    quality = replace(
        quality,
        synthesized=tuple(sorted(synthesized.items())),
        n_canonical_rows=len(grouped),
    )

    grouped = grouped.sort_values(["product_id", "date"]).reset_index(drop=True)
    columns = ["date", "product_id", "quantity", "unit_cost", "lead_time_days", "lead_time_std"]
    columns += [c for c in SUPPLIER_TERMS_COLUMNS if c in grouped.columns]
    return grouped[columns], quality


def normalize(
    df: pd.DataFrame,
    mapping: ColumnMapping,
    *,
    period: str = "W",
    default_lead_days: float = 14.0,
    default_unit_cost: float = 1.0,
) -> pd.DataFrame:
    """
    Normalize raw client data to the canonical schema, aggregated per period.

    Returns columns: date, product_id, quantity, unit_cost, lead_time_days —
    one row per (product_id, period). ``period`` is a pandas offset alias
    ('W' weekly, 'D' daily, 'MS' month-start). Drops unusable rows (bad date,
    missing/negative quantity) silently — use ``normalize_tracked`` for a
    caller that needs to know how much was dropped and why.
    """
    frame, _quality = _normalize_core(
        df, mapping, period=period, default_lead_days=default_lead_days, default_unit_cost=default_unit_cost
    )
    return frame


def normalize_tracked(
    df: pd.DataFrame,
    mapping: ColumnMapping,
    *,
    period: str = "W",
    default_lead_days: float = 14.0,
    default_unit_cost: float = 1.0,
    negative_quantity_threshold: float = DEFAULT_NEGATIVE_THRESHOLD,
) -> tuple[pd.DataFrame, IntakeQuality]:
    """Same cleaning + aggregation as ``normalize``, plus the ``IntakeQuality``
    signal (rows dropped, and why) a caller needs to decide whether the result
    is trustworthy enough to hand back with unqualified confidence."""
    frame, quality = _normalize_core(
        df, mapping, period=period, default_lead_days=default_lead_days,
        default_unit_cost=default_unit_cost,
        negative_quantity_threshold=negative_quantity_threshold,
    )
    return frame, replace(quality, reading=reading_from(df, mapping))


def prepare(
    path: str | Path,
    *,
    overrides: dict[str, str] | None = None,
    period: str = "W",
    default_lead_days: float = 14.0,
    default_unit_cost: float = 1.0,
    aliases: AliasTable | None = None,
) -> pd.DataFrame:
    """Load a client file and return canonical, period-aggregated demand.

    ``default_lead_days`` / ``default_unit_cost`` fill lead time and unit cost only
    where the file carries none (missing column or blank cells) — per-SKU CSV values
    always win, and a unit cost derived from revenue/quantity wins over the default.
    """
    raw = _load_checked(path, overrides, aliases)
    mapping = detect_columns(
        raw, _overrides_for(overrides, CANONICAL_REQUIRED, CANONICAL_OPTIONAL), aliases=aliases,
    )
    return normalize(
        raw, mapping, period=period, default_lead_days=default_lead_days,
        default_unit_cost=default_unit_cost,
    )


def prepare_tracked(
    path: str | Path,
    *,
    overrides: dict[str, str] | None = None,
    period: str = "W",
    default_lead_days: float = 14.0,
    default_unit_cost: float = 1.0,
    aliases: AliasTable | None = None,
    negative_quantity_threshold: float = DEFAULT_NEGATIVE_THRESHOLD,
) -> tuple[pd.DataFrame, IntakeQuality]:
    """Same as ``prepare``, plus the ``IntakeQuality`` signal for a caller that
    needs to decide whether the result is trustworthy enough to hand back with
    unqualified confidence — see ``normalize_tracked``."""
    raw = _load_checked(path, overrides, aliases)
    mapping = detect_columns(
        raw, _overrides_for(overrides, CANONICAL_REQUIRED, CANONICAL_OPTIONAL), aliases=aliases,
    )
    return normalize_tracked(
        raw, mapping, period=period, default_lead_days=default_lead_days,
        default_unit_cost=default_unit_cost,
        negative_quantity_threshold=negative_quantity_threshold,
    )


# -- servicio realizado desde el archivo del cliente ----------------------------

#: Las tres columnas de servicio, que NO estan en ``CANONICAL_OPTIONAL``.
#:
#: Y no lo estan a proposito: ``normalize_tracked`` agrega la demanda a periodos, y el
#: servicio no se agrega -- dos pedidos del mismo SKU en la misma semana son dos resultados
#: distintos, y sumarlos borra el que fallo. Viven en su propio canonico, los detecta
#: ``service_lines`` y no tocan el camino de la demanda.
SERVICE_OPTIONAL = ("delivered_qty", "promised_date", "delivered_date")

#: Alias de las tres. Ricos en espanol y portugues por el mismo motivo que el resto de la
#: tabla: es lo que exporta un ERP de LatAm.
#:
#: ``entrega`` pelado NO esta, y sigue sin estar: el comentario de arriba explica que es
#: ambiguo entre una fecha y un plazo en dias. ``fecha_entrega`` si, porque el prefijo lo
#: desambigua.
SERVICE_ALIASES: dict[str, list[str]] = {
    "delivered_qty": [
        "delivered_qty", "qty_delivered", "delivered_quantity", "quantity_delivered",
        "shipped_qty", "qty_shipped", "shipped_quantity", "fulfilled_qty", "served_qty",
        "cantidad_entregada", "cant_entregada", "unidades_entregadas", "entregado",
        "entregadas", "cantidad_despachada", "cant_despachada", "unidades_despachadas",
        "despachado", "despachadas", "cantidad_servida", "servido",
        "quantidade_entregue", "entregue",
    ],
    "promised_date": [
        "promised_date", "promise_date", "due_date", "required_date", "requested_date",
        "commitment_date", "committed_date", "requested_delivery_date", "eta",
        "expected_delivery_date", "fecha_prometida", "fecha_comprometida",
        "fecha_requerida", "fecha_pactada", "fecha_compromiso", "fecha_solicitada",
        "fecha_pedida", "data_prometida", "data_prevista",
    ],
    "delivered_date": [
        "delivered_date", "delivery_date", "actual_delivery_date", "date_delivered",
        "ship_date", "shipped_date", "dispatch_date", "date_shipped", "fulfilled_date",
        "fecha_entrega", "fecha_de_entrega", "fecha_real_entrega", "fecha_entregado",
        "fecha_despacho", "fecha_de_despacho", "fecha_envio", "fecha_embarque",
        "data_entrega", "data_envio",
    ],
}

#: Las columnas que ``jobs.inventory_optimization.run(order_lines=...)`` lee. Se escriben
#: aca con el mismo orden y los mismos nombres que ``src.connectors._SERVICE_FRAME_COLUMNS``:
#: un renombre no rompe, hace que el job descarte la linea en silencio.
_SERVICE_FRAME_COLUMNS = (
    "product_id", "ordered_qty", "delivered_qty",
    "promised_date", "delivered_date", "unit_price",
)

#: En INGLES, y no por gusto: esta frase viaja al ``summary`` del agente y al mapa de
#: fuentes del entregable, que son en ingles por defecto. El deck tiene i18n
#: (``src/i18n.py``) para producir una version en espanol ENTERA; mezclar los dos idiomas
#: dentro de un mismo entregable no es eso. La primera version de esta constante estaba en
#: espanol e inyectaba castellano en un deck ingles.
_NOTA_SERVICIO = (
    "Service measured from the file's own columns: {columnas}. IMPORTANT about "
    "'{entrega}': from a file there is no way to know whether that date is the DISPATCH "
    "from the warehouse or the ARRIVAL at the customer, and they are not the same thing -- "
    "measured over 98,666 real orders the two readings differ by 6.2 points of OTIF. "
    "Confirm with the client what that column records."
)
_NOTA_SIN_ENTREGA = (
    "Service measured from the file's own columns: {columnas}. Without a delivery date "
    "OTIF cannot be measured; fill rate can."
)


# -- posicion de inventario desde el archivo del cliente ---------------------------

#: Las dos columnas de POSICION, que tampoco estan en ``CANONICAL_OPTIONAL`` y por la
#: misma razon que el servicio: un stock es una FOTO, no un flujo. ``normalize_tracked``
#: agrega por periodo, y sumar (o promediar) las existencias de cuatro semanas inventa
#: un numero que ningun almacen tuvo. Las lee ``stock_position``: la ultima fila por
#: SKU, en orden de fecha.
POSITION_OPTIONAL = ("on_hand", "on_order")

#: La fecha de fin de vida comercial por SKU. Fuera de `CANONICAL_OPTIONAL` por la misma
#: razon que `on_hand`: aquellas son FLUJOS por periodo que `normalize_tracked` agrega, y
#: esta es un ATRIBUTO del producto que se repite igual en cada fila.
HORIZON_OPTIONAL = ("end_date",)

_NOTA_POSICION_NETEADA = (
    "Stock position read from the file's own columns: {columnas} (last row per SKU, as of "
    "{fecha}). Order-now decisions are sized against on hand PLUS stock already on order, so "
    "a purchase that transport delayed is not bought twice."
)
_NOTA_POSICION_SIN_TRANSITO = (
    "Stock position read from the file's own columns: {columnas} (last row per SKU, as of "
    "{fecha}). No on-order column was found, so the due-now list could NOT be netted against "
    "open purchase orders: an order transport delayed looks like one that does not exist. "
    "Check open POs by hand before cutting any of these orders, or add an on_order / "
    "en_transito column."
)


def stock_position(
    path: str | Path,
    *,
    overrides: dict[str, str] | None = None,
    aliases: AliasTable | None = None,
):
    """La posicion de inventario por SKU que trae el archivo, o ``None`` si no trae stock.

    El productor que le faltaba a ``jobs.inventory_optimization.run(on_hand_by_sku=...)``:
    hasta aca el tool CSV dimensionaba ``s`` y ``Q`` y nunca miraba el estante, asi que no
    podia decir CUANDO pedir -- y menos descontar lo que ya venia en camino (H4 de
    ``documentation/KERN_DISRUPCIONES_Y_DESAJUSTES.md``).

    Una fila por SKU con ``on_hand`` y ``on_order``. ``on_hand`` es obligatorio (sin
    estante no hay posicion): sin esa columna se devuelve ``None``, no un frame vacio.
    ``on_order`` queda en ``NaN`` -- que el consumidor lee como "nadie lo midio" -- cuando
    el archivo no trae la columna o la celda del SKU esta vacia. Nunca ``0.0``: cero es
    una medicion afirmada ("no hay nada en camino"), y la disciplina de
    ``tests/test_neteo_en_transito.py`` es que la ausencia se declara, no se asume.

    La foto es la ULTIMA fila de cada SKU en orden de fecha (las filas sin fecha van
    primero, asi una fila fechada siempre gana). ``.attrs`` trae ``position_headers`` (que
    columna del cliente fue cada campo), ``as_of`` (la fecha mas reciente) y
    ``position_note`` (la frase que el entregable repite, incluida la advertencia de que
    no pudo netear cuando no pudo).
    """
    raw = _load_checked(path, overrides, aliases)
    mapeo = detect_columns(
        raw, _overrides_for(overrides, CANONICAL_REQUIRED, CANONICAL_OPTIONAL + POSITION_OPTIONAL),
        optional=CANONICAL_OPTIONAL + POSITION_OPTIONAL, aliases=aliases,
    )
    if not mapeo.ok or "on_hand" not in mapeo.mapping:
        return None

    presentes = {c: mapeo.mapping[c] for c in POSITION_OPTIONAL if c in mapeo.mapping}
    frame = pd.DataFrame({
        "product_id": raw[mapeo.mapping["product_id"]].astype(str).str.strip(),
        "date": _parse_dates(raw[mapeo.mapping["date"]]),
        "on_hand": pd.to_numeric(raw[presentes["on_hand"]], errors="coerce"),
    })
    if "on_order" in presentes:
        on_order = pd.to_numeric(raw[presentes["on_order"]], errors="coerce")
        # Un en-transito negativo no es una medicion de nada.
        frame["on_order"] = on_order.where(on_order >= 0)
    else:
        frame["on_order"] = float("nan")
    frame = frame[frame["product_id"].ne("") & ~frame["product_id"].str.lower().isin(("nan", "none"))]
    frame = frame.sort_values(["product_id", "date"], na_position="first", kind="stable")
    ultimo = (
        frame.groupby("product_id", sort=True)
        .agg(on_hand=("on_hand", "last"), on_order=("on_order", "last"), as_of=("date", "max"))
        .dropna(subset=["on_hand"])
        .reset_index()
    )
    if ultimo.empty:
        return None
    fecha = ultimo["as_of"].max()
    fecha_txt = fecha.strftime("%Y-%m-%d") if pd.notna(fecha) else "undated rows"
    columnas = ", ".join(f"{k} <- '{v}'" for k, v in sorted(presentes.items()))
    plantilla = _NOTA_POSICION_NETEADA if "on_order" in presentes else _NOTA_POSICION_SIN_TRANSITO
    ultimo.attrs["position_headers"] = dict(presentes)
    ultimo.attrs["as_of"] = fecha_txt
    ultimo.attrs["position_note"] = plantilla.format(columnas=columnas, fecha=fecha_txt)
    return ultimo


def position_maps(frame) -> tuple[dict[str, float] | None, dict[str, float] | None]:
    """``(on_hand_by_sku, on_order_by_sku)`` en la forma que consume el job.

    ``on_order_by_sku`` es ``None`` -- no ``{}`` -- cuando el archivo no traia la columna:
    un mapa vacio se lee como "medido, y es cero en todos". Un SKU con la celda vacia
    simplemente no esta en el mapa, y el job lo reporta como no medido.
    """
    if frame is None:
        return None, None
    on_hand = {
        str(r.product_id): float(r.on_hand)
        for r in frame.itertuples(index=False) if not math.isnan(float(r.on_hand))
    }
    if "on_order" not in frame.attrs.get("position_headers", {}):
        return on_hand, None
    on_order = {
        str(r.product_id): float(r.on_order)
        for r in frame.itertuples(index=False) if not math.isnan(float(r.on_order))
    }
    return on_hand, on_order


_NOTA_HORIZONTE = (
    "Per-SKU end-of-life dates read from '{columna}': {n} of {total} SKUs carry one. "
    "The rest are sized without a horizon cap."
)


def sku_end_dates(
    path: str | Path,
    *,
    overrides: dict[str, str] | None = None,
    aliases: AliasTable | None = None,
):
    """La fecha de fin de vida comercial por SKU que trae el archivo, o ``None``.

    El productor de `src/horizon.py`: discontinuacion, fin de temporada o cierre de
    ventana promocional. Sin esa columna devuelve ``None`` -- no un frame vacio --,
    porque un mapa vacio se lee como "medido, y ningun SKU tiene fecha", y lo que pasa es
    que nadie la declaro. Un SKU con la celda vacia simplemente no entra: la mayoria de
    una cartera real no trae fecha y eso NO es un problema del archivo.

    Una fecha ILEGIBLE se descarta y se cuenta aparte en ``.attrs['unparsed']``; no se
    reemplaza por hoy ni por la ultima fecha del historico. Un reloj como fallback
    silencioso convertiria un typo en un tope sobre un SKU que sigue vendiendo, que es
    justo el modo de falla que `src.horizon.cap_policy` existe para no tener.

    Gana la ULTIMA fila fechada del SKU -- la misma regla que ``stock_position``, una
    sola para todo el archivo. Un SKU con DOS fechas distintas se cuenta en
    ``.attrs['conflicting']``: ahi el archivo se contradice sobre cuando muere un
    producto, y la superficie tiene que poder decirlo en vez de quedarse con una callada.
    """
    raw = _load_checked(path, overrides, aliases)
    mapeo = detect_columns(
        raw, _overrides_for(overrides, CANONICAL_REQUIRED, CANONICAL_OPTIONAL + HORIZON_OPTIONAL),
        optional=CANONICAL_OPTIONAL + HORIZON_OPTIONAL, aliases=aliases,
    )
    if not mapeo.ok or "end_date" not in mapeo.mapping:
        return None

    columna = mapeo.mapping["end_date"]
    crudo = raw[columna]
    frame = pd.DataFrame({
        "product_id": raw[mapeo.mapping["product_id"]].astype(str).str.strip(),
        "date": _parse_dates(raw[mapeo.mapping["date"]]),
        "end_date": _parse_dates(crudo),
        # Una celda NO VACIA que no se pudo parsear: el unico caso que vale contar
        # aparte. Una celda vacia es la ausencia normal y no se reporta como defecto.
        "_ilegible": crudo.map(lambda v: _texto_o_none(v) is not None) & _parse_dates(crudo).isna(),
    })
    frame = frame[
        frame["product_id"].ne("")
        & ~frame["product_id"].str.lower().isin(("nan", "none"))
    ]
    total = int(frame["product_id"].nunique())
    ilegibles = int(frame.loc[frame["_ilegible"], "product_id"].nunique())
    con_fecha = frame.dropna(subset=["end_date"])
    if con_fecha.empty:
        return None

    contradictorios = int((con_fecha.groupby("product_id")["end_date"].nunique() > 1).sum())
    ultimo = (
        con_fecha.sort_values(["product_id", "date"], na_position="first", kind="stable")
        .groupby("product_id", sort=True)["end_date"]
        .last()
        .reset_index()
    )
    ultimo.attrs["end_date_header"] = columna
    ultimo.attrs["n_products"] = total
    ultimo.attrs["unparsed"] = ilegibles
    ultimo.attrs["conflicting"] = contradictorios
    ultimo.attrs["horizon_note"] = _NOTA_HORIZONTE.format(
        columna=columna, n=len(ultimo), total=total,
    )
    return ultimo


def end_date_map(frame) -> dict[str, object] | None:
    """``{product_id: Timestamp}`` en la forma que consume el job, o ``None``.

    ``None`` -- no ``{}`` -- cuando el archivo no traia la columna, por la misma razon
    que ``position_maps`` devuelve ``None`` para el en-transito ausente: un mapa vacio
    afirma que se midio.
    """
    if frame is None:
        return None
    return {str(r.product_id): r.end_date for r in frame.itertuples(index=False)}


def _texto_o_none(valor: object) -> str | None:
    """Una fecha ISO como texto, o ``None`` cuando la celda estaba vacia.

    ``None`` y nunca cadena vacia ni ``NaT``: el motor distingue una ausencia de un cero, y
    una cadena vacia que llega como fecha se descarta igual pero sin decir por que.
    """
    if valor is None:
        return None
    texto = str(valor).strip()
    if not texto or texto.lower() in ("nan", "nat", "none"):
        return None
    return texto[:10]


def _numero_o_none(valor: object) -> float | None:
    """Una cantidad reportada, o ``None``. Una celda vacia NO es cero unidades servidas."""
    if valor is None:
        return None
    if isinstance(valor, str) and not valor.strip():
        return None
    try:
        numero = float(valor)
    except (TypeError, ValueError):
        return None
    return numero if math.isfinite(numero) else None


def service_lines(
    path: str | Path,
    *,
    overrides: dict[str, str] | None = None,
    aliases: AliasTable | None = None,
):
    """Las lineas de servicio del archivo del cliente, o ``None`` si no trae ninguna.

    El productor que le faltaba a ``jobs.inventory_optimization.run(order_lines=...)``. Ese
    argumento acepta un frame de lineas salientes desde que aterrizo el trabajo de servicio
    realizado, y ningun llamador lo pasaba -- asi que cada corrida reportaba ``not_measured``
    sobre archivos que a veces SI traian con que medirse.

    ``None`` y no un frame vacio: "este cliente no manda servicio" y "manda servicio y esta
    todo en cero" son cosas distintas, y el job las trata distinto.

    NO agrega por periodo. La demanda se agrega a semanas y el servicio no: dos pedidos del
    mismo SKU en la misma semana son dos resultados distintos -- uno pudo servirse entero y
    el otro no -- y sumarlos borra justamente el que fallo.

    El frame trae dos cosas en ``.attrs`` que el entregable necesita:

    ``service_headers``
        Que columna del cliente matcheo cada campo. Es lo que hace auditable al numero: de
        un adaptador sabemos que significa ``delivered_date`` porque leimos la doc del
        vendor, y de un archivo no.

    ``service_note``
        La advertencia de que una fecha de entrega en un archivo puede ser un despacho o una
        llegada. No es un detalle: ninguno de los tres ERP del canal registra la llegada, y
        entre las dos lecturas hay 6,2 puntos de OTIF medidos.
    """
    raw = _load_checked(path, overrides, aliases)
    mapeo = detect_columns(
        raw, _overrides_for(overrides, CANONICAL_REQUIRED, CANONICAL_OPTIONAL + ("price",) + SERVICE_OPTIONAL),
        optional=CANONICAL_OPTIONAL + ("price",) + SERVICE_OPTIONAL,
        aliases={**(aliases or ALIASES), **SERVICE_ALIASES},
    )
    if not mapeo.ok:
        # Sin las columnas obligatorias de demanda no hay a que SKU atribuirle el servicio.
        return None
    presentes = {c: mapeo.mapping[c] for c in SERVICE_OPTIONAL if c in mapeo.mapping}
    if not presentes:
        return None

    import pandas as pd

    col_sku = mapeo.mapping["product_id"]
    col_qty = mapeo.mapping["quantity"]
    col_precio = mapeo.mapping.get("price") or mapeo.mapping.get("unit_cost")
    filas = []
    for fila in raw.to_dict("records"):
        sku = _texto_o_none(fila.get(col_sku))
        pedidas = _numero_o_none(fila.get(col_qty))
        if sku is None or pedidas is None:
            continue
        filas.append(
            {
                "product_id": sku,
                "ordered_qty": pedidas,
                "delivered_qty": (
                    _numero_o_none(fila.get(presentes["delivered_qty"]))
                    if "delivered_qty" in presentes else None
                ),
                "promised_date": (
                    _texto_o_none(fila.get(presentes["promised_date"]))
                    if "promised_date" in presentes else None
                ),
                "delivered_date": (
                    _texto_o_none(fila.get(presentes["delivered_date"]))
                    if "delivered_date" in presentes else None
                ),
                "unit_price": _numero_o_none(fila.get(col_precio)) if col_precio else None,
            }
        )
    frame = pd.DataFrame(filas, columns=list(_SERVICE_FRAME_COLUMNS))
    columnas = ", ".join(f"{k} <- '{v}'" for k, v in sorted(presentes.items()))
    frame.attrs["service_headers"] = dict(presentes)
    frame.attrs["service_note"] = (
        _NOTA_SERVICIO.format(columnas=columnas, entrega=presentes["delivered_date"])
        if "delivered_date" in presentes
        else _NOTA_SIN_ENTREGA.format(columnas=columnas)
    )
    return frame
