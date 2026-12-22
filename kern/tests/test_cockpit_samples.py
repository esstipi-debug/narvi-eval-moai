"""Las planillas de muestra del cockpit (``webapp/cockpit_samples.py``).

Son entradas sinteticas y fijas. Lo que se prueba aca es que el motor real las
lee como dice su descripcion: los numeros del cockpit salen de correrlas, no de
este archivo.
"""

from __future__ import annotations

import pytest
from openpyxl import load_workbook

from jobs import excel_replenishment_job as job
from nosilo_core.guided import ESCALATED, OPTIONS
from webapp import cockpit_samples as samples


def _plan(sample_id, tmp_path):
    payload = job.prepare(str(samples.build_sample(sample_id, tmp_path)), {})
    return payload, job.run(payload)


def test_hay_tres_muestras_con_id_estable():
    assert [s.id for s in samples.SAMPLES] == ["repuestos", "trampas", "cobertura"]


def test_una_muestra_desconocida_no_se_construye(tmp_path):
    with pytest.raises(KeyError):
        samples.build_sample("no-existe", tmp_path)


def test_cada_muestra_declara_que_es_sintetica():
    assert all("sint" in s.description.lower() for s in samples.SAMPLES)


@pytest.mark.parametrize("sample_id", ["repuestos", "trampas", "cobertura"])
def test_construir_dos_veces_da_las_mismas_celdas(sample_id, tmp_path):
    def celdas(carpeta):
        carpeta.mkdir()
        ws = load_workbook(samples.build_sample(sample_id, carpeta)).active
        return [[c.value for c in fila] for fila in ws.iter_rows()]

    assert celdas(tmp_path / "a") == celdas(tmp_path / "b")


def test_repuestos_es_una_planilla_limpia_por_punto_de_reorden(tmp_path):
    payload, report = _plan("repuestos", tmp_path)

    assert payload["mode"] == "reorder-point"
    assert (len(payload["rows"]), payload["n_total_rows"], payload["n_skipped_rows"]) == (12, 0, 0)
    assert report.n_restock == 8
    assert report.outcome.status == OPTIONS


def test_repuestos_trae_una_linea_cubierta_por_lo_que_viene_en_transito(tmp_path):
    _payload, report = _plan("repuestos", tmp_path)

    cubierta = next(ln for ln in report.lines if ln.sku == "01011")
    assert cubierta.on_hand < cubierta.trigger <= cubierta.position
    assert cubierta.restock_qty == 0.0


def test_trampas_trae_los_defectos_que_el_motor_declara(tmp_path):
    payload, report = _plan("trampas", tmp_path)

    assert payload["header_row"] == 4
    assert (payload["n_total_rows"], payload["n_skipped_rows"], report.n_unplanned) == (1, 1, 1)
    assert report.n_skus == 10
    assert "TOTAL" not in report.restock


def test_cobertura_planifica_por_demanda_y_supera_el_umbral(tmp_path):
    payload, report = _plan("cobertura", tmp_path)

    assert payload["mode"] == "demand-cover"
    assert report.n_skus == 8
    assert report.outcome.status == ESCALATED
