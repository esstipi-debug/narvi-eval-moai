"""Planillas de muestra del cockpit: entradas sinteticas, fijas y sin azar.

Las tres se arman con openpyxl cada vez que se piden. Sus cantidades son una
ENTRADA de demostracion escrita a mano, y lo dicen. Lo que el cockpit muestra
sale de pasarlas por el motor (``jobs/excel_replenishment_job``), igual que una
planilla subida: ningun resultado vive en este archivo.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from openpyxl import Workbook

_TEXT_FORMAT = "@"


@dataclass(frozen=True)
class Sample:
    id: str
    title: str
    description: str
    filename: str
    build: Callable[[Path], Path]


def _as_text(ws, column: str, first_row: int) -> None:
    """Marca como texto los codigos que ya son cadenas, para que Excel no los 'corrija'."""
    for row in range(first_row, ws.max_row + 1):
        cell = ws[f"{column}{row}"]
        if isinstance(cell.value, str):
            cell.number_format = _TEXT_FORMAT


# codigo, descripcion, stock, punto de reorden, en transito, costo unitario
_REPUESTOS = (
    ("00412", "Motor trifásico 1/2 HP", 4, 6, 0, 185.0),
    ("00455", "Motor trifásico 1 HP", 2, 4, 0, 240.0),
    ("00891", "Filtro hidráulico serie B", 310, 60, 0, 14.5),
    ("01004", "Rodamiento 6204-2RS", 110, 300, 0, 8.2),
    ("01011", "Rodamiento 6205-2RS", 95, 250, 200, 9.1),
    ("00122", "Correa en V A-42", 68, 90, 0, 18.0),
    ("00205", "Sensor inductivo M12", 34, 20, 0, 42.0),
    ("00319", "Válvula solenoide 24 V", 18, 30, 0, 65.0),
    ("00560", "Contactor 3P 25 A", 12, 25, 10, 38.0),
    ("00777", "Sello mecánico 35 mm", 0, 8, 0, 120.0),
    ("00903", "Acople flexible L-100", 40, 15, 0, 27.5),
    ("01250", "Grasa litio EP2 18 kg", 9, 12, 0, 96.0),
)


def _build_repuestos(path: Path) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "Stock"
    ws.append(["Codigo", "Descripcion", "Stock", "Punto Reorden", "En transito", "Costo Unitario"])
    for fila in _REPUESTOS:
        ws.append(list(fila))
    _as_text(ws, "A", 2)
    wb.save(path)
    return path


_FORMULA_TEXT = "=CMD|' /C calc'!A0"

# fila -> (familia o None, codigo, descripcion, stock, punto de reorden, costo)
_TRAMPAS = {
    5: ("Motores", "00412", "Motor trifásico 1/2 HP", 4, 6, 185.0),
    6: (None, "00455", "Motor trifásico 1 HP", 2, 4, 240.0),
    7: (None, 7731, "Motor monofásico 1/4 HP", 9, 5, 130.0),  # codigo guardado como numero
    8: ("Rodamientos", "01004", "Rodamiento 6204-2RS", 110, 300, 8.2),
    9: (None, "01011", _FORMULA_TEXT, 95, 250, 9.1),  # texto con forma de formula
    10: (None, "01020", "Rodamiento 6206-2RS", "=E5+E6", 120, 11.0),  # formula sin valor guardado
    # la fila 11 queda en blanco: separador
    12: ("Transmisión", "00122", "Correa en V A-42", 68, 90, 18.0),
    13: (None, "00130", "-10% dto. proveedor: Correa en V B-60", 40, None, 21.0),  # sin punto de reorden
    14: (None, None, "Polea 2 canales (sin codificar)", 15, 10, 33.0),  # stock sin codigo
    15: (None, "00777", "Sello mecánico 35 mm", 0, 8, 120.0),
    16: ("Eléctrico", "00319", "Válvula solenoide 24 V", 18, 30, 65.0),
    17: (None, "00560", "Contactor 3P 25 A", 12, 25, 38.0),
    18: (None, "00205", "Sensor inductivo M12", 34, 20, 42.0),
}
_TRAMPAS_MERGES = ("B5:B7", "B8:B10", "B12:B15", "B16:B18")
_TRAMPAS_TOTAL_ROW = 19


def _build_trampas(path: Path) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "Inventario Bodega"
    ws["B1"] = "INVENTARIO BODEGA CENTRAL"
    ws["B2"] = "Corte: semana 45"
    # La columna A queda vacia y sin nombre, como en tantas planillas con margen.
    for letra, titulo in zip("BCDEFG", ("Familia", "Código", "Descripción", "Stock", "Punto de Reorden", "Costo")):
        ws[f"{letra}4"] = titulo
    for fila, (familia, codigo, descripcion, stock, reorden, costo) in _TRAMPAS.items():
        ws[f"B{fila}"] = familia
        ws[f"C{fila}"] = codigo
        ws[f"D{fila}"] = descripcion
        ws[f"E{fila}"] = stock
        ws[f"F{fila}"] = reorden
        ws[f"G{fila}"] = costo
    ws["C7"].number_format = "00000"  # en Excel se ve 07731; el valor guardado es 7731
    ws["D9"].data_type = "s"  # texto que EMPIEZA con '=': no es una formula viva
    for rango in _TRAMPAS_MERGES:
        ws.merge_cells(rango)
    filas = _TRAMPAS.values()
    ws[f"C{_TRAMPAS_TOTAL_ROW}"] = "TOTAL"
    ws[f"E{_TRAMPAS_TOTAL_ROW}"] = sum(f[3] for f in filas if isinstance(f[3], (int, float)))
    ws[f"F{_TRAMPAS_TOTAL_ROW}"] = sum(f[4] for f in filas if isinstance(f[4], (int, float)))
    _as_text(ws, "C", 5)
    wb.save(path)
    return path


# sku, descripcion, existencias, demanda semanal, costo unitario, por recibir
_COBERTURA = (
    ("EL-1001", "Variador de frecuencia 5,5 kW", 6, 3, 890.0, 4),
    ("EL-1002", "Variador de frecuencia 11 kW", 2, 2, 2150.0, 0),
    ("EL-2001", "PLC compacto 24 E/S", 5, 1.5, 620.0, 0),
    ("EL-2002", "Fuente 24 V 10 A", 30, 6, 85.0, 12),
    ("EL-3001", "Guardamotor 6-10 A", 55, 4, 48.0, 0),
    ("EL-3002", "Relé térmico 9-13 A", 8, 5, 36.0, 0),
    ("EL-4001", "Cable de control 4x1,5 mm (rollo 100 m)", 3, 2.5, 210.0, 0),
    ("EL-4002", "Botonera doble con piloto", 12, 3, 22.0, 0),
)


def _build_cobertura(path: Path) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "Plan"
    ws["A1"] = "PLAN DE COMPRAS - LÍNEA ELÉCTRICA"
    for col, titulo in enumerate(
        ("SKU", "Descripción", "Existencias", "Demanda Semanal", "Costo Unitario", "Por recibir"), 1
    ):
        ws.cell(row=2, column=col, value=titulo)
    for fila in _COBERTURA:
        ws.append(list(fila))
    _as_text(ws, "A", 3)
    wb.save(path)
    return path


SAMPLES: tuple[Sample, ...] = (
    Sample(
        id="repuestos",
        title="Repuestos industriales",
        description="Entrada sintética: 12 repuestos con punto de reorden, stock en tránsito y costo. Sin defectos.",
        filename="repuestos_muestra.xlsx",
        build=_build_repuestos,
    ),
    Sample(
        id="trampas",
        title="Planilla con trampas",
        description=(
            "Entrada sintética con los defectos de una planilla real: fila TOTAL, celdas combinadas, "
            "un código guardado como número, texto con forma de fórmula y filas incompletas."
        ),
        filename="planilla_con_trampas.xlsx",
        build=_build_trampas,
    ),
    Sample(
        id="cobertura",
        title="Plan sobre el umbral",
        description=(
            "Entrada sintética por cobertura de demanda: 8 ítems eléctricos cuyo plan supera el "
            "umbral financiero y no se puede firmar con un clic."
        ),
        filename="plan_electrico.xlsx",
        build=_build_cobertura,
    ),
)

_BY_ID = {s.id: s for s in SAMPLES}


def build_sample(sample_id: str, dest_dir: str | Path) -> Path:
    """Escribe la muestra ``sample_id`` en ``dest_dir`` y devuelve su ruta. ``KeyError`` si no existe."""
    sample = _BY_ID[sample_id]
    return sample.build(Path(dest_dir) / sample.filename)
