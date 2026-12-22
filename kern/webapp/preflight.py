"""Pre-Flight de Nivel 0: lee los archivos, corre la regla del cockpit dos veces y arma el informe.

Vive aca, junto a ``webapp/demo_gap_value.py``, por la misma razon: reusa ``to_deliveries`` y
``run_gap_value``, que estan en esta capa, y ``tests/test_layer_contract.py`` no deja que un job
importe la web. No levanta el servidor: solo importa ``jobs`` y ``src``.

Que lee y con que:

* el stock, con el lector del cockpit (``excel_replenishment_job.prepare``) si es una planilla,
  y con los mismos candidatos de columna si es un CSV (``src.columns.pick_column``). Del CSV, los
  codigos se leen como texto -- un ``00412`` sigue siendo ``00412`` -- y los numeros con
  ``pd.to_numeric``: ``-40`` es un numero; ``(40)`` y ``40-`` no, y quedan afuera contados, como
  en la planilla;
* el maestro, como texto, con ``jobs.intake.detect_columns``;
* recepciones y demanda con ``jobs.intake.load_table``, igual que ``/api/demo-gap-value``.

La politica de referencia es ``jobs.replenishment_rule.size_line``: la regla que despacha el
cockpit, corrida con el stock tal cual y con el stock negativo llevado a cero.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import replace
from pathlib import Path

import pandas as pd

from jobs import excel_replenishment_job as job
from jobs.intake import RECEIPT_OPTIONAL, RECEIPT_REQUIRED, _parse_dates, detect_columns, load_table
from jobs.replenishment_rule import DEMAND_COVER, REORDER_POINT, PlanillaRow, size_line
from src.columns import pick_column
from src.csv_io import read_client_csv
from src.diag_institucional.monto_en_juego import MEDIDO, SIN_MEDIR, Dato
from src.excel_hygiene import is_total_label
from src.excel_twin import fmt_number
from src.preflight import ArchivoLeido, InformePreflight, LineaPar, plegar_codigo
from src.preflight.detectores import BrechaPlazo, PlazoDeclarado
from src.preflight.informe import armar_informe
from src.supplier_scorecard import LEAD_TIME_GAP_MATERIAL, score_supplier
from webapp.demo_gap_value import run_gap_value
from webapp.demo_lead_time_scan import MIN_DELIVERIES, relative_gap, to_deliveries

#: Los topes que el cockpit ya midio (``webapp/cockpit.py``): mas que esto no se lee.
MAX_BYTES = 100 * 1024 * 1024
MAX_FILAS = 50_000
#: Cuantos SKU con brecha de plazo se ponen en plata (N6b). ``run_gap_value`` corre el motor de
#: inventario dos veces, con un pronostico con backtest por SKU: ~1 s por SKU medido en esta
#: maquina el 2026-11-19, asi que 150 dejan el Pre-Flight completo bajo los 5 minutos. ``[I]``.
MAX_SKU_BRECHA = 150
_EXCEL = (".xlsx", ".xlsm", ".xltx", ".xltm")
_SIN_PROVEEDOR = frozenset({"", "nan", "none", "false"})
_CANDIDATOS = {
    "sku": job._SKU_CANDIDATES, "stock": job._STOCK_CANDIDATES, "rop": job._ROP_CANDIDATES,
    "demand": job._DEMAND_CANDIDATES, "cost": job._COST_CANDIDATES, "on_order": job._ON_ORDER_CANDIDATES,
}


def _huella(ruta: Path) -> str:
    return hashlib.sha256(ruta.read_bytes()).hexdigest()


def _abrir(ruta: str | Path) -> Path:
    ruta = Path(ruta)
    if not ruta.is_file():
        raise FileNotFoundError(f"no existe el archivo {ruta}")
    if ruta.stat().st_size > MAX_BYTES:
        raise ValueError(f"{ruta.name} pesa más de {MAX_BYTES // 1048576} MB: el Pre-Flight lee hasta ese tope")
    return ruta


def _numero(valor: object) -> float | None:
    """Un numero de una celda de texto, o ``None``. ``-40`` si; ``(40)``, ``40-`` y ``1.234,5`` no."""
    if valor is None or (isinstance(valor, float) and math.isnan(valor)):
        return None
    numero = pd.to_numeric(str(valor).strip(), errors="coerce")
    return None if pd.isna(numero) or not math.isfinite(float(numero)) else float(numero)


# -- stock -----------------------------------------------------------------------------------


def _columnas_csv(frame: pd.DataFrame) -> dict[str, str]:
    columnas = {rol: col for rol, cands in _CANDIDATOS.items() if (col := pick_column(frame, None, cands))}
    if "sku" not in columnas:
        raise ValueError(f"el archivo de stock no tiene una columna de código; columnas: {list(frame.columns)[:12]}")
    if "stock" not in columnas:
        raise ValueError("el archivo de stock tiene código pero no una columna de stock")
    if "demand" not in columnas and "rop" not in columnas:
        raise ValueError("el archivo de stock no tiene columna de demanda ni de punto de reorden: "
                         "sin una de las dos no hay con qué planificar")
    return columnas


def _filas_csv(frame: pd.DataFrame, columnas: dict[str, str]) -> tuple[list[PlanillaRow], int, int, list[str]]:
    filas: list[PlanillaRow] = []
    salteadas = totales = 0
    vistos: dict[str, int] = {}
    repetidos: list[str] = []
    for i, fila in enumerate(frame.to_dict("records"), start=2):
        codigo = fila[columnas["sku"]]
        if codigo is None or (isinstance(codigo, float) and math.isnan(codigo)) or not str(codigo).strip():
            continue
        if is_total_label(codigo):
            totales += 1
            continue
        stock = _numero(fila[columnas["stock"]])
        if stock is None:
            salteadas += 1
            continue
        sku = str(codigo).strip()
        if sku in vistos:
            repetidos.append(f"código repetido {sku!r} en las filas {vistos[sku]} y {i}: no se puede elegir qué fila vale")
            continue
        vistos[sku] = i
        filas.append(PlanillaRow(
            row=i, sku=sku, on_hand=stock,
            reorder_point=_numero(fila[columnas["rop"]]) if "rop" in columnas else None,
            demand_per_period=_numero(fila[columnas["demand"]]) if "demand" in columnas else None,
            cost=_numero(fila[columnas["cost"]]) if "cost" in columnas else None,
            on_order=_numero(fila[columnas["on_order"]]) if "on_order" in columnas else None,
        ))
    return filas, salteadas, totales, repetidos


def leer_stock(ruta: str | Path) -> dict:
    """El stock como lo lee el cockpit: ``mode``, ``rows``, ``n_skipped_rows``, ``n_total_rows``,
    ``filename`` y, si los hay, ``bloqueos`` (codigos repetidos)."""
    ruta = _abrir(ruta)
    if ruta.suffix.lower() in _EXCEL:
        try:
            payload = job.prepare(str(ruta), {})
        except ValueError as exc:
            if not str(exc).startswith("duplicate SKU"):
                raise
            return {"mode": None, "rows": (), "n_skipped_rows": 0, "n_total_rows": 0, "filename": ruta.name,
                    "bloqueos": (f"código repetido en la planilla ({exc}): no se puede elegir qué fila vale",)}
        filas = len(payload["rows"]) + payload["n_skipped_rows"] + payload.get("n_total_rows", 0)
        if filas > MAX_FILAS:
            raise ValueError(f"{ruta.name} trae más de {MAX_FILAS:,} filas: el Pre-Flight lee hasta ese tope")
        return {**payload, "bloqueos": ()}
    frame = read_client_csv(ruta, dtype=str)
    if len(frame) > MAX_FILAS:
        raise ValueError(f"{ruta.name} trae más de {MAX_FILAS:,} filas: el Pre-Flight lee hasta ese tope")
    columnas = _columnas_csv(frame)
    filas, salteadas, totales, repetidos = _filas_csv(frame, columnas)
    if not filas and not repetidos:
        raise ValueError(f"{ruta.name} no trae ninguna fila con código y stock numérico")
    modo = DEMAND_COVER if "demand" in columnas else REORDER_POINT
    return {"mode": modo, "rows": tuple(filas) if not repetidos else (), "n_skipped_rows": salteadas,
            "n_total_rows": totales, "filename": ruta.name, "bloqueos": tuple(repetidos[:1])}


def _pares(payload: dict, cover_periods: float, order_up_to_factor: float) -> list[LineaPar]:
    def pedido(fila: PlanillaRow) -> float | None:
        linea = size_line(fila, mode=payload["mode"], cover_periods=cover_periods,
                          order_up_to_factor=order_up_to_factor)
        return None if linea is None else linea.restock_qty

    return [LineaPar(sku=fila.sku, stock=fila.on_hand, en_camino=fila.on_order, costo=fila.cost,
                     pedido_tal_cual=pedido(fila), pedido_reparado=pedido(replace(fila, on_hand=max(fila.on_hand, 0.0))))
            for fila in payload["rows"]]


def _nota_stock(payload: dict) -> str:
    partes = []
    if payload.get("n_skipped_rows"):
        partes.append(f"{payload['n_skipped_rows']} fila(s) con stock no numérico quedaron fuera")
    if payload.get("n_total_rows"):
        partes.append(f"{payload['n_total_rows']} fila(s) TOTAL o de cierre descartadas")
    return ("; ".join(partes) + ".") if partes else ""


def _politica(modo: str | None, cover_periods: float, order_up_to_factor: float) -> str:
    base = "Regla de reposición del cockpit (jobs/replenishment_rule.py), contra la posición: estante más en camino. "
    if modo == DEMAND_COVER:
        return base + f"Modo cobertura: pedir hasta cubrir {fmt_number(cover_periods)} períodos de demanda."
    if modo == REORDER_POINT:
        return base + ("Modo punto de reorden: si la posición cae bajo el punto, pedir hasta "
                       f"{fmt_number(order_up_to_factor)} veces el punto.")
    return base + "La planilla no se pudo planificar."


# -- maestro, recepciones y demanda ----------------------------------------------------------


def _tabla(ruta: Path, *, texto: bool) -> pd.DataFrame:
    if ruta.suffix.lower() in _EXCEL:
        return load_table(ruta)
    return read_client_csv(ruta, dtype=str) if texto else load_table(ruta)


def _plazo(valor: object) -> float | None:
    """``None`` si la celda vino vacia; ``nan`` si trae algo que no es numero (es imposible, no vacio)."""
    if valor is None or (isinstance(valor, float) and math.isnan(valor)) or not str(valor).strip():
        return None
    numero = pd.to_numeric(str(valor).strip(), errors="coerce")
    return float("nan") if pd.isna(numero) else float(numero)


def _proveedor(valor: object) -> str | None:
    texto = "" if valor is None else str(valor).strip()
    return None if texto.lower() in _SIN_PROVEEDOR else texto


def _leer_maestro(ruta: Path) -> tuple[list[object], list[PlazoDeclarado], bool]:
    frame = _tabla(ruta, texto=True)
    mapa = detect_columns(frame, required=("product_id",), optional=("lead_time_days", "supplier"))
    if mapa.unmatched_required:
        raise ValueError(f"al maestro le falta la columna de código; columnas: {list(frame.columns)[:12]}")
    columnas = mapa.mapping
    codigos = list(frame[columnas["product_id"]])
    if "lead_time_days" not in columnas:
        return codigos, [], False
    proveedores = frame[columnas["supplier"]] if "supplier" in columnas else [None] * len(frame)
    plazos = [PlazoDeclarado(clave=str(c).strip(), dias=_plazo(d), origen="maestro", proveedor=_proveedor(p))
              for c, d, p in zip(codigos, frame[columnas["lead_time_days"]], proveedores, strict=True)
              if c is not None and str(c).strip()]
    return codigos, plazos, True


def _leer_recepciones(frame: pd.DataFrame) -> tuple[list[tuple], list[PlazoDeclarado], bool]:
    """Pares de fechas y plazos declarados, con el mismo filtro de proveedor que ``to_deliveries``."""
    mapa = detect_columns(frame, required=RECEIPT_REQUIRED, optional=RECEIPT_OPTIONAL)
    if mapa.unmatched_required:
        raise ValueError("a las recepciones les faltan columnas: " + ", ".join(mapa.unmatched_required))
    columnas = mapa.mapping
    ordenes, recepciones = _parse_dates(frame[columnas["order_date"]]), _parse_dates(frame[columnas["receipt_date"]])
    declarado = columnas.get("lead_time_days")
    fechas: list[tuple] = []
    plazos: list[PlazoDeclarado] = []
    for i in frame.index:
        proveedor = _proveedor(frame.at[i, columnas["supplier"]])
        if proveedor is None:
            continue
        if not (pd.isna(ordenes.loc[i]) or pd.isna(recepciones.loc[i])):
            fechas.append((ordenes.loc[i].date(), recepciones.loc[i].date()))
        if declarado is not None:
            plazos.append(PlazoDeclarado(clave=proveedor, dias=_plazo(frame.at[i, declarado]),
                                         origen="recepciones", proveedor=proveedor))
    return fechas, plazos, declarado is not None


def _solo_estos(demanda: pd.DataFrame, skus: set[str]) -> pd.DataFrame:
    """Las filas de demanda de esos SKU, cruzadas por la clave plegada del cockpit."""
    columna = detect_columns(demanda).mapping.get("product_id")
    if columna is None:
        raise ValueError("a la demanda le falta la columna de producto")
    return demanda[demanda[columna].map(plegar_codigo).isin(skus)]


def _plata_de_la_brecha(recepciones: pd.DataFrame, demanda: pd.DataFrame | None,
                        skus: set[str]) -> tuple[Dato, Dato, list[str]]:
    """Caja liberable y exposicion de los SKU con brecha material, con ``run_gap_value`` sin tocarlo.

    Solo esos SKU: es la plata de la brecha que el Pre-Flight senala, y el motor corre un
    pronostico con backtest por SKU (~1 s cada uno en esta maquina), asi que sobre todo el
    catalogo no entraria en minutos. Sobre :data:`MAX_SKU_BRECHA` no se corre y se dice.
    """
    if demanda is None:
        return SIN_MEDIR, SIN_MEDIR, ["falta el historial de demanda (con costo unitario) para ponerlo en plata"]
    if not skus:
        return Dato(0.0, MEDIDO), Dato(0.0, MEDIDO), []
    if len(skus) > MAX_SKU_BRECHA:
        return SIN_MEDIR, SIN_MEDIR, [f"la brecha toca {len(skus)} SKU y el Pre-Flight pone en plata hasta "
                                      f"{MAX_SKU_BRECHA}; sobre más se mide aparte, con la brecha de plazo del embudo"]
    try:
        brecha = run_gap_value(recepciones, _solo_estos(demanda, skus))
    except ValueError as exc:
        return SIN_MEDIR, SIN_MEDIR, [f"la demanda no se pudo leer: {exc}"]
    if not brecha.ok:
        return SIN_MEDIR, SIN_MEDIR, ["la brecha en plata no pasó su control de calidad: " + "; ".join(brecha.qa_issues[:2])]
    return Dato(brecha.cash_release, MEDIDO), Dato(brecha.exposure, MEDIDO), []


def _brecha(recepciones: pd.DataFrame, demanda: pd.DataFrame | None) -> BrechaPlazo:
    """N6b: proveedores con plazo observado a 10 % o mas del declarado, y la brecha en plata."""
    grupos, _descartes = to_deliveries(recepciones)
    puntajes = [score_supplier(prov, filas) for prov, filas in sorted(grupos.items()) if len(filas) >= MIN_DELIVERIES]
    comparables = [p for p in puntajes if relative_gap(p) is not None]
    con_brecha = [p for p in comparables if relative_gap(p) >= LEAD_TIME_GAP_MATERIAL]
    motivos: list[str] = []
    if not comparables:
        motivos.append(f"ningún proveedor junta {MIN_DELIVERIES} recepciones con plazo declarado")
    skus = {plegar_codigo(sku) for p in con_brecha for sku in p.skus_to_recalculate}
    if con_brecha and not skus:
        caja = exposicion = SIN_MEDIR
        motivos.append("las recepciones no traen código de producto: no se sabe qué SKU dimensionar de nuevo")
    else:
        caja, exposicion, faltan = _plata_de_la_brecha(recepciones, demanda, skus)
        motivos += faltan
    return BrechaPlazo(evaluados=len(comparables), con_brecha=len(con_brecha),
                       muestras=tuple(p.supplier for p in con_brecha), caja_liberable=caja,
                       exposicion=exposicion, motivos=tuple(motivos))


# -- el informe ------------------------------------------------------------------------------


def archivo_stock(ruta: Path, payload: dict) -> ArchivoLeido:
    """El archivo de stock tal como entro: nombre, huella SHA-256, filas leidas y lo que quedo afuera."""
    filas = len(payload["rows"]) + payload["n_skipped_rows"] + payload.get("n_total_rows", 0)
    return ArchivoLeido("stock", ruta.name, _huella(ruta), filas, _nota_stock(payload))


def informe_desde_payload(payload: dict, *, cover_periods: float = 8.0, order_up_to_factor: float = 2.0,
                          archivo: ArchivoLeido | None = None) -> InformePreflight:
    """El Pre-Flight de una planilla ya leida (el cockpit la lee en ``/intake``): solo el stock."""
    return armar_informe(
        _pares(payload, cover_periods, order_up_to_factor) if not payload.get("bloqueos") else [],
        politica=_politica(payload.get("mode"), cover_periods, order_up_to_factor),
        parametros={"cover_periods": cover_periods, "order_up_to_factor": order_up_to_factor},
        archivos=[archivo] if archivo is not None else [], bloqueos=payload.get("bloqueos", ()),
    )


def run_preflight(
    planilla: str | Path,
    *,
    maestro: str | Path | None = None,
    recepciones: str | Path | None = None,
    demanda: str | Path | None = None,
    cover_periods: float = 8.0,
    order_up_to_factor: float = 2.0,
    techo_plazo_dias: float = 365.0,
    umbral_modal: float = 0.80,
) -> InformePreflight:
    """El Pre-Flight completo. Cada archivo que no llega deja su clase sin evaluar, y lo dice."""
    ruta = _abrir(planilla)
    payload = leer_stock(ruta)
    archivos = [archivo_stock(ruta, payload)]
    codigos = None
    plazos: list[PlazoDeclarado] = []
    hay_plazos = False
    if maestro is not None:
        ruta_m = _abrir(maestro)
        codigos, plazos_m, con_columna = _leer_maestro(ruta_m)
        plazos += plazos_m
        hay_plazos |= con_columna
        archivos.append(ArchivoLeido("maestro", ruta_m.name, _huella(ruta_m), len(codigos)))
    fechas = brecha = None
    tabla_demanda = None
    if demanda is not None:
        ruta_d = _abrir(demanda)
        tabla_demanda = _tabla(ruta_d, texto=False)
    if recepciones is not None:
        ruta_r = _abrir(recepciones)
        tabla = _tabla(ruta_r, texto=False)
        fechas, plazos_r, con_columna = _leer_recepciones(tabla)
        plazos += plazos_r
        hay_plazos |= con_columna
        brecha = _brecha(tabla, tabla_demanda) if con_columna else None
        archivos.append(ArchivoLeido("recepciones", ruta_r.name, _huella(ruta_r), len(tabla)))
    if tabla_demanda is not None:
        archivos.append(ArchivoLeido("demanda", ruta_d.name, _huella(ruta_d), len(tabla_demanda)))
    return armar_informe(
        _pares(payload, cover_periods, order_up_to_factor) if not payload["bloqueos"] else [],
        politica=_politica(payload["mode"], cover_periods, order_up_to_factor),
        parametros={"cover_periods": cover_periods, "order_up_to_factor": order_up_to_factor},
        archivos=archivos, codigos_maestro=codigos, fechas=fechas, plazos=plazos if hay_plazos else None,
        brecha=brecha, techo_plazo_dias=techo_plazo_dias, umbral_modal=umbral_modal, bloqueos=payload["bloqueos"],
    )
