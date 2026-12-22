"""Los insumos de la tarjeta de compra, prellenados desde la planilla de la sesion.

Cada campo dice de donde sale: la planilla (``medido``), la persona (``declarado`` cuando lo
tipea) o el valor por omision de la tarjeta (``omision``). Un valor que no se puede medir no se
prellena con una cuenta a medias: pasa a tipearse y la nota dice por que.
"""

from __future__ import annotations

import math

import pytest

from jobs import excel_replenishment_job as job
from jobs.replenishment_rule import PlanillaRow, ReplenishmentLine
from src.decision_inputs import (
    OMISION,
    ORIGEN_OMISION,
    ORIGEN_PERSONA,
    ORIGEN_PLANILLA,
    insumos_compra,
)
from src.diag_institucional.monto_en_juego import DECLARADO, MEDIDO, NO_MEDIDO
from webapp import cockpit_samples as samples


def _plan(tmp_path, sample_id):
    (tmp_path / sample_id).mkdir()
    payload = job.prepare(str(samples.build_sample(sample_id, tmp_path / sample_id)), {})
    return payload, job.run(payload)


def _campo(insumos, nombre):
    return next(c for c in insumos.campos if c.campo == nombre)


def test_por_cobertura_se_tipean_dos_campos_y_el_resto_sale_de_la_planilla(tmp_path):
    payload, report = _plan(tmp_path, "cobertura")

    insumos = insumos_compra(payload["rows"], report.lines, modo=payload["mode"])

    assert insumos.a_tipear == ("ventas_anual", "periodos_por_anio")
    costo = {r.sku: r.cost for r in payload["rows"]}
    monto = math.fsum(ln.restock_qty * costo[ln.sku] for ln in report.lines if ln.restock_qty > 0)
    assert _campo(insumos, "monto_compra").valor == pytest.approx(monto)
    assert (_campo(insumos, "monto_compra").chip, _campo(insumos, "monto_compra").origen) == (MEDIDO, ORIGEN_PLANILLA)
    stock = math.fsum(r.on_hand * r.cost for r in payload["rows"])
    assert _campo(insumos, "inventario_actual_valor").valor == pytest.approx(stock)
    for nombre, valor in (("dio_objetivo_max", 90.0), ("dso_dias", 45.0), ("dpo_dias", 30.0)):
        campo = _campo(insumos, nombre)
        assert (campo.valor, campo.chip, campo.origen) == (valor, OMISION, ORIGEN_OMISION)
    assert not insumos.listo and not insumos.bloqueos


def test_por_punto_de_reorden_se_tipean_ventas_y_cogs(tmp_path):
    payload, report = _plan(tmp_path, "repuestos")

    insumos = insumos_compra(payload["rows"], report.lines, modo=payload["mode"])

    assert insumos.a_tipear == ("ventas_anual", "cogs_anual")


def test_con_lo_tipeado_la_tarjeta_queda_lista_y_el_cogs_sale_de_la_demanda(tmp_path):
    payload, report = _plan(tmp_path, "cobertura")

    insumos = insumos_compra(payload["rows"], report.lines, modo=payload["mode"],
                             ventas_anual=600_000.0, periodos_por_anio=52.0)

    assert insumos.listo and insumos.a_tipear == ()
    cogs = math.fsum(r.demand_per_period * r.cost for r in payload["rows"]) * 52
    assert _campo(insumos, "cogs_anual").valor == pytest.approx(cogs)
    assert _campo(insumos, "cogs_anual").chip == DECLARADO  # la demanda se mide; los periodos los declara la persona
    assert (_campo(insumos, "ventas_anual").chip, _campo(insumos, "ventas_anual").origen) == (DECLARADO, ORIGEN_PERSONA)
    assert set(insumos.valores()) >= {"monto_compra", "inventario_actual_valor", "cogs_anual", "ventas_anual"}


def _fila(sku, stock, costo, demanda=4.0):
    return PlanillaRow(row=2, sku=sku, on_hand=stock, reorder_point=None, demand_per_period=demanda, cost=costo)


def _linea(sku, qty):
    return ReplenishmentLine(sku=sku, on_hand=0.0, target=qty, restock_qty=qty)


def test_el_stock_negativo_bloquea_la_tarjeta():
    insumos = insumos_compra([_fila("A", -5.0, 2.0)], [_linea("A", 37.0)], modo="demand-cover")

    assert insumos.bloqueos and "negativo" in insumos.bloqueos[0]
    assert not insumos.listo


def test_sin_nada_que_pedir_no_hay_tarjeta():
    insumos = insumos_compra([_fila("A", 50.0, 2.0)], [_linea("A", 0.0)], modo="demand-cover")

    assert insumos.bloqueos and "Ninguna línea pide" in insumos.bloqueos[0]


def test_una_linea_sin_costo_deja_el_monto_sin_medir_y_a_tipear():
    insumos = insumos_compra([_fila("A", 1.0, 2.0), _fila("B", 1.0, None)], [_linea("A", 10.0), _linea("B", 5.0)],
                             modo="demand-cover")

    monto = _campo(insumos, "monto_compra")
    assert (monto.valor, monto.chip, monto.origen) == (None, NO_MEDIDO, ORIGEN_PERSONA)
    assert "1 línea" in monto.nota and "20" in monto.nota  # lo valorizado, como referencia
    assert insumos.a_tipear[0] == "monto_compra"


def test_un_costo_cero_cuenta_como_sin_costo():
    insumos = insumos_compra([_fila("A", 1.0, 0.0)], [_linea("A", 10.0)], modo="demand-cover")

    assert _campo(insumos, "monto_compra").chip == NO_MEDIDO


@pytest.mark.parametrize("campo, valor", [("ventas_anual", -1.0), ("ventas_anual", float("nan")),
                                          ("periodos_por_anio", 0.0), ("periodos_por_anio", 400.0)])
def test_un_valor_tipeado_invalido_se_rechaza(campo, valor):
    with pytest.raises(ValueError, match=campo):
        insumos_compra([_fila("A", 1.0, 2.0)], [_linea("A", 10.0)], modo="demand-cover", **{campo: valor})
