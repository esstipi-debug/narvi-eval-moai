"""Barrido de cumplimiento: curva de la ventaja de la capa segun la fraccion de rodeo, y su quiebre.

La ventaja es lo que el escenario gobernado gana sobre el sin gobierno en el horizonte. El quiebre es
la fraccion de rodeo desde la que esa ventaja ya no paga lo que cuesta operar la capa: sin costo, la
capa nunca rinde menos que no tenerla (con rodeo total los dos escenarios son el mismo), asi que el
quiebre solo tiene sentido contra un costo declarado.
"""

from __future__ import annotations

import math

import pytest

from src.barrido_cumplimiento import barrer, frontera, punto_de_quiebre

# -- punto_de_quiebre: aritmetica pura sobre una curva ------------------------------------


def test_quiebre_cero_si_el_costo_ya_supera_la_ventaja():
    assert punto_de_quiebre(((0.0, 10.0), (1.0, 0.0)), costo_capa=12.0) == 0.0


def test_quiebre_none_si_nunca_se_cruza():
    assert punto_de_quiebre(((0.0, 10.0), (1.0, 5.0)), costo_capa=2.0) is None


def test_quiebre_interpola():
    assert punto_de_quiebre(((0.0, 10.0), (0.5, 6.0), (1.0, 0.0)), costo_capa=3.0) == pytest.approx(0.75)


def test_quiebre_es_el_primer_cruce():
    """Una curva con ruido puede volver a subir: el quiebre es la primera vez que deja de pagar."""
    curva = ((0.0, 10.0), (0.4, 2.0), (0.6, 8.0), (1.0, 0.0))

    assert punto_de_quiebre(curva, costo_capa=4.0) == pytest.approx(0.3)


def test_quiebre_ordena_la_curva():
    assert punto_de_quiebre(((1.0, 0.0), (0.0, 10.0)), costo_capa=5.0) == pytest.approx(0.5)


@pytest.mark.parametrize("costo", [-1.0, math.nan, math.inf])
def test_quiebre_rechaza_un_costo_sin_sentido(costo):
    with pytest.raises(ValueError, match="costo_capa"):
        punto_de_quiebre(((0.0, 10.0), (1.0, 0.0)), costo_capa=costo)


def test_quiebre_rechaza_una_curva_vacia():
    with pytest.raises(ValueError, match="curva"):
        punto_de_quiebre((), costo_capa=1.0)


# -- barrer y frontera: sobre la simulacion real -------------------------------------------


def test_barrer_es_determinista_y_completo():
    a = barrer((0.0, 0.5, 1.0), (42, 1000))
    b = barrer((0.0, 0.5, 1.0), (42, 1000))

    assert a == b
    assert len(a.puntos) == 6
    assert a.fracciones == (0.0, 0.5, 1.0)
    assert a.semillas == (42, 1000)
    # Con rodeo total los dos escenarios son el mismo: la ventaja es exactamente cero, y tambien
    # cada mecanismo por separado.
    for p in a.puntos:
        if p.fraccion == 1.0:
            assert p.ventaja == p.multas_evitadas == p.flete_ahorrado == p.merma_evitada == 0.0
    curva = a.curva()
    assert [f for f, _ in curva] == [0.0, 0.5, 1.0]
    assert curva[0][1] > curva[1][1] > curva[2][1] == 0.0


def test_la_curva_de_una_semilla_es_la_de_esa_semilla():
    barrido = barrer((0.0, 1.0), (42, 1000))

    assert barrido.curva(42)[0][1] == 59541.05  # la ventaja de la semilla 42 publicada hoy


def test_cada_punto_trae_su_desglose_por_mecanismo():
    """Multas del Tier-1 evitadas, recargo aereo ahorrado y merma evitada, como en la comparacion."""
    (punto,) = barrer((0.0,), (42,)).puntos

    assert (punto.multas_evitadas, punto.flete_ahorrado, punto.merma_evitada) == (42885.0, 6776.0, 15911.55)


def test_frontera_usa_la_ventaja_con_cumplimiento_total():
    barrido = barrer((0.0, 0.5, 1.0), (42, 1000))
    ventaja_total = barrido.curva()[0][1]

    sin_costo, mitad = frontera(barrido, (0.0, 0.5))

    assert sin_costo.costo_capa == 0.0
    assert sin_costo.quiebre_medio == 1.0          # sin costo, recien con rodeo total
    assert mitad.costo_capa == pytest.approx(0.5 * ventaja_total)
    assert 0.0 < mitad.quiebre_medio < 1.0
    assert len(mitad.quiebres_por_semilla) == 2


def test_frontera_rechaza_una_capa_sin_ventaja():
    """Si con cumplimiento total la capa no gana nada, todo costo es cero y el quiebre saldria 0:
    un numero que parece una medicion y no lo es. Tiene que fallar."""
    from src.barrido_cumplimiento import Barrido, PuntoDelBarrido

    sin_ventaja = Barrido(fracciones=(0.0, 1.0), semillas=(1,), puntos=tuple(
        PuntoDelBarrido(semilla=1, fraccion=f, ventaja=0.0, multas_evitadas=0.0, flete_ahorrado=0.0,
                        merma_evitada=0.0, fraccion_realizada=f, fill_cumple=None, fill_rodea=None)
        for f in (0.0, 1.0)))

    with pytest.raises(ValueError, match="ventaja"):
        frontera(sin_ventaja, (0.5,))


def test_frontera_exige_la_fraccion_cero():
    """Sin la corrida con cumplimiento total no hay contra que medir el costo de la capa."""
    with pytest.raises(ValueError, match="0.0"):
        frontera(barrer((0.5, 1.0), (42,)), (0.25,))
