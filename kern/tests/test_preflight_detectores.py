"""Los seis detectores del Pre-Flight y el armado del informe.

Cada clase sale siempre en el informe: evaluada (en cero o con casos) o ``no_evaluado`` con el
archivo que falta. Un archivo que no llego nunca se lee como un archivo limpio.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

from _preflight_ayuda import par

from src.diag_institucional.monto_en_juego import DECLARADO, MEDIDO, NO_MEDIDO, Dato
from src.planilla_mirror import STATE_ALERT, STATE_NOTE, STATE_OK
from src.preflight import (
    BLOQUEO,
    N1,
    N2,
    N3,
    N4,
    N5,
    N6A,
    N6B,
    NO_EVALUADO,
    NO_SE_PUEDE_AFIRMAR,
    ORDEN,
    SIN_MEDIDA,
    medir_de_mas,
)
from src.preflight.detectores import (
    BrechaPlazo,
    PlazoDeclarado,
    brecha_de_plazo,
    costo_faltante,
    fechas_invertidas,
    huerfanos,
    particion_de_codigos,
    plazo_repetido,
    plazos_imposibles,
    stock_negativo,
)
from src.preflight.informe import armar_informe

# -- N1 stock negativo -----------------------------------------------------------------------


def test_n1_cuenta_los_negativos_y_lo_que_piden_de_mas():
    pares = [par("A-1", -40.0, demanda=12.5), par("A-2", 10.0)]

    hallazgo = stock_negativo(pares, medir_de_mas(pares))

    assert (hallazgo.evaluado, hallazgo.estado, hallazgo.conteo, hallazgo.total) == (True, STATE_ALERT, 1, 2)
    assert hallazgo.metrica("unidades_de_mas").dato == Dato(40.0, MEDIDO)
    assert hallazgo.metrica("capital_parcial").dato == Dato(80.0, MEDIDO)
    assert hallazgo.muestras == ("A-1",)


def test_negativo_compensado_por_en_camino():
    # Objetivo 80; stock -5 con 100 en camino: posicion 95, no pide. Reparado: 100, tampoco.
    pares = [par("A-1", -5.0, en_camino=100.0)]

    hallazgo = stock_negativo(pares, medir_de_mas(pares))

    assert hallazgo.conteo == 1
    assert hallazgo.metrica("unidades_de_mas").dato == Dato(0.0, MEDIDO)
    assert hallazgo.metrica("sin_efecto_hoy").dato == Dato(1.0, MEDIDO)
    assert "sin efecto en el pedido de hoy" in hallazgo.detalle


def test_n1_un_negativo_sin_senal_se_detecta_sin_efecto_medido():
    pares = [par("A-1", -5.0, demanda=None)]

    hallazgo = stock_negativo(pares, medir_de_mas(pares))

    assert hallazgo.conteo == 1
    assert hallazgo.metrica("sin_senal").dato == Dato(1.0, MEDIDO)
    assert "sin señal de planificación" in hallazgo.detalle


def test_n1_sin_negativos_queda_en_ok():
    pares = [par("A-1", 0.0), par("A-2", 30.0)]

    hallazgo = stock_negativo(pares, medir_de_mas(pares))

    assert (hallazgo.estado, hallazgo.conteo) == (STATE_OK, 0)


# -- N2 costo faltante -----------------------------------------------------------------------


def test_costo_cero_no_es_cero_medido():
    pares = [par("A-1", 0.0, costo=0.0), par("A-2", 0.0, costo=5.0), par("A-3", 0.0, costo=None)]

    hallazgo = costo_faltante(pares)

    assert (hallazgo.estado, hallazgo.conteo, hallazgo.total) == (STATE_NOTE, 2, 3)
    assert hallazgo.metrica("unidades_sin_valorizar").dato == Dato(160.0, MEDIDO)
    assert hallazgo.metrica("valor_plan_parcial").dato == Dato(400.0, MEDIDO)  # 80 x 5, solo A-2
    assert hallazgo.metrica("valor_plan_completo").dato == Dato(None, NO_MEDIDO)
    assert set(hallazgo.muestras) == {"A-1", "A-3"}


def test_n2_con_todos_los_costos_queda_en_ok_y_el_valor_completo_se_mide():
    pares = [par("A-1", 0.0, costo=5.0), par("A-2", 100.0, costo=None)]  # A-2 no pide

    hallazgo = costo_faltante(pares)

    assert (hallazgo.estado, hallazgo.conteo, hallazgo.total) == (STATE_OK, 0, 1)
    assert hallazgo.metrica("valor_plan_completo").dato == Dato(400.0, MEDIDO)


# -- N3 codigos huerfanos --------------------------------------------------------------------


def test_n3_sin_maestro_no_se_evalua():
    hallazgo = huerfanos([par("A-1", 1.0)], None)

    assert (hallazgo.evaluado, hallazgo.estado) == (False, NO_EVALUADO)
    assert "maestro" in hallazgo.detalle


def test_n3_los_codigos_se_pliegan_antes_de_comparar():
    hallazgo = huerfanos([par(" sku-1 ", 1.0), par("SKU-2", 1.0)], ["SKU-1", "sku-2"])

    assert (hallazgo.estado, hallazgo.conteo) == (STATE_OK, 0)


def test_n3_cuenta_los_dos_sentidos_y_valoriza_lo_que_se_pide_sobre_un_huerfano():
    pares = [par("A", 50.0), par("B", 50.0), par("C", 0.0, costo=3.0)]  # C pide 80

    hallazgo = huerfanos(pares, ["A", "B", "D"])

    assert (hallazgo.estado, hallazgo.conteo) == (STATE_NOTE, 2)
    assert hallazgo.metrica("solo_en_stock").dato == Dato(1.0, MEDIDO)
    assert hallazgo.metrica("solo_en_maestro").dato == Dato(1.0, MEDIDO)
    assert hallazgo.metrica("unidades_expuestas").dato == Dato(80.0, MEDIDO)
    assert hallazgo.metrica("capital_expuesto_completo").dato == Dato(240.0, MEDIDO)
    assert hallazgo.muestras == ("stock: C", "maestro: D")


def test_n3_avisa_cuando_el_huerfano_es_un_cero_a_la_izquierda_perdido():
    hallazgo = huerfanos([par("00412", 1.0)], ["412"])

    assert hallazgo.conteo == 2
    assert "ceros a la izquierda" in hallazgo.detalle


def test_la_particion_reparte_cada_codigo_en_un_solo_lado():
    coinciden, solo_stock, solo_maestro = particion_de_codigos(["a", "B", "c", ""], ["A", "b", "d", None])

    # En el orden de la clave plegada; la etiqueta es la del stock donde coinciden.
    assert (coinciden, solo_stock, solo_maestro) == (("a", "B"), ("c",), ("d",))


# -- N4 fechas invertidas --------------------------------------------------------------------

_D = date(2026, 3, 2)


def _recepciones(*dias: int) -> list[tuple[date, date]]:
    return [(_D, _D + timedelta(days=d)) for d in dias]


def test_n4_sin_recepciones_no_se_evalua():
    assert fechas_invertidas(None).estado == NO_EVALUADO


def test_n4_cuenta_las_invertidas_y_cuanto_corren_el_plazo():
    hallazgo = fechas_invertidas(_recepciones(10, 12, -4, 14, 20))

    assert (hallazgo.estado, hallazgo.conteo, hallazgo.total) == (STATE_NOTE, 1, 5)
    assert hallazgo.metrica("plazo_medio_con").dato == Dato(10.4, MEDIDO)
    assert hallazgo.metrica("plazo_medio_sin").dato == Dato(14.0, MEDIDO)
    assert hallazgo.metrica("sesgo_dias").dato.valor == 3.6
    assert hallazgo.metrica("efecto_en_plata").dato == Dato(None, NO_MEDIDO)


def test_n4_sobre_el_20_por_ciento_es_alerta_de_dia_y_mes_leidos_al_reves():
    hallazgo = fechas_invertidas(_recepciones(10, 12, -4, -30, -2, 14, 20, 15, 9, 11))

    assert (hallazgo.estado, hallazgo.conteo) == (STATE_ALERT, 3)
    assert "día y el mes" in hallazgo.detalle


def test_n4_el_plazo_cero_no_es_una_fecha_invertida_y_se_cuenta_aparte():
    hallazgo = fechas_invertidas(_recepciones(0, 7, 9))

    assert (hallazgo.estado, hallazgo.conteo) == (STATE_OK, 0)
    assert hallazgo.metrica("plazo_cero").dato == Dato(1.0, MEDIDO)
    assert "mismo día" in hallazgo.detalle


def test_n4_todas_invertidas_deja_el_plazo_sin_medir_sin_ellas():
    hallazgo = fechas_invertidas(_recepciones(-1, -2))

    assert hallazgo.metrica("plazo_medio_sin").dato == Dato(None, NO_MEDIDO)
    assert hallazgo.metrica("sesgo_dias").dato == Dato(None, NO_MEDIDO)


# -- N5 plazos imposibles --------------------------------------------------------------------


def test_n5_sin_plazos_no_se_evalua():
    assert plazos_imposibles(None, [], 365.0).estado == NO_EVALUADO
    assert plazos_imposibles([PlazoDeclarado("A", None, "maestro")], [], 365.0).estado == NO_EVALUADO


def test_n5_detecta_cero_negativo_no_numerico_y_sobre_el_techo():
    plazos = [
        PlazoDeclarado("A", 0.0, "maestro"), PlazoDeclarado("B", -5.0, "maestro"),
        PlazoDeclarado("C", float("nan"), "maestro"), PlazoDeclarado("D", 999.0, "maestro"),
        PlazoDeclarado("E", 30.0, "maestro"), PlazoDeclarado("E2", 365.0, "maestro"),
        PlazoDeclarado("E3", None, "maestro"),
    ]
    pares = [par("A", 10.0, costo=4.0), par("D", 5.0, costo=None), par("E", 3.0, costo=1.0)]

    hallazgo = plazos_imposibles(plazos, pares, 365.0)

    assert (hallazgo.estado, hallazgo.conteo, hallazgo.total) == (STATE_ALERT, 4, 6)
    assert hallazgo.metrica("stock_encima_parcial").dato == Dato(40.0, MEDIDO)  # A: 10 x 4
    assert hallazgo.metrica("stock_encima_completo").dato == Dato(None, NO_MEDIDO)  # D sin costo
    assert hallazgo.metrica("error").dato == Dato(None, NO_MEDIDO)


# -- N6a plazo repetido ----------------------------------------------------------------------


def _por_proveedor(*plazos: tuple[str, float]) -> list[PlazoDeclarado]:
    return [PlazoDeclarado(prov, dias, "recepciones", proveedor=prov) for prov, dias in plazos]


def test_n6a_con_menos_de_tres_proveedores_no_se_evalua():
    hallazgo = plazo_repetido(_por_proveedor(("P1", 30.0), ("P1", 30.0), ("P2", 30.0)), 0.80)

    assert (hallazgo.estado, hallazgo.encontro) == (NO_EVALUADO, False)


def test_n6a_desde_el_80_por_ciento_con_el_mismo_plazo_es_aviso():
    plazos = _por_proveedor(("P1", 30.0), ("P2", 30.0), ("P3", 30.0), ("P4", 30.0), ("P5", 12.0))

    hallazgo = plazo_repetido(plazos, 0.80)

    assert (hallazgo.estado, hallazgo.conteo, hallazgo.total) == (STATE_NOTE, 4, 5)
    assert hallazgo.metrica("plazo_repetido").dato == Dato(30.0, DECLARADO)
    assert hallazgo.muestras == ("P1", "P2", "P3", "P4")


def test_n6a_plazos_distintos_quedan_en_ok():
    hallazgo = plazo_repetido(_por_proveedor(("P1", 30.0), ("P2", 20.0), ("P3", 12.0)), 0.80)

    assert (hallazgo.estado, hallazgo.conteo, hallazgo.total) == (STATE_OK, 0, 3)


def test_n6a_el_plazo_de_un_proveedor_es_el_que_mas_repite():
    plazos = _por_proveedor(("P1", 30.0), ("P1", 30.0), ("P1", 7.0), ("P2", 30.0), ("P3", 30.0))

    assert plazo_repetido(plazos, 0.80).conteo == 3


# -- N6b brecha de plazo ---------------------------------------------------------------------


def test_n6b_sin_brecha_no_se_evalua():
    assert brecha_de_plazo(None).estado == NO_EVALUADO


def test_n6b_cuenta_proveedores_con_brecha_y_lleva_su_efecto():
    brecha = BrechaPlazo(evaluados=4, con_brecha=2, muestras=("P1", "P3"),
                         caja_liberable=Dato(1500.0, MEDIDO), exposicion=Dato(None, NO_MEDIDO),
                         motivos=("falta el historial de demanda",))

    hallazgo = brecha_de_plazo(brecha)

    assert (hallazgo.estado, hallazgo.conteo, hallazgo.total) == (STATE_NOTE, 2, 4)
    assert hallazgo.metrica("caja_liberable").dato == Dato(1500.0, MEDIDO)
    assert "falta el historial de demanda" in hallazgo.detalle


def test_n6b_sin_proveedores_evaluables_no_se_evalua():
    brecha = BrechaPlazo(0, 0, (), Dato(None, NO_MEDIDO), Dato(None, NO_MEDIDO), ("ninguno junta 3 recepciones",))

    assert brecha_de_plazo(brecha).estado == NO_EVALUADO


# -- el informe ------------------------------------------------------------------------------


def test_sin_maestro_no_hay_sin_hallazgos():
    informe = armar_informe([par("A-1", 10.0), par("A-2", 3.0)], politica="regla del cockpit")

    assert informe.veredicto == NO_SE_PUEDE_AFIRMAR
    assert informe.hallazgo(N3).estado == NO_EVALUADO
    assert any("maestro" in m for m in informe.motivos)


def test_el_informe_trae_siempre_las_siete_clases_en_orden():
    informe = armar_informe([par("A-1", 10.0)], politica="p")

    assert tuple(h.clase for h in informe.hallazgos) == ORDEN


def test_un_bloqueo_va_primero_y_deja_el_contrafactual_sin_medir():
    informe = armar_informe([], politica="p", bloqueos=("código repetido 'A-1' en las filas 3 y 9",))

    assert informe.hallazgos[0].clase == BLOQUEO and informe.hallazgos[0].bloquea
    assert all(informe.hallazgo(c).estado == NO_EVALUADO for c in (N1, N2, N3))
    assert informe.medida == SIN_MEDIDA
    assert informe.veredicto == NO_SE_PUEDE_AFIRMAR
    assert informe.motivos[0].startswith("código repetido")


def test_el_informe_es_json_y_lleva_sus_parametros():
    informe = armar_informe([par("A-1", -40.0)], politica="p", parametros={"cover_periods": 8.0})

    datos = json.loads(json.dumps(informe.to_dict(), allow_nan=False))

    assert datos["parametros"]["cover_periods"] == 8.0
    assert datos["hallazgos"][0]["clase"] == N1
    assert datos["medida"]["unidades"] == {"valor": 40.0, "chip": "medido"}  # pide 120 en vez de 80


def test_las_entradas_de_recepciones_y_plazos_llegan_a_sus_clases():
    informe = armar_informe(
        [par("A-1", 10.0)], politica="p", codigos_maestro=["A-1"], fechas=_recepciones(5, -1),
        plazos=_por_proveedor(("P1", 30.0), ("P2", 30.0), ("P3", 30.0)),
        brecha=BrechaPlazo(3, 0, (), Dato(0.0, MEDIDO), Dato(0.0, MEDIDO)),
    )

    assert informe.hallazgo(N4).conteo == 1
    assert informe.hallazgo(N5).evaluado
    assert informe.hallazgo(N6A).conteo == 3
    assert informe.hallazgo(N6B).estado == STATE_OK
    assert informe.hallazgo(N2).evaluado
