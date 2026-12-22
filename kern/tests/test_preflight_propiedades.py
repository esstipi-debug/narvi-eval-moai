"""Propiedades del Pre-Flight, con Hypothesis (perfil ``kern``: los mismos casos en cada corrida).

Cantidades enteras y costos en centavos: la regla redondea a un decimal, y con enteros la resta
no mete ruido de coma flotante en lo que se compara.

- P1 monotonia y P2 cota: sobre la regla misma (``size_line``). De P1 sale que la resta del
  Pre-Flight nunca es negativa; P2 es la validacion con verdad conocida: lo que se informa al
  llevar el stock negativo a cero nunca exagera el error contra ningun stock verdadero >= 0.
- P6 lo no medido no suma y P7 escala: sobre el contrafactual.
"""

from __future__ import annotations

import json
import math
from datetime import date, timedelta

from _preflight_ayuda import par
from hypothesis import given, settings
from hypothesis import strategies as st

from jobs.replenishment_rule import DEMAND_COVER, REORDER_POINT, PlanillaRow, size_line
from src.diag_institucional.monto_en_juego import MEDIDO, NO_MEDIDO, Dato
from src.preflight import SIN_HALLAZGOS, LineaPar, medir_de_mas, plegar_codigo
from src.preflight.detectores import (
    BrechaPlazo,
    PlazoDeclarado,
    fechas_invertidas,
    particion_de_codigos,
    stock_negativo,
)
from src.preflight.informe import armar_informe

_MODO = st.sampled_from([DEMAND_COVER, REORDER_POINT])
_OPTIMIZADO = st.one_of(st.none(), st.fixed_dictionaries({
    "reorder_point": st.integers(0, 300).map(float),
    "order_up_to": st.one_of(st.none(), st.integers(0, 600).map(float)),
}))


def _fila(stock: float, *, punto, demanda, en_camino) -> PlanillaRow:
    return PlanillaRow(row=2, sku="A", on_hand=stock, reorder_point=punto,
                       demand_per_period=demanda, on_order=en_camino)


def _pedido(fila, modo, cobertura, factor, optimizado) -> float | None:
    linea = size_line(fila, mode=modo, cover_periods=cobertura, order_up_to_factor=factor, optimized=optimizado)
    return None if linea is None else linea.restock_qty


_CONTEXTO = dict(
    modo=_MODO, punto=st.integers(0, 400).map(float), demanda=st.integers(0, 100).map(float),
    en_camino=st.one_of(st.none(), st.integers(0, 200).map(float)),
    cobertura=st.integers(1, 12).map(float), factor=st.integers(1, 4).map(float), optimizado=_OPTIMIZADO,
)


@settings(max_examples=200)
@given(a=st.integers(-500, 500), b=st.integers(-500, 500), **_CONTEXTO)
def test_p1_menos_stock_nunca_baja_el_pedido(a, b, modo, punto, demanda, en_camino, cobertura, factor, optimizado):
    menos, mas = sorted((float(a), float(b)))
    pedido_menos = _pedido(_fila(menos, punto=punto, demanda=demanda, en_camino=en_camino),
                           modo, cobertura, factor, optimizado)
    pedido_mas = _pedido(_fila(mas, punto=punto, demanda=demanda, en_camino=en_camino),
                         modo, cobertura, factor, optimizado)

    assert pedido_menos >= pedido_mas


@settings(max_examples=200)
@given(negativo=st.integers(-500, -1), verdadero=st.integers(0, 500), **_CONTEXTO)
def test_p2_la_cota_nunca_exagera_el_error(negativo, verdadero, modo, punto, demanda, en_camino, cobertura,
                                           factor, optimizado):
    def pedido(stock):
        return _pedido(_fila(float(stock), punto=punto, demanda=demanda, en_camino=en_camino),
                       modo, cobertura, factor, optimizado)

    informado = pedido(negativo) - pedido(0)
    contra_la_verdad = pedido(negativo) - pedido(verdadero)

    assert 0 <= informado <= contra_la_verdad


_LINEA = st.builds(
    LineaPar,
    sku=st.from_regex(r"[A-Z]{1,3}-[0-9]{1,4}", fullmatch=True),
    stock=st.integers(-300, -1).map(float),
    en_camino=st.none(),
    costo=st.one_of(st.none(), st.just(0.0), st.integers(1, 100_000).map(lambda c: c / 100)),
    pedido_tal_cual=st.integers(0, 1000).map(float),
    pedido_reparado=st.just(0.0),
)


@settings(max_examples=200)
@given(lineas=st.lists(_LINEA, max_size=40))
def test_p6_lo_no_medido_no_suma(lineas):
    medida = medir_de_mas(lineas)

    con_costo = [ln for ln in medida.lineas if ln.capital.valor is not None]
    assert medida.capital_parcial.chip == MEDIDO
    assert math.isclose(medida.capital_parcial.valor, math.fsum(ln.capital.valor for ln in con_costo), abs_tol=1e-6)
    falta_alguno = any(ln.capital.valor is None for ln in medida.lineas)
    assert (medida.capital_completo.chip == NO_MEDIDO) == falta_alguno
    if falta_alguno:
        assert medida.capital_completo.valor is None


@settings(max_examples=200)
@given(lineas=st.lists(_LINEA, max_size=40), factor=st.integers(1, 50))
def test_p7_escalar_los_costos_escala_el_capital_y_no_las_unidades(lineas, factor):
    escaladas = [ln if ln.costo is None else LineaPar(ln.sku, ln.stock, ln.en_camino, ln.costo * factor,
                                                      ln.pedido_tal_cual, ln.pedido_reparado)
                 for ln in lineas]

    base, escalada = medir_de_mas(lineas), medir_de_mas(escaladas)

    assert escalada.unidades == base.unidades
    assert math.isclose(escalada.capital_parcial.valor, base.capital_parcial.valor * factor, rel_tol=1e-9, abs_tol=1e-6)


# -- P3, P4, P5, P8, P9 y P10: sobre el informe armado -----------------------------------------

_D = date(2026, 3, 2)
_CODIGOS = st.lists(st.from_regex(r"[A-Z]{1,3}-[0-9]{1,4}", fullmatch=True), min_size=1, max_size=25, unique=True)
_SIN_BRECHA = BrechaPlazo(evaluados=3, con_brecha=0, muestras=(), caja_liberable=Dato(0.0, MEDIDO),
                          exposicion=Dato(0.0, MEDIDO))


@st.composite
def _archivos(draw, *, limpios: bool):
    """Stock, maestro, plazos y recepciones. Limpios: sin un solo defecto de las seis clases."""
    codigos = draw(_CODIGOS)
    piso = 0 if limpios else -60
    pares = [par(codigo, float(draw(st.integers(piso, 300))),
                 demanda=float(draw(st.integers(0, 40))),
                 en_camino=draw(st.one_of(st.none(), st.integers(0, 50).map(float))),
                 costo=draw(st.integers(1, 100_000)) / 100 if limpios else
                 draw(st.one_of(st.none(), st.integers(0, 100_000).map(lambda c: c / 100))))
             for codigo in codigos]
    dias = draw(st.lists(st.integers(1, 120), min_size=3, max_size=6, unique=True))
    plazos = [PlazoDeclarado(f"P{i}", float(d), "recepciones", proveedor=f"P{i}") for i, d in enumerate(dias)]
    minimo = 1 if limpios else -20
    fechas = [(_D, _D + timedelta(days=d)) for d in draw(st.lists(st.integers(minimo, 90), min_size=1, max_size=20))]
    return pares, codigos, plazos, fechas


def _informe(pares, codigos, plazos, fechas):
    return armar_informe(pares, politica="regla del cockpit", codigos_maestro=codigos, fechas=fechas,
                         plazos=plazos, brecha=_SIN_BRECHA)


def _firma(informe):
    """Lo que el informe dice, sin las etiquetas de los codigos (presentacion) ni las huellas."""
    return (
        informe.veredicto,
        tuple((h.clase, h.evaluado, h.estado, h.conteo, h.total, tuple((m.clave, m.dato) for m in h.metricas))
              for h in informe.hallazgos),
        informe.medida.unidades, informe.medida.capital_parcial, informe.medida.capital_completo,
    )


@settings(max_examples=100)
@given(archivos=_archivos(limpios=True))
def test_p3_un_archivo_limpio_da_sin_hallazgos(archivos):
    informe = _informe(*archivos)

    assert informe.veredicto == SIN_HALLAZGOS, informe.motivos
    assert all(h.conteo == 0 for h in informe.hallazgos)
    assert informe.medida.unidades == Dato(0.0, MEDIDO)


@settings(max_examples=100)
@given(archivos=_archivos(limpios=False))
def test_p4_reparar_deja_n1_en_cero(archivos):
    pares = archivos[0]
    reparados = [LineaPar(p.sku, max(p.stock, 0.0), p.en_camino, p.costo, p.pedido_reparado, p.pedido_reparado)
                 for p in pares]

    assert stock_negativo(reparados, medir_de_mas(reparados)).conteo == 0
    assert medir_de_mas(reparados).unidades == Dato(0.0, MEDIDO)


@settings(max_examples=100)
@given(archivos=_archivos(limpios=False), data=st.data())
def test_p5_lo_cosmetico_no_cambia_el_informe(archivos, data):
    pares, codigos, plazos, fechas = archivos
    orden = data.draw(st.permutations(range(len(pares))))
    disfraz = data.draw(st.lists(st.sampled_from(["lower", "pad", "same"]), min_size=len(pares), max_size=len(pares)))

    def vestir(codigo, como):
        return codigo.lower() if como == "lower" else f"  {codigo} " if como == "pad" else codigo

    vestidos = [LineaPar(vestir(pares[i].sku, disfraz[i]), *astuple_sin_sku(pares[i])) for i in orden]
    maestro = [vestir(c, "lower") for c in reversed(codigos)]

    assert _firma(_informe(vestidos, maestro, plazos, list(reversed(fechas)))) == _firma(_informe(*archivos))


def astuple_sin_sku(linea: LineaPar) -> tuple:
    return (linea.stock, linea.en_camino, linea.costo, linea.pedido_tal_cual, linea.pedido_reparado)


@settings(max_examples=50)
@given(archivos=_archivos(limpios=False))
def test_p8_dos_corridas_dan_el_mismo_json(archivos):
    primero, segundo = _informe(*archivos), _informe(*archivos)

    assert json.dumps(primero.to_dict(), sort_keys=True) == json.dumps(segundo.to_dict(), sort_keys=True)


_CON_DISFRAZ = st.lists(st.tuples(st.sampled_from(["A-1", "A-2", "B-7", "C-3", "D-9", "E-5"]),
                                  st.sampled_from([str.upper, str.lower, lambda s: f" {s} "])), max_size=8)


@settings(max_examples=200)
@given(stock=_CON_DISFRAZ, maestro=_CON_DISFRAZ)
def test_p9_los_huerfanos_parten_el_conjunto(stock, maestro):
    lado_a = [f(c) for c, f in stock]
    lado_b = [f(c) for c, f in maestro]

    coinciden, solo_a, solo_b = (frozenset(map(plegar_codigo, g)) for g in particion_de_codigos(lado_a, lado_b))
    al_reves = [frozenset(map(plegar_codigo, g)) for g in particion_de_codigos(lado_b, lado_a)]

    todos = set(map(plegar_codigo, lado_a)) | set(map(plegar_codigo, lado_b))
    assert coinciden | solo_a | solo_b == todos
    assert not (coinciden & solo_a or coinciden & solo_b or solo_a & solo_b)
    assert al_reves == [coinciden, solo_b, solo_a]


@settings(max_examples=200)
@given(dias=st.lists(st.integers(-60, 90), max_size=30), corrimiento=st.integers(-400, 400))
def test_p10_una_fecha_se_marca_si_y_solo_si_la_recepcion_va_antes_de_la_orden(dias, corrimiento):
    fechas = [(_D, _D + timedelta(days=d)) for d in dias]
    corridas = [(o + timedelta(days=corrimiento), r + timedelta(days=corrimiento)) for o, r in fechas]

    hallazgo = fechas_invertidas(fechas)

    assert hallazgo.conteo == sum(1 for d in dias if d < 0)
    assert fechas_invertidas(corridas) == hallazgo
