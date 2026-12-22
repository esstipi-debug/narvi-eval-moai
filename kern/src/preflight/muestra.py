"""Una muestra sucia con semilla para el Pre-Flight: stock, maestro, recepciones y demanda.

Sintetica, sin datos de nadie. Trae a proposito un defecto de cada clase: stock negativo,
costos vacios y en cero, codigos sin ficha en los dos sentidos, recepciones antes de su orden,
plazos imposibles y el mismo plazo copiado en casi todos los proveedores, con un proveedor que
entrega bastante mas tarde de lo que declara. La misma semilla da los mismos archivos, byte a
byte.

``filas`` escala solo el archivo de stock -- que es lo que se mide en tiempo --; recepciones y
demanda quedan en los primeros SKU (:data:`MAX_SKU_RECEPCIONES`, :data:`MAX_SKU_DEMANDA`).
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
from openpyxl import Workbook

MAX_SKU_RECEPCIONES = 300
MAX_SKU_DEMANDA = 150
SEMANAS_DEMANDA = 26
#: Seis proveedores: cinco declaran 30 dias (el plazo copiado) y uno 45. El P02 entrega tarde.
PLAZO_DECLARADO = {"P01": 30.0, "P02": 30.0, "P03": 30.0, "P04": 30.0, "P05": 30.0, "P06": 45.0}
_RETRASO = {"P02": 1.6}
_INICIO = date(2025, 1, 6)
ENCABEZADO_STOCK = ("Codigo", "Stock", "Demanda Semanal", "Costo Unitario", "En transito")


def _stock(rng: np.random.Generator, codigos: list[str]) -> pd.DataFrame:
    n = len(codigos)
    stock = rng.integers(0, 301, n).astype(float)
    negativos = rng.random(n) < 0.08
    stock[negativos] = -rng.integers(1, 61, int(negativos.sum()))
    demanda = rng.integers(1, 41, n).astype(object)
    demanda[rng.random(n) < 0.05] = None
    costo = (rng.integers(100, 90_001, n) / 100).astype(object)
    costo[rng.random(n) < 0.04] = None
    costo[rng.random(n) < 0.02] = 0.0
    en_camino = rng.integers(1, 51, n).astype(object)
    en_camino[rng.random(n) >= 0.30] = None
    return pd.DataFrame(dict(zip(ENCABEZADO_STOCK, (codigos, stock, demanda, costo, en_camino), strict=True)))


def _maestro(rng: np.random.Generator, codigos: list[str]) -> pd.DataFrame:
    n = len(codigos)
    proveedores = [sorted(PLAZO_DECLARADO)[i] for i in rng.integers(0, len(PLAZO_DECLARADO), n)]
    plazos: list[object] = [PLAZO_DECLARADO[p] for p in proveedores]
    for i in np.flatnonzero(rng.random(n) < 0.02):
        plazos[i] = ("0", "-5", "999", "30 dias")[int(rng.integers(0, 4))]
    filas = pd.DataFrame({"sku": codigos, "proveedor": proveedores, "lead_time_days": plazos})
    sin_ficha = rng.random(n) < 0.03  # estan en el stock y no en el maestro
    extra = pd.DataFrame({"sku": [f"SKU-9{i:04d}" for i in range(max(1, n // 50))], "proveedor": "P06",
                          "lead_time_days": 45.0})
    return pd.concat([filas[~sin_ficha], extra], ignore_index=True)


def _recepciones(rng: np.random.Generator, maestro: pd.DataFrame) -> pd.DataFrame:
    filas = []
    con_plazo = maestro[maestro["sku"].str.startswith("SKU-0")].head(MAX_SKU_RECEPCIONES)
    for sku, proveedor in zip(con_plazo["sku"], con_plazo["proveedor"], strict=True):
        declarado = PLAZO_DECLARADO[proveedor]
        for _ in range(3):
            orden = _INICIO + timedelta(days=int(rng.integers(0, 300)))
            dias = int(round(declarado * _RETRASO.get(proveedor, 1.0) + rng.normal(0, 3)))
            if rng.random() < 0.03:
                dias = -int(rng.integers(1, 20))  # recepcion antes de su orden
            filas.append((f"OC-{len(filas) + 1:05d}", proveedor, sku, orden.isoformat(),
                          (orden + timedelta(days=dias)).isoformat(), declarado))
    return pd.DataFrame(filas, columns=["po_id", "supplier", "product_id", "order_date", "receipt_date",
                                        "declared_lead_time_days"])


def _demanda(rng: np.random.Generator, stock: pd.DataFrame, maestro: pd.DataFrame) -> pd.DataFrame:
    plazo = dict(zip(maestro["sku"], maestro["proveedor"], strict=True))
    filas = []
    for _, fila in stock.head(MAX_SKU_DEMANDA).iterrows():
        media = float(fila["Demanda Semanal"] or 10)
        costo = fila["Costo Unitario"] if fila["Costo Unitario"] else 10.0
        lead = PLAZO_DECLARADO.get(plazo.get(fila["Codigo"], "P06"), 30.0)
        for semana in range(SEMANAS_DEMANDA):
            cantidad = max(0, int(round(rng.normal(media, media * 0.3))))
            filas.append(((_INICIO + timedelta(weeks=semana)).isoformat(), fila["Codigo"], cantidad, costo, lead))
    return pd.DataFrame(filas, columns=["date", "product_id", "quantity", "unit_cost", "lead_time_days"])


def _escribir_xlsx(frame: pd.DataFrame, ruta: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Stock"
    ws.append(list(frame.columns))
    for fila in frame.itertuples(index=False):
        ws.append([None if (v is None or (isinstance(v, float) and np.isnan(v))) else v for v in fila])
    for celda in ws["A"][1:]:
        celda.number_format = "@"  # los codigos son texto
    wb.save(ruta)


def generar_muestra(destino: str | Path, *, filas: int = 200, semilla: int = 7,
                    formato: str = "csv") -> dict[str, Path]:
    """Escribe los cuatro archivos en ``destino`` y devuelve sus rutas por papel."""
    if filas < 1:
        raise ValueError("la muestra necesita al menos una fila")
    if formato not in ("csv", "xlsx"):
        raise ValueError(f"formato desconocido: {formato!r} (csv o xlsx)")
    rng = np.random.default_rng(semilla)
    destino = Path(destino)
    destino.mkdir(parents=True, exist_ok=True)
    codigos = [f"SKU-{i:05d}" for i in range(1, filas + 1)]
    stock = _stock(rng, codigos)
    maestro = _maestro(rng, codigos)
    rutas = {"stock": destino / f"stock.{formato}", "maestro": destino / "maestro.csv",
             "recepciones": destino / "recepciones.csv", "demanda": destino / "demanda.csv"}
    if formato == "xlsx":
        _escribir_xlsx(stock, rutas["stock"])
    else:
        stock.to_csv(rutas["stock"], index=False)
    maestro.to_csv(rutas["maestro"], index=False)
    _recepciones(rng, maestro).to_csv(rutas["recepciones"], index=False)
    _demanda(rng, stock, maestro).to_csv(rutas["demanda"], index=False)
    return rutas
