"""El contrafactual del Pre-Flight y el veredicto.

La resta es la de ``webapp/demo_gap_value.py`` llevada a la regla del cockpit: la misma politica
corrida dos veces, una sobre el dato tal cual y otra sobre el dato con el defecto llevado al
valor fisico posible mas cercano. Para el stock negativo ese valor es cero: el estante no baja de
cero, asi que lo que la politica pide de mas al leer un negativo es una COTA INFERIOR del error
(``tests/test_preflight_propiedades.py``, P2: contra cualquier stock verdadero >= 0, el error
real es igual o mayor).

El capital es el de S4: unidades de mas por costo unitario. No es un costo -- es plata que se
inmoviliza --, y el costo de mantenerla no se mide porque falta cuanto tiempo queda el exceso.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

from src.diag_institucional.monto_en_juego import MEDIDO, SIN_MEDIR, Dato
from src.preflight.hallazgos import (
    ERROR_MEDIDO,
    N1,
    N6B,
    NO_SE_PUEDE_AFIRMAR,
    SIN_HALLAZGOS,
    Hallazgo,
    LineaContrafactual,
    LineaPar,
    MedidaDeMas,
    plegar_codigo,
)


def costo_valido(costo: float | None) -> float | None:
    """El costo si sirve para valorizar: finito y mayor que cero. Si no, ``None``.

    Un costo 0 no es un costo medido: es el hueco que deja una carga incompleta, y multiplicar
    por el diria que esas unidades no valen nada (``src/simworld/lens.py::inject_zero_cost``).
    """
    if costo is None or not math.isfinite(costo) or costo <= 0:
        return None
    return costo


def _capital(de_mas: float, costo: float | None) -> Dato:
    if de_mas == 0:
        return Dato(0.0, MEDIDO)
    return SIN_MEDIR if costo is None else Dato(de_mas * costo, MEDIDO)


def _orden(linea: LineaContrafactual) -> tuple:
    return (-linea.de_mas, plegar_codigo(linea.sku), linea.sku)


def medir_de_mas(pares: Sequence[LineaPar]) -> MedidaDeMas:
    """Lo que la politica pide de mas en las filas con stock negativo, con su capital.

    Una fila con stock negativo y sin senal de planificacion no tiene linea: la politica no la
    planifica, su efecto no se mide y se cuenta en ``sin_senal``. Las unidades siempre se miden;
    el capital de una linea sin costo valido queda sin medir, y entonces el total completo
    tambien. El parcial suma lo que si se valorizo.
    """
    lineas: list[LineaContrafactual] = []
    sin_senal = 0
    for par in pares:
        if not par.stock < 0:
            continue
        if par.pedido_tal_cual is None or par.pedido_reparado is None:
            sin_senal += 1
            continue
        de_mas = par.pedido_tal_cual - par.pedido_reparado
        costo = costo_valido(par.costo)
        lineas.append(LineaContrafactual(
            sku=par.sku, stock=par.stock, pedido_tal_cual=par.pedido_tal_cual,
            pedido_reparado=par.pedido_reparado, de_mas=de_mas, costo=costo, capital=_capital(de_mas, costo),
        ))
    lineas.sort(key=_orden)
    medidos = [ln.capital.valor for ln in lineas if ln.capital.valor is not None]
    parcial = Dato(math.fsum(medidos), MEDIDO)
    completo = parcial if len(medidos) == len(lineas) else SIN_MEDIR
    return MedidaDeMas(lineas=tuple(lineas), unidades=Dato(math.fsum(ln.de_mas for ln in lineas), MEDIDO),
                       capital_parcial=parcial, capital_completo=completo, sin_senal=sin_senal)


def _caja_liberable(hallazgos: Sequence[Hallazgo]) -> float:
    for hallazgo in hallazgos:
        if hallazgo.clase == N6B and hallazgo.evaluado:
            for metrica in hallazgo.metricas:
                if metrica.clave == "caja_liberable" and metrica.dato.valor is not None:
                    return metrica.dato.valor
    return 0.0


def _sin_evaluar(hallazgos: Sequence[Hallazgo]) -> list[str]:
    return [f"{h.clase} ({h.nombre}): no evaluado. {h.detalle}" for h in hallazgos if not h.evaluado]


def veredicto(hallazgos: Sequence[Hallazgo], medida: MedidaDeMas,
              bloqueos: Sequence[str] = ()) -> tuple[str, tuple[str, ...]]:
    """``error_medido``, ``sin_hallazgos`` o ``no_se_puede_afirmar``, con sus motivos.

    * ``error_medido``: hay unidades de mas medidas (N1) o caja liberable medida (N6b). Los
      motivos dicen cuanto y, ademas, que quedo sin evaluar.
    * ``sin_hallazgos``: todas las clases se evaluaron y ninguna encontro nada. Nunca sale con
      una clase sin evaluar: un archivo que falta no es un archivo limpio.
    * ``no_se_puede_afirmar``: cualquier otro caso, con cada clase sin evaluar y cada hallazgo
      sin efecto medido. Un bloqueo (un codigo repetido) gana siempre y va primero.
    """
    if bloqueos:
        return NO_SE_PUEDE_AFIRMAR, (*bloqueos, *_sin_evaluar(hallazgos))
    unidades = medida.unidades.valor or 0.0
    caja = _caja_liberable(hallazgos)
    if unidades > 0 or caja > 0:
        motivos = []
        if unidades > 0:
            motivos.append(f"{N1}: la política pide {unidades:g} unidades de más por leer stock negativo.")
        if caja > 0:
            motivos.append(f"{N6B}: el plazo observado libera {caja:,.0f} de buffer que el declarado sostiene.")
        return ERROR_MEDIDO, (*motivos, *_sin_evaluar(hallazgos))
    sin_evaluar = _sin_evaluar(hallazgos)
    encontrados = [f"{h.clase} ({h.nombre}): {h.conteo} caso(s), sin error medido en plata."
                   for h in hallazgos if h.encontro]
    if not sin_evaluar and not encontrados:
        return SIN_HALLAZGOS, ()
    return NO_SE_PUEDE_AFIRMAR, (*sin_evaluar, *encontrados)
