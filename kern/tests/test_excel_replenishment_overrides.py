"""Ajuste humano de una linea del plan: ``run(payload, overrides={sku: cantidad})``.

Quien aprueba puede corregir una cantidad o sacar una linea sin rehacer el plan.
El numero del motor no se pisa: queda en ``ReplenishmentLine.override_of``. Todo
lo que cuelga de la cantidad (celdas preparadas, clave del cambio, valor en plata
y escalamiento financiero) sigue al plan ajustado.
"""

from __future__ import annotations

import math

import pytest
from openpyxl import Workbook

from jobs import excel_replenishment_job as job
from nosilo_core.guided import ESCALATED, OPTIONS

#: Motor: 00412 pide 195, 00122 pide 112, 01004 pide 490. Valor: 24.559.
FILAS = (
    ("00412", "Motor bobina", 45, 120, 95.0),
    ("00122", "Correa", 68, 90, 18.0),
    ("01004", "Rodamiento", 110, 300, 8.2),
)


def _planilla(path, filas=FILAS):
    wb = Workbook()
    ws = wb.active
    ws.title = "Stock"
    ws.append(["Codigo", "Descripcion", "Stock", "Punto Reorden", "Costo"])
    for fila in filas:
        ws.append(list(fila))
    wb.save(path)
    return path


def _plan(tmp_path, filas=FILAS, **kwargs):
    return job.run(job.prepare(str(_planilla(tmp_path / "p.xlsx", filas)), {}), **kwargs)


def _linea(report, sku):
    return next(ln for ln in report.lines if ln.sku == sku)


def test_un_ajuste_reemplaza_la_cantidad_y_conserva_la_del_motor(tmp_path):
    linea = _linea(_plan(tmp_path, overrides={"00412": 100}), "00412")

    assert linea.restock_qty == 100.0
    assert linea.override_of == 195.0


def test_una_linea_sin_ajuste_no_lleva_marca(tmp_path):
    report = _plan(tmp_path, overrides={"00412": 100})

    assert _linea(report, "00122").override_of is None
    assert _linea(report, "00122").restock_qty == 112.0


def test_la_cantidad_ajustada_es_la_que_se_prepara_para_escribir(tmp_path):
    report = _plan(tmp_path, overrides={"00412": 100})

    escrituras = {c.field: c.after for c in report.changeset.changes if not c.is_noop}
    assert escrituras["F2"] == 100.0


def test_un_ajuste_en_cero_saca_la_linea_y_sus_celdas_guarda(tmp_path):
    report = _plan(tmp_path, overrides={"00412": 0})

    assert "00412" not in report.restock
    assert not {"F2", "C2", "D2"} & {c.field for c in report.changeset.changes}


def test_si_todos_los_ajustes_son_cero_no_se_prepara_ningun_cambio(tmp_path):
    report = _plan(tmp_path, overrides={"00412": 0, "00122": 0, "01004": 0})

    assert report.changeset is None
    assert report.restock == {}


def test_el_ajuste_cambia_la_clave_del_cambio(tmp_path):
    sin_ajuste = _plan(tmp_path).changeset.idempotency_key

    assert _plan(tmp_path, overrides={"00412": 100}).changeset.idempotency_key != sin_ajuste


def test_el_valor_del_plan_ajustado_decide_el_escalamiento(tmp_path):
    assert _plan(tmp_path).outcome.status == OPTIONS

    assert _plan(tmp_path, overrides={"00412": 1000}).outcome.status == ESCALATED


def test_el_resumen_declara_los_ajustes(tmp_path):
    assert "1 line(s) carry a human override" in _plan(tmp_path, overrides={"00412": 100}).summary


def test_sin_ajustes_el_resumen_no_los_menciona(tmp_path):
    assert "override" not in _plan(tmp_path).summary


def test_el_control_de_calidad_acepta_un_plan_ajustado(tmp_path):
    assert job.verify(_plan(tmp_path, overrides={"00412": 100, "00122": 0})) == []


@pytest.mark.parametrize("malo", [-1, math.nan, math.inf, "100", True, None])
def test_un_ajuste_que_no_es_una_cantidad_valida_falla(tmp_path, malo):
    with pytest.raises(ValueError, match="override"):
        _plan(tmp_path, overrides={"00412": malo})


def test_un_ajuste_sobre_un_sku_que_no_esta_en_la_planilla_falla(tmp_path):
    with pytest.raises(ValueError, match="NO-EXISTE"):
        _plan(tmp_path, overrides={"NO-EXISTE": 5})


def test_un_ajuste_sobre_una_fila_sin_senal_de_planificacion_falla(tmp_path):
    filas = FILAS + (("00999", "Sin punto de reorden", 10, None, 3.0),)

    with pytest.raises(ValueError, match="00999"):
        _plan(tmp_path, filas, overrides={"00999": 5})
