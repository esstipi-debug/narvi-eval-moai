"""Barrido de cumplimiento: a partir de que fraccion de rodeo la capa deja de convenir.

Pieza P7 de la tesis v2 de sincronizacion (§6 paso 1): la capa se rodea si rodearla conviene, y una capa que la gente rodea no sincroniza nada.
Este modulo corre ``src.stress_simulation`` sobre una grilla de fracciones de rodeo y varias semillas,
y devuelve la curva de la VENTAJA (ganancia neta del escenario gobernado menos la del sin gobierno,
en USD por horizonte) segun la fraccion.

**El quiebre solo existe contra un costo.** En la simulacion ninguna decision gobernada es peor que su
par sin gobierno, asi que con rodeo total los dos escenarios son el mismo y la ventaja es cero; antes
de eso es positiva. "Deja de convenir" pregunta entonces otra cosa: desde que rodeo la ventaja ya no
paga lo que cuesta operar la capa (licencia, gente). Ese costo no lo sabe la simulacion: lo declara
quien pregunta, y ``frontera`` lo expresa como fraccion de la ventaja con cumplimiento total para no
inventar un precio en dolares.

Puro y determinista: misma grilla y mismas semillas, mismo resultado.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, replace
from typing import Optional, Sequence

from src.stress_simulation import StressSimulationConfig, run_stress_simulation

#: Costos de la capa de la frontera por omision, como fraccion de la ventaja con cumplimiento total.
FRACCIONES_DE_COSTO = (0.0, 0.25, 0.5, 0.75)


@dataclass(frozen=True)
class PuntoDelBarrido:
    """Una corrida: una semilla con una fraccion de rodeo."""

    semilla: int
    fraccion: float
    #: Ganancia neta gobernada menos sin gobierno, USD por horizonte.
    ventaja: float
    #: Desglose por mecanismo (A menos B, USD): multas del Tier-1 evitadas por la reserva, recargo
    #: aereo ahorrado por planificar, merma evitada por el markdown. La ventaja ademas incluye el
    #: efecto en venta y costo de lo que se vende distinto (spot negado, markdown a menor precio).
    multas_evitadas: float
    flete_ahorrado: float
    merma_evitada: float
    fraccion_realizada: float
    #: Fill del spot que paso por la compuerta y del que la rodeo (``None`` si no hubo de esa clase).
    fill_cumple: Optional[float]
    fill_rodea: Optional[float]


@dataclass(frozen=True)
class Barrido:
    fracciones: tuple[float, ...]
    semillas: tuple[int, ...]
    puntos: tuple[PuntoDelBarrido, ...]

    def curva(self, semilla: Optional[int] = None) -> tuple[tuple[float, float], ...]:
        """``(fraccion, ventaja)`` por fraccion; con ``semilla=None``, la media sobre las semillas."""
        filas = []
        for f in self.fracciones:
            ventajas = [p.ventaja for p in self.puntos
                        if p.fraccion == f and (semilla is None or p.semilla == semilla)]
            if not ventajas:
                raise ValueError(f"semilla {semilla} no esta en el barrido")
            filas.append((f, statistics.fmean(ventajas)))
        return tuple(filas)


@dataclass(frozen=True)
class QuiebreSegunCosto:
    """El quiebre para un costo de la capa."""

    #: Costo de la capa como fraccion de la ventaja media con cumplimiento total.
    fraccion_de_costo: float
    #: El mismo costo en USD por horizonte (igual para toda semilla: la capa cuesta lo que cuesta).
    costo_capa: float
    #: Sobre la curva media; ``None`` si la ventaja nunca baja hasta el costo.
    quiebre_medio: Optional[float]
    #: Sobre la curva de cada semilla, en el orden de ``Barrido.semillas``.
    quiebres_por_semilla: tuple[Optional[float], ...]


def barrer(
    fracciones: Sequence[float],
    semillas: Sequence[int],
    base: Optional[StressSimulationConfig] = None,
) -> Barrido:
    """Corre la simulacion para cada semilla y cada fraccion de rodeo (validadas por la config)."""
    fracciones = tuple(sorted(set(float(f) for f in fracciones)))
    semillas = tuple(semillas)
    if not fracciones or not semillas:
        raise ValueError("el barrido necesita al menos una fraccion y una semilla")
    cfg = base or StressSimulationConfig()
    puntos = []
    for semilla in semillas:
        for f in fracciones:
            res = run_stress_simulation(replace(cfg, random_seed=semilla, bypass_fraction=f))
            puntos.append(PuntoDelBarrido(
                semilla=semilla, fraccion=f, ventaja=res.profit_delta,
                multas_evitadas=res.penalty_avoided, flete_ahorrado=res.freight_savings,
                merma_evitada=res.spoilage_saved,
                fraccion_realizada=res.realized_bypass_fraction,
                fill_cumple=res.spot_fill_compliant, fill_rodea=res.spot_fill_bypass))
    return Barrido(fracciones=fracciones, semillas=semillas, puntos=tuple(puntos))


def punto_de_quiebre(curva: Sequence[tuple[float, float]], costo_capa: float) -> Optional[float]:
    """Primera fraccion de rodeo en la que la ventaja ya no supera el costo de la capa.

    Interpola linealmente entre los dos puntos de la grilla que encierran el cruce. Devuelve la
    primera fraccion de la grilla si la ventaja ya arranca sin pagar el costo, y ``None`` si nunca
    baja hasta el. Es el PRIMER cruce: una curva con ruido puede volver a subir, y lo que importa es
    desde cuando la capa deja de pagarse.
    """
    if not curva:
        raise ValueError("la curva esta vacia")
    if not (math.isfinite(costo_capa) and costo_capa >= 0):
        raise ValueError(f"costo_capa must be a finite amount >= 0, got {costo_capa!r}")
    puntos = sorted(curva)
    if puntos[0][1] <= costo_capa:
        return puntos[0][0]
    for (f0, v0), (f1, v1) in zip(puntos, puntos[1:]):
        if v1 <= costo_capa:
            return f0 + (v0 - costo_capa) / (v0 - v1) * (f1 - f0)
    return None


def frontera(
    barrido: Barrido,
    fracciones_de_costo: Sequence[float] = FRACCIONES_DE_COSTO,
) -> tuple[QuiebreSegunCosto, ...]:
    """El quiebre para cada costo de la capa, expresado como fraccion de la ventaja con cumplimiento total."""
    if 0.0 not in barrido.fracciones:
        raise ValueError("la frontera necesita la corrida con cumplimiento total (fraccion 0.0)")
    curva_media = barrido.curva()
    ventaja_total = dict(curva_media)[0.0]
    if ventaja_total <= 0:
        # Todo costo seria cero y el quiebre saldria en la primera fraccion: un numero que parece
        # una medicion sin serlo. Sin ventaja con cumplimiento total no hay costo de capa que medir.
        raise ValueError(f"la ventaja con cumplimiento total es {ventaja_total}: no hay quiebre que medir")
    filas = []
    for fc in fracciones_de_costo:
        costo = fc * ventaja_total
        filas.append(QuiebreSegunCosto(
            fraccion_de_costo=fc,
            costo_capa=costo,
            quiebre_medio=punto_de_quiebre(curva_media, costo),
            quiebres_por_semilla=tuple(punto_de_quiebre(barrido.curva(s), costo) for s in barrido.semillas),
        ))
    return tuple(filas)
