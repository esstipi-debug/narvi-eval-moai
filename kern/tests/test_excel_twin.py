"""El libro gemelo ``.narvi.xlsx`` (``src/excel_twin.py``).

Copia de la planilla del cliente, con sus hojas intactas, mas cuatro hojas al
final: ``Narvi_Datos``, ``Narvi_Propuesta``, ``Narvi_Calidad`` y ``Narvi_Mapa``.
Sin macros, y con todo texto del cliente neutralizado si tiene forma de formula.
"""

from __future__ import annotations

import hashlib
import zipfile

import pytest
from openpyxl import load_workbook

from jobs import excel_replenishment_job as job
from src import excel_twin as twin
from src import planilla_mirror as pm
from src.connectors.excel import ExcelWritebackError
from webapp import cockpit_samples as samples

ORIGINAL = "Inventario Bodega"


def _gemelo(tmp_path, sample_id="trampas", *, decision=None, **run_kwargs):
    src = samples.build_sample(sample_id, tmp_path)
    payload = job.prepare(str(src), {})
    report = job.run(payload, **run_kwargs)
    result = twin.build_twin(
        src, tmp_path / twin.twin_name(src.name),
        payload=payload, report=report, mirror=pm.build_mirror(src, payload), decision=decision,
    )
    return src, report, result


@pytest.fixture
def gemelo(tmp_path):
    return _gemelo(tmp_path)


def _fila_de(ws, sku):
    return next(r for r in range(2, ws.max_row + 1) if ws[f"A{r}"].value == sku)


@pytest.mark.parametrize(
    ("nombre", "esperado"),
    [
        ("planilla.xlsx", "planilla.narvi.xlsx"),
        ("planilla.narvi.xlsx", "planilla.narvi.xlsx"),
        ("con macros.xlsm", "con macros.narvi.xlsx"),
    ],
)
def test_el_nombre_del_gemelo(nombre, esperado):
    assert twin.twin_name(nombre) == esperado


def test_agrega_las_cuatro_hojas_al_final(gemelo):
    _src, _report, result = gemelo

    assert result.sheets == ("Narvi_Datos", "Narvi_Propuesta", "Narvi_Calidad", "Narvi_Mapa")
    assert load_workbook(result.path).sheetnames == [ORIGINAL, *result.sheets]


def test_la_hoja_original_queda_intacta(gemelo):
    src, _report, result = gemelo

    antes = [[c.value for c in fila] for fila in load_workbook(src)[ORIGINAL].iter_rows()]
    despues = [[c.value for c in fila] for fila in load_workbook(result.path)[ORIGINAL].iter_rows()]
    assert despues == antes


def test_no_toca_el_archivo_de_origen(tmp_path):
    src = samples.build_sample("trampas", tmp_path)
    huella = hashlib.sha256(src.read_bytes()).hexdigest()

    payload = job.prepare(str(src), {})
    twin.build_twin(src, tmp_path / "g.narvi.xlsx", payload=payload, report=job.run(payload),
                    mirror=pm.build_mirror(src, payload))

    assert hashlib.sha256(src.read_bytes()).hexdigest() == huella


def test_informa_la_huella_del_archivo_generado(gemelo):
    _src, _report, result = gemelo

    assert result.sha256 == hashlib.sha256(result.path.read_bytes()).hexdigest()


def test_no_lleva_macros(gemelo):
    _src, _report, result = gemelo

    with zipfile.ZipFile(result.path) as z:
        assert "xl/vbaProject.bin" not in z.namelist()
        assert "macroEnabled" not in z.read("[Content_Types].xml").decode("utf-8")


def test_datos_conserva_los_codigos_como_texto(gemelo):
    _src, _report, result = gemelo
    ws = load_workbook(result.path)["Narvi_Datos"]

    codigos = [ws[f"B{r}"].value for r in range(2, ws.max_row + 1)]
    assert codigos[:3] == ["00412", "00455", "7731"]
    assert len(codigos) == 11


def test_datos_es_una_tabla_de_excel(gemelo):
    _src, _report, result = gemelo

    assert "NarviDatos" in load_workbook(result.path)["Narvi_Datos"].tables


def test_el_texto_con_forma_de_formula_se_escribe_neutralizado(gemelo):
    _src, _report, result = gemelo
    ws = load_workbook(result.path)["Narvi_Datos"]

    fila = next(r for r in range(2, ws.max_row + 1) if ws[f"B{r}"].value == "01011")
    assert ws[f"C{fila}"].value == "'=CMD|' /C calc'!A0"
    assert not [c.coordinate for f in ws.iter_rows() for c in f if c.data_type == "f"]


def test_propuesta_trae_una_fila_por_linea_del_plan(gemelo):
    _src, report, result = gemelo
    ws = load_workbook(result.path)["Narvi_Propuesta"]

    assert ws.max_row - 1 == len(report.lines) == 10
    fila = _fila_de(ws, "00412")
    assert (ws[f"I{fila}"].value, ws[f"J{fila}"].value, ws[f"Q{fila}"].value) == (8.0, 8.0, "propuesto")


def test_propuesta_apunta_con_formulas_nativas_a_la_planilla_original(gemelo):
    _src, _report, result = gemelo
    ws = load_workbook(result.path)["Narvi_Propuesta"]
    f = _fila_de(ws, "00412")

    assert ws[f"C{f}"].value == "Inventario Bodega!H5"
    assert ws[f"D{f}"].value == "='Inventario Bodega'!E5"
    assert ws[f"F{f}"].value == "='Inventario Bodega'!F5"
    assert ws[f"N{f}"].value == "='Inventario Bodega'!G5"
    assert ws[f"H{f}"].value is None  # la planilla no traia columna de pedido
    assert ws[f"E{f}"].value is None  # ni columna de stock en transito


def test_propuesta_recalcula_la_regla_en_excel_y_la_compara_con_el_motor(gemelo):
    _src, _report, result = gemelo
    ws = load_workbook(result.path)["Narvi_Propuesta"]
    f = _fila_de(ws, "00412")

    assert ws[f"K{f}"].value == f"=J{f}-N(H{f})"
    assert ws[f"L{f}"].value == (
        f"=IF((D{f}+N(E{f}))<F{f},MAX(0,ROUND(F{f}*Narvi_Mapa!$B$5-(D{f}+N(E{f})),1)),0)"
    )
    assert ws[f"M{f}"].value == f'=IF(ABS(L{f}-I{f})<=0.1,"OK","REVISAR")'
    assert ws[f"O{f}"].value == f"=J{f}*N(N{f})"


def test_propuesta_por_cobertura_usa_la_regla_de_demanda_y_el_transito(tmp_path):
    _src, _report, result = _gemelo(tmp_path, "cobertura")
    ws = load_workbook(result.path)["Narvi_Propuesta"]
    f = _fila_de(ws, "EL-1001")

    assert ws[f"E{f}"].value == "='Plan'!F3"
    assert ws[f"L{f}"].value == f"=MAX(0,ROUND(F{f}*Narvi_Mapa!$B$4-(D{f}+N(E{f})),1))"


def test_mapa_guarda_los_parametros_donde_las_formulas_los_buscan(gemelo):
    _src, _report, result = gemelo
    ws = load_workbook(result.path)["Narvi_Mapa"]

    assert (ws["B4"].value, ws["B5"].value, ws["B6"].value, ws["B7"].value) == (8.0, 2.0, 50000.0, "reorder-point")


def test_mapa_dice_que_columna_del_cliente_es_cada_campo(gemelo):
    _src, _report, result = gemelo
    ws = load_workbook(result.path)["Narvi_Mapa"]

    filas = {tuple(c.value for c in fila[:3]) for fila in ws.iter_rows()}
    assert ("sku", "C", "Código") in filas
    assert ("stock", "E", "Stock") in filas


def test_calidad_lista_cada_control_con_su_cantidad(gemelo):
    _src, _report, result = gemelo
    ws = load_workbook(result.path)["Narvi_Calidad"]

    cantidades = {fila[0].value: fila[1].value for fila in ws.iter_rows(min_row=2) if fila[0].value}
    assert cantidades["Filas de cierre (TOTAL, subtotal)"] == 1
    assert cantidades["Celdas combinadas"] == 9


def test_calidad_no_viste_de_encabezado_al_ultimo_control(gemelo):
    _src, _report, result = gemelo
    ws = load_workbook(result.path)["Narvi_Calidad"]
    ultimo = next(r for r in range(2, ws.max_row + 1)
                  if ws[f"A{r}"].value == "Fórmulas que llaman a otro programa (DDE)")

    assert ws[f"A{ultimo}"].fill.fgColor.rgb.endswith("11141C")
    assert ws[f"A{ultimo + 2}"].value == "Archivo y copia"
    assert ws[f"A{ultimo + 2}"].fill.fgColor.rgb.endswith("0C0E14")
    assert ws[f"A{ultimo + 3}"].value == "archivo"


def test_un_ajuste_humano_muestra_los_dos_numeros_y_el_motivo(tmp_path):
    decision = twin.TwinDecision(reasons={"00412": "proveedor cerrado en enero"})
    _src, _report, result = _gemelo(tmp_path, decision=decision, overrides={"00412": 3})
    ws = load_workbook(result.path)["Narvi_Propuesta"]
    f = _fila_de(ws, "00412")

    assert (ws[f"I{f}"].value, ws[f"J{f}"].value) == (8.0, 3.0)
    assert "proveedor cerrado en enero" in ws[f"P{f}"].value
    assert "Ajuste humano" in ws[f"P{f}"].value


def test_el_motivo_escrito_por_una_persona_tambien_se_neutraliza(tmp_path):
    decision = twin.TwinDecision(reasons={"00412": "=HYPERLINK(\"http://x\")"})
    _src, _report, result = _gemelo(tmp_path, decision=decision, overrides={"00412": 3})
    ws = load_workbook(result.path)["Narvi_Propuesta"]

    celda = ws[f"P{_fila_de(ws, '00412')}"]
    assert celda.data_type == "s"
    assert not celda.value.startswith("=")


def test_una_aprobacion_queda_escrita_en_el_gemelo(tmp_path):
    decision = twin.TwinDecision(state="aprobado", approved_by="sin autenticar: Marta", at="2026-11-10T12:00:00",
                                 signature="a1b2c3d4e5f60718")
    _src, _report, result = _gemelo(tmp_path, decision=decision)
    wb = load_workbook(result.path)

    propuesta = wb["Narvi_Propuesta"]
    assert propuesta[f"Q{_fila_de(propuesta, '00412')}"].value == "aprobado"
    valores = {fila[0].value: fila[1].value for fila in wb["Narvi_Mapa"].iter_rows() if fila[0].value}
    assert valores["aprobado_por"] == "sin autenticar: Marta"
    assert valores["firma_hmac"] == "a1b2c3d4e5f60718"


def test_el_gemelo_de_un_gemelo_reemplaza_las_hojas_narvi(gemelo, tmp_path):
    _src, _report, primero = gemelo
    payload = job.prepare(str(primero.path), {})

    segundo = twin.build_twin(primero.path, tmp_path / "otra" / "g.narvi.xlsx", payload=payload,
                              report=job.run(payload), mirror=pm.build_mirror(primero.path, payload))

    assert segundo.replaced_sheets == 4
    assert load_workbook(segundo.path).sheetnames == [ORIGINAL, *segundo.sheets]


def test_si_el_destino_esta_bloqueado_falla_limpio_y_no_deja_restos(tmp_path, monkeypatch):
    src = samples.build_sample("trampas", tmp_path)
    payload = job.prepare(str(src), {})
    destino = tmp_path / "salida" / "g.narvi.xlsx"

    def bloqueado(*_args, **_kwargs):
        raise PermissionError("archivo en uso")

    monkeypatch.setattr(twin.os, "replace", bloqueado)

    with pytest.raises(ExcelWritebackError, match="nothing was changed"):
        twin.build_twin(src, destino, payload=payload, report=job.run(payload), mirror=pm.build_mirror(src, payload))
    assert list(destino.parent.iterdir()) == []


def test_el_gemelo_no_vuelve_a_medir_la_hoja_por_cada_fila(tmp_path, monkeypatch):
    """``ws.max_row`` recorre todas las celdas de la hoja. Leido una vez por fila escrita,
    armar el gemelo de una planilla grande tardaba minutos. Se cuentan lecturas, no segundos."""
    from openpyxl import Workbook
    from openpyxl.worksheet.worksheet import Worksheet

    wb = Workbook()
    ws = wb.active
    ws.append(["Codigo", "Descripcion", "Stock", "Punto Reorden"])
    for i in range(300):
        ws.append([f"A{i}", "Producto", i, 10])
    src = tmp_path / "grande.xlsx"
    wb.save(src)
    payload = job.prepare(str(src), {})
    report, mirror = job.run(payload), pm.build_mirror(src, payload)
    lecturas = []
    medir = Worksheet.max_row.fget
    monkeypatch.setattr(Worksheet, "max_row", property(lambda hoja: lecturas.append(1) or medir(hoja)))

    twin.build_twin(src, tmp_path / "grande.narvi.xlsx", payload=payload, report=report, mirror=mirror)

    assert len(lecturas) < 150


def test_las_hojas_narvi_van_en_tema_oscuro(gemelo):
    _src, _report, result = gemelo
    wb = load_workbook(result.path)

    def luminancia(celda):
        rgb = celda.fill.fgColor.rgb[-6:]
        r, g, b = (int(rgb[i:i + 2], 16) / 255 for i in (0, 2, 4))
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    assert all(luminancia(wb[hoja]["A1"]) < 0.1 and luminancia(wb[hoja]["A2"]) < 0.1 for hoja in result.sheets)


# ---- la regla de cada linea, en palabras y numeros ---------------------------------


def _evidencia(tmp_path, sample_id, sku, **run_kwargs):
    payload = job.prepare(str(samples.build_sample(sample_id, tmp_path)), {})
    report = job.run(payload, **run_kwargs)
    linea = next(ln for ln in report.lines if ln.sku == sku)
    return twin.line_evidence(linea, mode=report.mode, cover_periods=report.cover_periods,
                              order_up_to_factor=report.order_up_to_factor)


def test_evidencia_de_una_linea_bajo_su_punto_de_reorden(tmp_path):
    ev = _evidencia(tmp_path, "trampas", "00412")

    assert ev["rule"] == "punto-de-reorden"
    assert "4 < 6" in ev["steps"] and "6 × 2 = 12" in ev["steps"] and "12 − 4 = 8" in ev["steps"]
    assert ev["conclusion"] == "Pedir 8"


def test_evidencia_de_una_linea_que_no_hay_que_pedir(tmp_path):
    ev = _evidencia(tmp_path, "trampas", "00205")

    assert ev["conclusion"].startswith("No pedir")
    assert "34" in ev["steps"] and "20" in ev["steps"]


def test_evidencia_por_cobertura_muestra_el_transito(tmp_path):
    ev = _evidencia(tmp_path, "cobertura", "EL-1001")

    assert ev["rule"] == "cobertura-de-demanda"
    assert "6 + 4 = 10" in ev["steps"] and "3 × 8 = 24" in ev["steps"] and "24 − 10 = 14" in ev["steps"]


def test_evidencia_dice_cuando_la_planilla_no_informa_el_transito(tmp_path):
    ev = _evidencia(tmp_path, "trampas", "00412")

    assert "no informa stock en tránsito" in ev["steps"]


def test_evidencia_de_una_linea_ajustada_nombra_los_dos_numeros(tmp_path):
    ev = _evidencia(tmp_path, "trampas", "00412", overrides={"00412": 3})

    assert ev["conclusion"] == "Pedir 3 (ajuste humano; el motor calculó 8)"


@pytest.mark.parametrize(("numero", "texto"), [(8.0, "8"), (1250, "1.250"), (8.2, "8,2"), (3685.5, "3.685,5")])
def test_los_numeros_se_escriben_con_punto_de_miles_y_coma_decimal(numero, texto):
    assert twin.fmt_number(numero) == texto
