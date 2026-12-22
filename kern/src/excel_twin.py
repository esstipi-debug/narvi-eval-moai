"""El libro gemelo ``.narvi.xlsx``: la planilla del cliente mas cuatro hojas al lado.

Es un archivo APARTE. Conserva las hojas del cliente como estaban y agrega al
final:

* ``Narvi_Datos``: la tabla normalizada, con los nombres del motor;
* ``Narvi_Propuesta``: antes / motor / propuesto / diferencia / motivo, con
  formulas nativas que apuntan a la planilla original y recalculan la regla
  dentro de Excel, al lado del numero que calculo Kern;
* ``Narvi_Calidad``: el espejo de calidad (``src/planilla_mirror``);
* ``Narvi_Mapa``: que columna del cliente es cada campo, los parametros del plan
  y el cambio preparado.

Dos garantias, las dos por construccion: no lleva macros (se guarda como
``.xlsx`` y sin ``keep_vba``), y todo texto que viene del cliente o de una
persona pasa por ``defuse_formula`` antes de tocar una celda.

Limite declarado: la copia se hace con openpyxl. Conserva valores, formulas,
formatos y celdas combinadas; graficos, imagenes y tablas dinamicas pueden no
quedar identicos, y por eso se cuentan en ``Narvi_Calidad``.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table

from src.connectors.excel import ExcelWritebackError
from src.deliverable import DEFAULT_BRANDING, Branding
from src.sanitize import defuse_formula

_BRAND_PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{1,18}$")
_BRAND_SUFFIX_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,23}$")
_HEX_COLOR_RE = re.compile(r"^[0-9A-Fa-f]{6}$")


@dataclass(frozen=True)
class TwinBrand:
    """Perfil de marca blanca para el libro gemelo sin alterar fórmulas ni estructura."""

    prefix: str = "Narvi"
    file_suffix: str = "narvi"
    engine_label: str = "kern"
    column_label: str = "campo_kern"
    tab_color: str = "4F46E5"

    def __post_init__(self) -> None:
        if not _BRAND_PREFIX_RE.fullmatch(self.prefix):
            raise ValueError(f"prefix inválido para hojas Excel: {self.prefix!r}")
        if not _BRAND_SUFFIX_RE.fullmatch(self.file_suffix):
            raise ValueError(f"file_suffix inválido: {self.file_suffix!r}")
        if not self.engine_label or not self.engine_label.strip():
            raise ValueError("engine_label debe ser no vacío")
        if not self.column_label or not self.column_label.strip():
            raise ValueError("column_label debe ser no vacío")
        if not _HEX_COLOR_RE.fullmatch(self.tab_color):
            raise ValueError(f"tab_color debe ser hex RGB de 6 dígitos: {self.tab_color!r}")

    @property
    def sheet_names(self) -> tuple[str, str, str, str]:
        return (
            f"{self.prefix}_Datos",
            f"{self.prefix}_Propuesta",
            f"{self.prefix}_Calidad",
            f"{self.prefix}_Mapa",
        )

    @property
    def table_name(self) -> str:
        return f"{self.prefix}Datos"

    @property
    def engine_slug(self) -> str:
        ascii_label = unicodedata.normalize("NFKD", self.engine_label).encode("ascii", "ignore").decode("ascii")
        slug = re.sub(r"[^a-z0-9]+", "_", ascii_label.strip().lower()).strip("_")
        return slug or "motor"

    @classmethod
    def from_branding(
        cls,
        branding: Branding,
        *,
        prefix: str | None = None,
        file_suffix: str | None = None,
        column_label: str | None = None,
    ) -> TwinBrand:
        """Deriva `TwinBrand` desde un `Branding` canónico aplicando validación fail-closed."""
        if branding == DEFAULT_BRANDING and prefix is None and file_suffix is None and column_label is None:
            return DEFAULT_TWIN_BRAND
        tab_color = branding.primary_color[1:].upper() if branding.primary_color else DEFAULT_TWIN_BRAND.tab_color
        clean_name = "".join(ch for ch in branding.name if unicodedata.category(ch) != "Cf").strip()
        engine_label = "kern" if clean_name.lower() == "kern" else clean_name
        resolved_col = column_label if column_label is not None else (
            "campo_kern" if engine_label == "kern" else "campo_modelo"
        )
        ascii_name = unicodedata.normalize("NFKD", clean_name).encode("ascii", "ignore").decode("ascii")
        tokens = re.findall(r"[A-Za-z0-9]+", ascii_name)
        resolved_prefix = (
            prefix if prefix is not None else "".join(tok[:1].upper() + tok[1:] for tok in tokens)[:18]
        )
        if not _BRAND_PREFIX_RE.fullmatch(resolved_prefix):
            raise ValueError(f"Branding {branding.name!r} no produce prefix Excel válido: {resolved_prefix!r}")
        resolved_suffix = (
            file_suffix if file_suffix is not None else "-".join(tok.lower() for tok in tokens)[:24].strip("-")
        )
        if not _BRAND_SUFFIX_RE.fullmatch(resolved_suffix):
            raise ValueError(f"Branding {branding.name!r} no produce file_suffix válido: {resolved_suffix!r}")
        return cls(
            prefix=resolved_prefix,
            file_suffix=resolved_suffix,
            engine_label=engine_label,
            column_label=resolved_col,
            tab_color=tab_color,
        )


DEFAULT_TWIN_BRAND = TwinBrand()
TWIN_SHEETS = DEFAULT_TWIN_BRAND.sheet_names
STATE_PROPOSED = "propuesto"
#: Donde viven los parametros que leen las formulas de ``Narvi_Propuesta``.
_CELL_COVER, _CELL_FACTOR = "Narvi_Mapa!$B$4", "Narvi_Mapa!$B$5"

_FILL = PatternFill("solid", fgColor="11141C")
_FILL_HEAD = PatternFill("solid", fgColor="0C0E14")
_FONT = Font(name="Segoe UI", size=10, color="F8FAFC")
_FONT_HEAD = Font(name="Consolas", size=9, bold=True, color="94A3B8")
_FONT_TITLE = Font(name="Segoe UI", size=11, bold=True, color="F8FAFC")
_BORDER = Border(bottom=Side(style="hair", color="2A2F3A"))
#: Columnas que heredan el fondo oscuro aunque no tengan datos (A..Z).
_STYLED_COLS = 26
#: Desde este ancho, la columna lleva texto largo y ajusta linea.
_WRAP_FROM_WIDTH = 60


@dataclass(frozen=True)
class TwinDecision:
    """En que quedo el plan cuando se genero el gemelo."""

    state: str = STATE_PROPOSED
    approved_by: str = ""
    at: str = ""
    signature: str = ""
    #: sku -> motivo que escribio la persona al ajustar o excluir la linea.
    reasons: dict = field(default_factory=dict)


@dataclass(frozen=True)
class TwinResult:
    path: Path
    sheets: tuple[str, ...]
    sha256: str
    #: Hojas ``Narvi_*`` que el archivo de origen ya traia y fueron reemplazadas.
    replaced_sheets: int


def twin_name(filename: str, *, brand: TwinBrand | None = None) -> str:
    """``planilla.xlsx`` -> ``planilla.narvi.xlsx`` (o ``planilla.<file_suffix>.xlsx``, sin macros)."""
    suffix = (brand or DEFAULT_TWIN_BRAND).file_suffix
    stem = Path(filename).stem
    marker = f".{suffix}"
    if stem.lower().endswith(marker):
        stem = stem[: -len(marker)]
    return f"{stem}.{suffix}.xlsx"


def fmt_number(value: float) -> str:
    """``1250`` -> ``1.250``; ``8.2`` -> ``8,2``. Punto de miles, coma decimal, sin ceros de sobra."""
    text = f"{value:,.2f}".rstrip("0").rstrip(".")
    return text.replace(",", "\x00").replace(".", ",").replace("\x00", ".")


def _position_text(line) -> str:
    n = fmt_number
    if line.on_order is None:
        return f"posición = stock {n(line.on_hand)} (la planilla no informa stock en tránsito)"
    return f"posición = stock + en tránsito: {n(line.on_hand)} + {n(line.on_order)} = {n(line.position)}"


def _conclusion(line, engine_qty: float, hold_reason: str) -> str:
    n = fmt_number
    if line.override_of is not None:
        verb = f"Pedir {n(line.restock_qty)}" if line.restock_qty > 0 else "No pedir"
        return f"{verb} (ajuste humano; el motor calculó {n(line.override_of)})"
    return f"Pedir {n(engine_qty)}" if engine_qty > 0 else f"No pedir: {hold_reason}"


def line_evidence(
    line,
    *,
    mode: str,
    cover_periods: float,
    order_up_to_factor: float,
    brand: TwinBrand | None = None,
) -> dict:
    """La regla que el motor aplico a ``line``, con sus numeros.

    Es texto, no calculo: cada cifra sale de la linea que devolvio
    ``excel_replenishment_job.run``. La unica derivada es la demanda en el modo de
    cobertura (objetivo / periodos), porque la linea guarda el objetivo.
    """
    active = brand or DEFAULT_TWIN_BRAND
    n = fmt_number
    pos, target = line.position, line.target
    engine_qty = line.restock_qty if line.override_of is None else line.override_of
    if line.trigger is None and mode == "demand-cover":
        rule = "cobertura-de-demanda"
        formula = "pedir = demanda × períodos de cobertura − posición (nunca menos de 0)"
        steps = [_position_text(line),
                 f"objetivo = demanda × cobertura: {n(target / cover_periods)} × {n(cover_periods)} = {n(target)}"]
        steps.append(f"pedir = {n(target)} − {n(pos)} = {n(engine_qty)}" if engine_qty > 0
                     else f"{n(pos)} ≥ {n(target)}")
        hold = f"la posición {n(pos)} cubre el objetivo {n(target)}"
    else:
        optimized = line.source == "kern_optimized"
        rule = (
            "politica-kern" if active.engine_label == "kern" else f"politica-{active.engine_slug}"
        ) if optimized else "punto-de-reorden"
        formula = "si posición < punto de reorden: pedir = objetivo − posición; si no, 0"
        steps = [_position_text(line)]
        if pos < line.trigger:
            engine_title = "Kern" if active.engine_label == "kern" else active.engine_label
            origin = (f"objetivo de la política calculada por {engine_title}" if optimized
                      else f"objetivo = {n(line.trigger)} × {n(order_up_to_factor)}")
            steps += [f"{n(pos)} < {n(line.trigger)} (punto de reorden)", f"{origin} = {n(target)}",
                      f"pedir = {n(target)} − {n(pos)} = {n(engine_qty)}"]
        else:
            steps.append(f"{n(pos)} ≥ {n(line.trigger)} (punto de reorden)")
        hold = f"la posición {n(pos)} no baja del punto de reorden {n(line.trigger)}"
    return {"rule": rule, "formula": formula, "steps": " · ".join(steps),
            "conclusion": _conclusion(line, engine_qty, hold)}


def _text(value: object) -> object:
    """Texto del cliente o de una persona, listo para una celda: nunca una formula viva."""
    return None if value is None else defuse_formula(str(value))


def _quote(sheet: str) -> str:
    return "'" + sheet.replace("'", "''") + "'"


def _dress(
    ws,
    widths: tuple[int, ...],
    *,
    header_rows: tuple[int, ...] = (1,),
    tab_color: str = DEFAULT_TWIN_BRAND.tab_color,
) -> None:
    """Tema oscuro para una hoja del gemelo: fondo, tipografia y lineas finas.

    Las celdas con datos llevan su estilo; el resto de la hoja lo hereda del estilo
    de la COLUMNA. Rellenar celdas vacias para oscurecer el fondo agrandaria el
    rango usado, y quien lea la hoja con otro programa veria filas de mas.
    """
    for row in ws.iter_rows(min_row=1, max_row=ws.max_row, max_col=ws.max_column):
        for cell in row:
            head = cell.row in header_rows
            wide = cell.column <= len(widths) and widths[cell.column - 1] >= _WRAP_FROM_WIDTH
            cell.fill = _FILL_HEAD if head else _FILL
            cell.font = _FONT_HEAD if head else _FONT
            cell.border = _BORDER
            cell.alignment = Alignment(vertical="top", wrap_text=wide and not head)
    for index in range(1, _STYLED_COLS + 1):
        column = ws.column_dimensions[get_column_letter(index)]
        column.width = widths[index - 1] if index <= len(widths) else 12
        column.fill = _FILL
        column.font = _FONT
    ws.sheet_properties.tabColor = tab_color.upper()
    ws.sheet_view.showGridLines = False


def _write_datos(ws, payload: dict, mirror, brand: TwinBrand = DEFAULT_TWIN_BRAND) -> None:
    ws.append(["fila_origen", "sku", "descripcion", "stock", "punto_reorden",
               "demanda_por_periodo", "costo_unitario", "en_transito"])
    # La fila se lleva con un contador: ``ws.max_row`` recorre todas las celdas de la
    # hoja, y leerlo por cada fila escrita vuelve cuadratico armar el gemelo.
    for index, row in enumerate(payload["rows"], start=2):
        ws.append([row.row, _text(row.sku), _text(mirror.labels.get(row.row)), row.on_hand,
                   row.reorder_point, row.demand_per_period, row.cost, row.on_order])
        ws.cell(row=index, column=2).number_format = "@"
    ws.add_table(Table(displayName=brand.table_name, ref=f"A1:H{len(payload['rows']) + 1}"))
    ws.freeze_panes = "A2"
    _dress(ws, (11, 16, 38, 12, 14, 20, 15, 13), tab_color=brand.tab_color)


def _recalc(i: int, mode: str, *, mapa_sheet: str = "Narvi_Mapa") -> str:
    position = f"(D{i}+N(E{i}))"
    cell_cover = _CELL_COVER if mapa_sheet == "Narvi_Mapa" else f"{mapa_sheet}!$B$4"
    cell_factor = _CELL_FACTOR if mapa_sheet == "Narvi_Mapa" else f"{mapa_sheet}!$B$5"
    if mode == "demand-cover":
        return f"=MAX(0,ROUND(F{i}*{cell_cover}-{position},1))"
    return f"=IF({position}<F{i},MAX(0,ROUND(F{i}*{cell_factor}-{position},1)),0)"


def _line_reason(line, report, decision: TwinDecision, brand: TwinBrand = DEFAULT_TWIN_BRAND) -> str:
    evidence = line_evidence(line, mode=report.mode, cover_periods=report.cover_periods,
                             order_up_to_factor=report.order_up_to_factor, brand=brand)
    text = f"{evidence['steps']} → {evidence['conclusion']}"
    if line.override_of is not None:
        text += f". Ajuste humano: {decision.reasons.get(line.sku) or 'sin motivo registrado'}"
    return text


def _write_propuesta(
    ws, payload: dict, report, mirror, decision: TwinDecision, brand: TwinBrand = DEFAULT_TWIN_BRAND
) -> None:
    ws.append(["sku", "descripcion", "celda_destino", "stock", "en_transito", "senal", "objetivo", "antes",
               "motor", "propuesto", "diferencia", "recalculo_excel", "coincide", "costo_unitario", "valor",
               "motivo", "estado"])
    cols, sheet = payload["columns"], payload["sheet"]
    signal = cols.get("demand") if report.mode == "demand-cover" else cols.get("rop")
    order = payload["order_col_letter"]
    rows = {row.sku: row.row for row in payload["rows"]}
    mapa_sheet = brand.sheet_names[3]
    for i, line in enumerate(report.lines, start=2):
        src = rows[line.sku]

        def ref(letter: str | None, src: int = src) -> str | None:
            return f"={_quote(sheet)}!{letter}{src}" if letter else None

        from_sheet = line.source == "client_sheet"
        ws.append([
            _text(line.sku), _text(mirror.labels.get(src)), _text(f"{sheet}!{order}{src}"),
            ref(cols["stock"]), ref(cols.get("on_order")), ref(signal) if from_sheet else line.trigger,
            line.target, ref(order) if payload["order_col_exists"] else None,
            line.restock_qty if line.override_of is None else line.override_of, line.restock_qty,
            f"=J{i}-N(H{i})",
            _recalc(i, report.mode, mapa_sheet=mapa_sheet) if from_sheet else None,
            f'=IF(ABS(L{i}-I{i})<=0.1,"OK","REVISAR")' if from_sheet else None,
            ref(cols.get("cost")), f"=J{i}*N(N{i})",
            _text(_line_reason(line, report, decision, brand)),
            decision.state if line.restock_qty > 0 else "sin pedido",
        ])
        ws.cell(row=i, column=1).number_format = "@"
    ws.freeze_panes = "C2"
    _dress(ws, (16, 34, 24, 10, 12, 10, 11, 9, 9, 11, 11, 15, 10, 14, 12, 90, 13), tab_color=brand.tab_color)


def _write_calidad(ws, mirror, replaced: int, brand: TwinBrand = DEFAULT_TWIN_BRAND) -> None:
    action_col = "que_hizo_kern" if brand.engine_label == "kern" else f"que_hizo_{brand.engine_slug}"
    ws.append(["control", "cantidad", "estado", action_col, "celdas"])
    for check in mirror.checks:
        detail = (
            check.detail
            if brand.engine_label == "kern"
            else re.sub(r"\bKern\b", lambda _m: brand.engine_label, check.detail)
        )
        ws.append([check.label, check.count, check.state, detail, ", ".join(check.cells)])
    # Encabezado, controles y una fila en blanco. Se cuenta a mano: una fila vacia
    # no mueve ``ws.max_row``, y con el, el titulo del bloque caia sobre el ultimo control.
    title_row = len(mirror.checks) + 3
    ws.cell(row=title_row, column=1, value="Archivo y copia")
    review = ", ".join(f"{name}: {count}" for name, count in mirror.review_parts.items())
    facts = (
        ("archivo", _text(mirror.filename)), ("sha256", mirror.sha256), ("hoja", _text(mirror.sheet)),
        ("fila_encabezado", mirror.header_row), ("filas_con_datos", mirror.data_rows),
        ("filas_leidas", mirror.plannable_rows), (f"hojas_{brand.file_suffix}_reemplazadas", replaced),
        ("revisar_en_la_copia", review),
    )
    for offset, (key, value) in enumerate(facts, start=1):
        ws.cell(row=title_row + offset, column=1, value=key)
        ws.cell(row=title_row + offset, column=2, value=value)
    ws.freeze_panes = "A2"
    _dress(ws, (40, 68, 10, 92, 30), header_rows=(1, title_row), tab_color=brand.tab_color)


def _write_mapa(
    ws,
    report,
    mirror,
    decision: TwinDecision,
    financial_threshold: float,
    brand: TwinBrand = DEFAULT_TWIN_BRAND,
) -> None:
    changeset = report.changeset
    rows: list[list[object]] = [
        ["Parámetros del plan"], [],
        ["parametro", "valor"],
        ["cobertura_periodos", report.cover_periods],
        ["factor_hasta_objetivo", report.order_up_to_factor],
        ["umbral_financiero", financial_threshold],
        ["modo", report.mode],
        [],
        ["Columnas de la planilla"],
        [_text(brand.column_label), "columna", "encabezado"],
        *[[c.role, c.letter, _text(c.header)] for c in mirror.columns],
        [],
        ["Cambio preparado"],
        ["clave", changeset.idempotency_key if changeset else "sin cambio"],
        ["huella_sha256", changeset.content_hash if changeset else ""],
        ["nivel", changeset.risk_tier if changeset else ""],
        ["estado", decision.state],
        ["aprobado_por", _text(decision.approved_by)],
        ["firma_hmac", decision.signature],
        ["fecha", decision.at],
    ]
    for row in rows:
        ws.append(row)
    titles = tuple(i for i, row in enumerate(rows, start=1) if len(row) == 1)
    _dress(ws, (26, 70, 30), header_rows=(3, 10), tab_color=brand.tab_color)
    for index in titles:
        ws.cell(row=index, column=1).font = _FONT_TITLE


def _atomic_save(wb, dest: Path, *, prefix: str = ".narvi-") -> None:
    """Guarda en un temporal y lo mueve: un destino bloqueado falla sin dejar restos."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=prefix, suffix=".xlsx")
    os.close(fd)
    try:
        wb.save(tmp_name)
        os.replace(tmp_name, dest)
    except PermissionError as exc:
        raise ExcelWritebackError(
            f"cannot write {dest.name}: the file appears to be open in Excel - "
            "close it and retry (nothing was changed)"
        ) from exc
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def build_twin(
    source: str | Path,
    dest: str | Path,
    *,
    payload: dict,
    report,
    mirror,
    decision: TwinDecision | None = None,
    financial_threshold: float = 50_000.0,
    brand: TwinBrand | None = None,
) -> TwinResult:
    """Escribe en ``dest`` el gemelo de ``source``. ``source`` no se modifica.

    ``payload`` y ``report`` son lo que devolvieron ``prepare`` y ``run`` de
    ``jobs/excel_replenishment_job`` sobre ese mismo archivo; ``mirror``, su espejo
    de calidad. Si ``dest`` no se puede escribir, ``ExcelWritebackError``.
    """
    active_brand = brand or DEFAULT_TWIN_BRAND
    sheets = active_brand.sheet_names
    source, dest = Path(source), Path(dest)
    decision = decision or TwinDecision()
    wb = load_workbook(source)  # sin keep_vba: el gemelo nunca lleva macros
    removable = set(sheets) | set(DEFAULT_TWIN_BRAND.sheet_names)
    previous = [name for name in wb.sheetnames if name in removable]
    for name in previous:
        del wb[name]
    datos, propuesta, calidad, mapa = (wb.create_sheet(name) for name in sheets)
    _write_datos(datos, payload, mirror, active_brand)
    _write_propuesta(propuesta, payload, report, mirror, decision, active_brand)
    _write_calidad(calidad, mirror, len(previous), active_brand)
    _write_mapa(mapa, report, mirror, decision, financial_threshold, active_brand)
    _atomic_save(wb, dest, prefix=f".{active_brand.file_suffix}-")
    return TwinResult(dest, sheets, hashlib.sha256(dest.read_bytes()).hexdigest(), len(previous))
