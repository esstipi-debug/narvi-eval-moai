"""El espejo de calidad (``src/planilla_mirror.py``): que leyo el motor y que dejo afuera.

No calcula nada del negocio. Cuenta lo que ya saben la reposicion, la higiene y
el saneador de formulas, y agrega lo que solo se ve mirando la celda.
"""

from __future__ import annotations

import hashlib
import json

import pytest
from openpyxl import Workbook

from jobs import excel_replenishment_job as job
from src import planilla_mirror as pm
from webapp import cockpit_samples as samples


def _mirror(path):
    return pm.build_mirror(path, job.prepare(str(path), {}))


@pytest.fixture
def trampas(tmp_path):
    path = samples.build_sample("trampas", tmp_path)
    return path, _mirror(path)


def _planilla(path, filas, encabezado=("Codigo", "Descripcion", "Stock", "Punto Reorden")):
    wb = Workbook()
    ws = wb.active
    ws.title = "Stock"
    ws.append(list(encabezado))
    for fila in filas:
        ws.append(list(fila))
    wb.save(path)
    return path


def test_identifica_el_archivo_y_donde_esta_la_tabla(trampas):
    path, mirror = trampas

    assert mirror.filename == "planilla_con_trampas.xlsx"
    assert mirror.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert (mirror.sheet, mirror.header_row, mirror.mode) == ("Inventario Bodega", 4, "reorder-point")


def test_cuenta_filas_con_datos_y_filas_que_el_motor_leyo(trampas):
    _path, mirror = trampas

    assert (mirror.data_rows, mirror.plannable_rows) == (14, 11)


def test_dice_que_columna_del_cliente_es_cada_campo(trampas):
    _path, mirror = trampas

    mapa = {c.role: (c.letter, c.header) for c in mirror.columns}
    assert mapa == {
        "sku": ("C", "Código"),
        "stock": ("E", "Stock"),
        "rop": ("F", "Punto de Reorden"),
        "cost": ("G", "Costo"),
    }


@pytest.mark.parametrize(
    ("control", "cantidad"),
    [
        ("filas_total", 1),
        ("filas_sin_codigo", 1),
        ("stock_no_numerico", 1),
        ("sin_senal", 1),
        ("celdas_combinadas", 9),
        ("columnas_vacias", 1),
        ("codigos_con_ceros", 10),
        ("codigos_numericos", 1),
        ("texto_con_forma_de_formula", 2),
        ("formulas_sin_valor", 1),
        ("formulas_dde", 0),
    ],
)
def test_cuenta_cada_defecto_de_la_planilla_con_trampas(trampas, control, cantidad):
    _path, mirror = trampas

    assert mirror.check(control).count == cantidad


def test_senala_las_celdas_de_texto_con_forma_de_formula(trampas):
    _path, mirror = trampas

    assert mirror.check("texto_con_forma_de_formula").cells == ("D9", "D13")


def test_un_codigo_numerico_con_formato_de_ceros_es_una_alerta(trampas):
    _path, mirror = trampas

    control = mirror.check("codigos_numericos")
    assert control.state == pm.STATE_ALERT
    assert control.cells == ("C7",)


def test_trae_el_nombre_del_producto_por_fila(trampas):
    _path, mirror = trampas

    assert mirror.labels[5] == "Motor trifásico 1/2 HP"


def test_una_planilla_limpia_no_tiene_avisos(tmp_path):
    mirror = _mirror(samples.build_sample("repuestos", tmp_path))

    assert [c.key for c in mirror.checks if c.state != pm.STATE_OK] == []
    assert mirror.check("codigos_con_ceros").count == 12


def test_una_formula_que_llama_a_otro_programa_es_una_alerta(tmp_path):
    path = _planilla(tmp_path / "p.xlsx", [("A1", "Normal", 5, 10), ("A2", "=CMD|' /C calc'!A0", 5, 10)])

    control = _mirror(path).check("formulas_dde")

    assert (control.count, control.state, control.cells) == (1, pm.STATE_ALERT, ("B3",))


def test_un_total_sin_etiqueta_no_se_cuenta_dos_veces(tmp_path):
    filas = [("A1", "Uno", 10, 40), ("A2", "Dos", 30, 20), (None, None, 40, 60)]

    mirror = _mirror(_planilla(tmp_path / "p.xlsx", filas))

    assert (mirror.check("filas_total").count, mirror.check("filas_sin_codigo").count) == (1, 0)


def test_no_hay_elementos_para_revisar_en_una_planilla_simple(trampas):
    _path, mirror = trampas

    assert mirror.review_parts == {"macros": 0, "graficos": 0, "imagenes": 0, "tablas_dinamicas": 0}


def test_se_puede_serializar_a_json(trampas):
    _path, mirror = trampas

    datos = json.loads(json.dumps(mirror.to_dict()))

    assert datos["sheet"] == "Inventario Bodega"
    assert {c["key"] for c in datos["checks"]} >= {"filas_total", "codigos_numericos"}


def test_el_espejo_no_vuelve_a_medir_la_hoja_por_cada_fila(tmp_path, monkeypatch):
    """``ws[fila]`` de openpyxl recalcula el ancho de la hoja recorriendo TODAS sus celdas.

    Pedido una vez por fila, el costo crece con el cuadrado del tamano: una planilla de
    20.000 filas no terminaba en diez minutos. La prueba cuenta mediciones, no segundos.
    """
    from openpyxl.worksheet.worksheet import Worksheet

    path = _planilla(tmp_path / "p.xlsx", [(f"A{i}", "Producto", i, 10) for i in range(300)])
    payload = job.prepare(str(path), {})
    mediciones = []
    medir = Worksheet.max_column.fget
    monkeypatch.setattr(Worksheet, "max_column", property(lambda hoja: mediciones.append(1) or medir(hoja)))

    pm.build_mirror(path, payload)

    assert len(mediciones) < 30


def test_pedir_un_control_que_no_existe_falla(trampas):
    _path, mirror = trampas

    with pytest.raises(KeyError):
        mirror.check("no_existe")
