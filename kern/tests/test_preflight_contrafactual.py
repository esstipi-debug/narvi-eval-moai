"""El contrafactual del Pre-Flight: lo que una politica pide de mas por leer un stock negativo.

La politica de referencia es la regla del cockpit (``jobs.replenishment_rule.size_line``). Se
corre con el stock tal cual y con el stock negativo llevado a cero -- el valor fisico posible
mas cercano -- y se resta. Lo que no se pudo medir nunca vale cero: va en ``Dato(None,
"no_medido")``, y un total con una parte sin medir sale entero sin medir (``capital_completo``),
con lo medido aparte (``capital_parcial``).
"""

from __future__ import annotations

import pytest

from jobs.replenishment_rule import DEMAND_COVER, REORDER_POINT, PlanillaRow, size_line
from src.diag_institucional.monto_en_juego import MEDIDO, NO_MEDIDO, Dato
from src.planilla_mirror import STATE_ALERT, STATE_NOTE, STATE_OK
from src.preflight import (
    ERROR_MEDIDO,
    N1,
    N6B,
    NO_EVALUADO,
    NO_SE_PUEDE_AFIRMAR,
    SIN_HALLAZGOS,
    Hallazgo,
    LineaPar,
    Metrica,
    medir_de_mas,
    plegar_codigo,
    veredicto,
)


def _par(sku: str, stock: float, *, demanda: float | None = 12.5, punto: float | None = None,
         en_camino: float | None = None, costo: float | None = 2.0, cobertura: float = 8.0,
         factor: float = 2.0) -> LineaPar:
    """Un par armado con la regla real, como lo arma el ensamblador."""
    modo = DEMAND_COVER if punto is None else REORDER_POINT
    fila = PlanillaRow(row=2, sku=sku, on_hand=stock, reorder_point=punto,
                       demand_per_period=demanda, cost=costo, on_order=en_camino)
    reparada = PlanillaRow(row=2, sku=sku, on_hand=max(stock, 0.0), reorder_point=punto,
                           demand_per_period=demanda, cost=costo, on_order=en_camino)
    tal_cual = size_line(fila, mode=modo, cover_periods=cobertura, order_up_to_factor=factor)
    arreglada = size_line(reparada, mode=modo, cover_periods=cobertura, order_up_to_factor=factor)
    return LineaPar(
        sku=sku, stock=stock, en_camino=en_camino, costo=costo,
        pedido_tal_cual=None if tal_cual is None else tal_cual.restock_qty,
        pedido_reparado=None if arreglada is None else arreglada.restock_qty,
    )


def test_stock_menos_40_pide_140_en_vez_de_100():
    medida = medir_de_mas([_par("A-1", -40.0, costo=2.0)])

    (linea,) = medida.lineas
    assert (linea.pedido_tal_cual, linea.pedido_reparado, linea.de_mas) == (140.0, 100.0, 40.0)
    assert linea.capital == Dato(80.0, MEDIDO)
    assert medida.unidades == Dato(40.0, MEDIDO)
    assert medida.capital_parcial == Dato(80.0, MEDIDO)
    assert medida.capital_completo == Dato(80.0, MEDIDO)


def test_en_punto_de_reorden_el_negativo_dispara_un_pedido_que_no_existiria():
    # Punto 8, objetivo 16, 10 en camino. Stock -3: posicion 7 < 8, pide 16 - 7 = 9.
    # Reparado a 0: posicion 10 >= 8, no pide. La resta (9) supera al negativo (3).
    medida = medir_de_mas([_par("B-1", -3.0, demanda=None, punto=8.0, en_camino=10.0)])

    assert (medida.lineas[0].pedido_tal_cual, medida.lineas[0].pedido_reparado) == (9.0, 0.0)
    assert medida.unidades == Dato(9.0, MEDIDO)


def test_sin_costo_el_capital_no_se_mide_y_el_total_completo_tampoco():
    medida = medir_de_mas([_par("A-1", -40.0, costo=None), _par("A-2", -10.0, costo=1.0)])

    sin_costo = next(ln for ln in medida.lineas if ln.sku == "A-1")
    assert sin_costo.capital == Dato(None, NO_MEDIDO)
    assert medida.capital_parcial == Dato(10.0, MEDIDO)  # solo A-2
    assert medida.capital_completo == Dato(None, NO_MEDIDO)
    assert medida.unidades == Dato(50.0, MEDIDO)  # las unidades si se miden


def test_costo_cero_cuenta_como_sin_costo():
    medida = medir_de_mas([_par("A-1", -40.0, costo=0.0)])

    assert medida.lineas[0].capital == Dato(None, NO_MEDIDO)
    assert medida.capital_completo == Dato(None, NO_MEDIDO)


def test_negativo_sin_senal_se_cuenta_aparte_y_no_suma_unidades():
    medida = medir_de_mas([_par("A-1", -40.0, demanda=None), _par("A-2", -5.0)])

    assert medida.sin_senal == 1
    assert [ln.sku for ln in medida.lineas] == ["A-2"]


def test_stock_no_negativo_no_entra_al_contrafactual():
    medida = medir_de_mas([_par("A-1", 0.0), _par("A-2", 30.0)])

    assert medida.lineas == ()
    assert medida.unidades == Dato(0.0, MEDIDO)
    assert medida.capital_completo == Dato(0.0, MEDIDO)


def test_las_lineas_salen_ordenadas_por_lo_que_piden_de_mas():
    medida = medir_de_mas([_par("Z-9", -1.0), _par("A-1", -30.0), _par("M-5", -30.0)])

    assert [ln.sku for ln in medida.lineas] == ["A-1", "M-5", "Z-9"]


def test_plegar_codigo_es_la_clave_del_cockpit():
    from jobs.excel_replenishment_job import _match_key

    for codigo in (" sku-001 ", "SKU-001", "1001.0", 1001, "Código Ñ", "00412"):
        assert plegar_codigo(codigo) == _match_key(codigo)


def _hallazgo(clase: str, estado: str, *, conteo: int = 0, evaluado: bool = True,
              metricas: tuple[Metrica, ...] = ()) -> Hallazgo:
    return Hallazgo(clase=clase, nombre=clase, evaluado=evaluado, estado=estado, conteo=conteo,
                    total=10, detalle="", metricas=metricas)


def test_veredicto_error_medido_con_unidades_de_mas():
    medida = medir_de_mas([_par("A-1", -40.0)])
    hallazgos = [_hallazgo(N1, STATE_ALERT, conteo=1), _hallazgo("N3", NO_EVALUADO, evaluado=False)]

    nombre, motivos = veredicto(hallazgos, medida)

    assert nombre == ERROR_MEDIDO
    assert any("40" in m for m in motivos)
    assert any("N3" in m for m in motivos)  # lo que no se evaluo tambien se dice


def test_veredicto_error_medido_con_caja_liberable_medida():
    medida = medir_de_mas([_par("A-1", 10.0)])
    caja = Metrica("caja_liberable", "Caja liberable", Dato(1200.0, MEDIDO), "dinero")
    hallazgos = [_hallazgo(N1, STATE_OK), _hallazgo(N6B, STATE_NOTE, conteo=1, metricas=(caja,))]

    assert veredicto(hallazgos, medida)[0] == ERROR_MEDIDO


def test_veredicto_sin_hallazgos_solo_con_todo_evaluado_y_en_cero():
    medida = medir_de_mas([_par("A-1", 10.0)])
    limpios = [_hallazgo(c, STATE_OK) for c in (N1, "N2", "N3", "N4", "N5", "N6a", N6B)]

    assert veredicto(limpios, medida) == (SIN_HALLAZGOS, ())


def test_veredicto_no_se_puede_afirmar_si_falta_evaluar_algo():
    medida = medir_de_mas([_par("A-1", 10.0)])
    hallazgos = [_hallazgo(N1, STATE_OK), _hallazgo("N3", NO_EVALUADO, evaluado=False)]

    nombre, motivos = veredicto(hallazgos, medida)

    assert nombre == NO_SE_PUEDE_AFIRMAR
    assert motivos and "N3" in motivos[0]


def test_veredicto_no_se_puede_afirmar_si_hay_hallazgo_sin_efecto_medido():
    medida = medir_de_mas([_par("A-1", 10.0)])
    hallazgos = [_hallazgo(N1, STATE_OK), _hallazgo("N2", STATE_NOTE, conteo=3)]

    assert veredicto(hallazgos, medida)[0] == NO_SE_PUEDE_AFIRMAR


def test_un_bloqueo_gana_aunque_haya_unidades_medidas():
    medida = medir_de_mas([_par("A-1", -40.0)])

    nombre, motivos = veredicto([_hallazgo(N1, STATE_ALERT, conteo=1)], medida,
                                bloqueos=("codigo repetido: A-1",))

    assert nombre == NO_SE_PUEDE_AFIRMAR
    assert motivos[0] == "codigo repetido: A-1"


@pytest.mark.parametrize("valor", [float("nan"), float("inf")])
def test_un_costo_no_finito_cuenta_como_sin_costo(valor):
    medida = medir_de_mas([_par("A-1", -40.0, costo=valor)])

    assert medida.lineas[0].capital == Dato(None, NO_MEDIDO)
