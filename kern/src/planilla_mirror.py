"""El espejo de calidad de una planilla: que leyo el motor y que dejo afuera.

No calcula nada del negocio. Junta lo que ya saben tres piezas y lo deja contado:

* ``jobs/excel_replenishment_job.prepare``: hoja, fila de encabezado, columnas y
  las filas que entraron al plan (el ``payload`` que recibe este modulo);
* ``src/excel_hygiene``: fila TOTAL, celdas combinadas, columnas vacias;
* ``src/sanitize.defuse_formula``: texto con forma de formula.

Y agrega lo que solo se ve mirando la celda: si un codigo esta guardado como
texto o como numero. Los ceros a la izquierda de un numero son formato de Excel,
no dato, y ningun lector los puede recuperar.

Regla del modulo, heredada de ``excel_hygiene``: lo que no entra al plan se
cuenta y se declara. Un control en cero tambien se muestra.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

import pandas as pd
from openpyxl import load_workbook
from openpyxl.utils import column_index_from_string

from src.excel_hygiene import is_total_label, read_clean_table
from src.sanitize import defuse_formula

STATE_OK, STATE_NOTE, STATE_ALERT = "ok", "aviso", "alerta"

_ROLE_ORDER = ("sku", "stock", "rop", "demand", "cost", "on_order", "order")
#: Encabezados que suelen nombrar al producto. Solo para MOSTRAR la fila: el motor
#: no planifica con este texto.
_NAME_CANDIDATES = ("descripcion", "description", "nombre", "name", "detalle", "glosa", "articulo", "producto")
_PADDED_NUMBER_FORMAT = re.compile(r"^0{2,}$")
#: ``=APP|tema!item``: la forma de una llamada DDE a otro programa.
_DDE_FORMULA = re.compile(r"^=\s*[\w.]+\|")
_MAX_CELLS = 12


@dataclass(frozen=True)
class MirrorCheck:
    """Un control del espejo: cuantas veces aparece el defecto y que se hizo con el."""

    key: str
    label: str
    count: int
    state: str
    detail: str
    cells: tuple[str, ...] = ()


@dataclass(frozen=True)
class ColumnBinding:
    """Que columna de la planilla del cliente es cada campo del motor."""

    role: str
    letter: str
    header: str


@dataclass(frozen=True)
class QualityMirror:
    filename: str
    sha256: str
    sheet: str
    header_row: int
    mode: str
    #: Filas con algun dato bajo el encabezado.
    data_rows: int
    #: Filas que el motor leyo como un codigo con stock numerico.
    plannable_rows: int
    columns: tuple[ColumnBinding, ...]
    checks: tuple[MirrorCheck, ...]
    #: Lo que una copia hecha con openpyxl puede no conservar igual.
    review_parts: dict = field(default_factory=dict)
    #: Fila de la hoja -> nombre del producto. Presentacion, no calculo.
    labels: dict = field(default_factory=dict)

    def check(self, key: str) -> MirrorCheck:
        for control in self.checks:
            if control.key == key:
                return control
        raise KeyError(key)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class _Scan:
    data_rows: int = 0
    total_labels: int = 0
    no_code: list[str] = field(default_factory=list)
    blank_signal: list[str] = field(default_factory=list)
    text_with_zeros: int = 0
    numeric_codes: list[str] = field(default_factory=list)
    padded_numeric: bool = False
    formula_like: list[str] = field(default_factory=list)
    formulas_no_value: list[str] = field(default_factory=list)
    formulas_dde: list[str] = field(default_factory=list)


def _fold(value: object) -> str:
    text = unicodedata.normalize("NFKD", str(value if value is not None else ""))
    return " ".join("".join(c for c in text if not unicodedata.combining(c)).lower().split())


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _scan_cells(row_values, row_raw, scan: _Scan) -> None:
    """Formulas y texto con forma de formula, celda por celda."""
    for cell, raw in zip(row_values, row_raw):
        if raw.data_type == "f":
            if cell.value is None:
                scan.formulas_no_value.append(cell.coordinate)
            if _DDE_FORMULA.match(str(raw.value)):
                scan.formulas_dde.append(cell.coordinate)
        elif isinstance(cell.value, str) and defuse_formula(cell.value) != cell.value:
            scan.formula_like.append(cell.coordinate)


def _scan_code(sku_cell, signal_value: object, scan: _Scan) -> None:
    """Como esta guardado el codigo de una fila que el motor leyo, y si trae su senal."""
    code = sku_cell.value
    if isinstance(code, str):
        text = code.strip()
        if len(text) > 1 and text.startswith("0"):
            scan.text_with_zeros += 1
    elif _is_number(code):
        scan.numeric_codes.append(sku_cell.coordinate)
        scan.padded_numeric = scan.padded_numeric or bool(_PADDED_NUMBER_FORMAT.match(sku_cell.number_format or ""))
    if not _is_number(signal_value):
        scan.blank_signal.append(sku_cell.coordinate)


def _scan_sheet(ws, ws_raw, payload: dict) -> _Scan:
    columns, header_row = payload["columns"], payload["header_row"]
    signal = columns.get("demand") if payload["mode"] == "demand-cover" else columns.get("rop")
    at = {role: column_index_from_string(letter) - 1 for role, letter in columns.items()}
    signal_at = column_index_from_string(signal) - 1 if signal else None
    read_rows = {row.row for row in payload["rows"]}
    # El tamano de la hoja se mide UNA vez. ``ws[fila]`` de openpyxl lo vuelve a medir
    # recorriendo todas las celdas: pedido por fila, el costo crece con el cuadrado.
    area = {
        "min_row": header_row + 1,
        "max_row": max(ws.max_row, ws_raw.max_row),
        "max_col": max(ws.max_column, ws_raw.max_column, *(index + 1 for index in at.values())),
    }
    scan = _Scan()
    rows = zip(ws.iter_rows(**area), ws_raw.iter_rows(**area))
    for r, (row, row_raw) in enumerate(rows, start=header_row + 1):
        if all(c.value is None for c in row_raw):
            continue
        scan.data_rows += 1
        _scan_cells(row, row_raw, scan)
        sku_cell = row[at["sku"]]
        if sku_cell.value is None:
            if _is_number(row[at["stock"]].value):
                scan.no_code.append(sku_cell.coordinate)
        elif is_total_label(sku_cell.value):
            scan.total_labels += 1
        elif r in read_rows:
            _scan_code(sku_cell, row[signal_at].value if signal_at is not None else None, scan)
    return scan


def _bindings(ws, payload: dict) -> tuple[ColumnBinding, ...]:
    columns, header_row = payload["columns"], payload["header_row"]
    return tuple(
        ColumnBinding(role, columns[role], str(ws[f"{columns[role]}{header_row}"].value))
        for role in _ROLE_ORDER
        if role in columns
    )


def _labels(ws, payload: dict) -> dict[int, str]:
    """Nombre del producto por fila, desde la primera columna sin rol que parezca una descripcion."""
    bound = set(payload["columns"].values())
    by_label = {
        _fold(cell.value): cell.column_letter
        for cell in reversed(ws[payload["header_row"]])
        if cell.value is not None and cell.column_letter not in bound
    }
    letter = next((by_label[name] for name in _NAME_CANDIDATES if name in by_label), None)
    if letter is None:
        return {}
    return {
        row.row: str(ws[f"{letter}{row.row}"].value).strip()
        for row in payload["rows"]
        if ws[f"{letter}{row.row}"].value is not None
    }


def _hygiene(path: Path, payload: dict) -> tuple[dict, str]:
    """Lo que saca ``excel_hygiene`` de la misma hoja. Si no puede leerla, lo dice."""
    header = payload["header_row"] - 1
    try:
        names = pd.read_excel(path, sheet_name=payload["sheet"], header=header, nrows=0).columns
        key = names[column_index_from_string(payload["columns"]["sku"]) - 1]
        table = read_clean_table(path, key_column=key, sheet=payload["sheet"], header_row=header)
    except Exception as exc:  # noqa: BLE001 - cualquier falla de lectura se declara, no se traga
        return {}, f"{type(exc).__name__}: {exc}"
    return {
        "totals": table.dropped.get("fila_de_total", 0),
        "filled": dict(table.filled),
        "dropped_columns": table.dropped_columns,
    }, ""


def _review_parts(path: Path) -> dict[str, int]:
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
    return {
        "macros": sum(1 for n in names if n.endswith("vbaProject.bin")),
        "graficos": sum(1 for n in names if n.startswith("xl/charts/chart")),
        "imagenes": sum(1 for n in names if n.startswith("xl/media/")),
        "tablas_dinamicas": sum(1 for n in names if n.startswith("xl/pivotTables/pivotTable")),
    }


def _check(key: str, label: str, count: int, detail: str, *, cells=(), state: str = STATE_NOTE) -> MirrorCheck:
    if count == 0:
        return MirrorCheck(key, label, 0, STATE_OK, "Ninguna.")
    return MirrorCheck(key, label, count, state, detail, tuple(cells)[:_MAX_CELLS])


def _checks(scan: _Scan, hygiene: dict, hygiene_error: str, payload: dict) -> tuple[MirrorCheck, ...]:
    totals = hygiene.get("totals", scan.total_labels)
    unlabeled_totals = max(0, totals - scan.total_labels)
    filled = hygiene.get("filled", {})
    empty_columns = hygiene.get("dropped_columns", ())
    signal = "la demanda" if payload["mode"] == "demand-cover" else "el punto de reorden"
    merged_detail = ", ".join(f"{name} ({n})" for name, n in filled.items())
    checks = [
        _check("filas_total", "Filas de cierre (TOTAL, subtotal)", totals,
               "No son un producto: quedan fuera del plan."),
        _check("filas_sin_codigo", "Filas con stock y sin código", max(0, len(scan.no_code) - unlabeled_totals),
               "Tienen stock pero ningún código: el plan no las incluye.", cells=scan.no_code),
        _check("stock_no_numerico", "Códigos con stock no numérico", payload["n_skipped_rows"],
               "El stock no es un número (texto, o fórmula sin valor guardado): quedan fuera del plan."),
        _check("sin_senal", "Códigos sin señal de planificación", len(scan.blank_signal),
               f"Falta {signal}: no se planifican.", cells=scan.blank_signal),
        _check("celdas_combinadas", "Celdas combinadas", sum(filled.values()),
               f"Columnas: {merged_detail}. Una fila que hereda su código de una celda combinada "
               "no tiene código propio."),
        _check("columnas_vacias", "Columnas vacías sin nombre", len(empty_columns),
               "Sin encabezado ni datos: se ignoran."),
        MirrorCheck("codigos_con_ceros", "Códigos de texto con ceros a la izquierda", scan.text_with_zeros,
                    STATE_OK, "Se leen completos, con sus ceros." if scan.text_with_zeros else "Ninguno."),
        _check("codigos_numericos", "Códigos guardados como número", len(scan.numeric_codes),
               "En Excel se ven con ceros, pero el valor guardado es un número y Kern lo lee sin ellos. "
               "Los ceros de un número son formato: guardá la columna como texto."
               if scan.padded_numeric else "Se leen tal como están guardados.",
               cells=scan.numeric_codes, state=STATE_ALERT if scan.padded_numeric else STATE_NOTE),
        _check("texto_con_forma_de_formula", "Texto con forma de fórmula", len(scan.formula_like),
               "Empieza con = + - o @. No se ejecuta: en el gemelo se escribe neutralizado.",
               cells=scan.formula_like),
        _check("formulas_sin_valor", "Fórmulas sin valor guardado", len(scan.formulas_no_value),
               "El archivo no trae su resultado: Kern las ve vacías. Abrí y guardá la planilla en Excel.",
               cells=scan.formulas_no_value),
        _check("formulas_dde", "Fórmulas que llaman a otro programa (DDE)", len(scan.formulas_dde),
               "Kern no ejecuta fórmulas. Revisá el archivo antes de abrirlo en Excel.",
               cells=scan.formulas_dde, state=STATE_ALERT),
    ]
    if hygiene_error:
        checks.append(MirrorCheck("higiene", "Motor de higiene", 1, STATE_ALERT,
                                  f"No pudo leer la hoja ({hygiene_error}): los conteos de combinadas y "
                                  "columnas vacías no están disponibles."))
    return tuple(checks)


def build_mirror(path: str | Path, payload: dict) -> QualityMirror:
    """El espejo de ``path`` segun lo que ``prepare`` devolvio en ``payload``. No escribe nada."""
    path = Path(path)
    values = load_workbook(path, data_only=True)
    raw = load_workbook(path, data_only=False)
    try:
        ws = values[payload["sheet"]]
        scan = _scan_sheet(ws, raw[payload["sheet"]], payload)
        columns = _bindings(ws, payload)
        labels = _labels(ws, payload)
    finally:
        values.close()
        raw.close()
    hygiene, hygiene_error = _hygiene(path, payload)
    return QualityMirror(
        filename=payload["filename"],
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        sheet=payload["sheet"],
        header_row=payload["header_row"],
        mode=payload["mode"],
        data_rows=scan.data_rows,
        plannable_rows=len(payload["rows"]),
        columns=columns,
        checks=_checks(scan, hygiene, hygiene_error, payload),
        review_parts=_review_parts(path),
        labels=labels,
    )
