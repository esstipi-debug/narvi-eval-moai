"""Firma de Campbell con ajustes agrupados por dia: la variante V2 de la enmienda del 2026-10-30.

Enmienda al pre-registro (2026-10-30, ``5eff33c``), fijada antes de correr un solo mundo de esta variante.

**Por que existe.** El contraste pre-registrado (``firma_campbell``, V1) trata cada documento
de ajuste como independiente: bajo H0 cada uno cae en un dia con probabilidad proporcional
a la actividad. Una sesion de conteo no funciona asi: deja varios documentos el MISMO dia,
y con los documentos agrupados la nula binomial queda angosta. La corrida publicada lo
midio sin umbral: con un efecto diario gamma de forma 2, V1 dispara en 7,0% de los mundos
limpios, no en 5%.

**Que no cambia.** V2 llama a V1 tal cual (``contrastar_campbell``) y lo devuelve entero
en ``pre_registrado``: misma lectura del archivo sucio, mismo estadistico ``T`` (documentos
en los ultimos ``k`` dias habiles), mismo R, misma unidad (el documento). Solo cambia la
distribucion nula contra la que se lee ``T``.

**El modelo.** Cada dia habil tiene un factor multiplicativo con media 1 y forma ``kappa``
(varianza ``1/kappa``), independiente entre dias e igual para todos: la forma que siembra
``ParametrosCampbell.dispersion_dia``. Condicional al total del mes ``N_m``, la ventana es

    X_m | N_m ~ BetaBinomial(N_m, kappa * D_m * s_m, kappa * D_m * (1 - s_m))

con ``s_m`` la participacion de la actividad de la ventana y ``D_m`` los dias efectivos
(``dias_efectivos``). Con actividad pareja ``D_m`` es la cantidad de dias habiles y la
Beta-Binomial es exacta: el reparto entre dias es una Dirichlet y la ventana la agrega.
Con un cierre mas activo -- el +50% legitimo de H3 -- ``D_m`` baja y la nula se ensancha,
porque tres dias cargados pesan como menos dias independientes.

**Kappa se estima SOLO fuera de la ventana** (``estimar_dispersion``), para que una firma
sembrada en el cierre no ensanche su propia vara. Por mes, la chi-cuadrado de Pearson de
los conteos diarios contra la actividad, y la igualdad de momentos

    sum_m [X2_m - (D'_m - 1)] = sum_m (N'_m - 1)(1 - q_m) / (kappa + q_m),   q_m = sum pi_d^2

exacta con actividad pareja. Sin exceso sobre Poisson ``kappa = inf`` y V2 es V1 p-valor por
p-valor: la variante nunca achica la vara por debajo de la pre-registrada.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd
from scipy.optimize import brentq
from scipy.stats import betabinom, binom

from src.diag_institucional.firma_campbell import (
    ALFA,
    K_DIAS_CIERRE,
    MAX_CONVOLUCION_DIRECTA,
    PERIODO_MES,
    Contraste,
    FirmaCampbell,
    Periodo,
    _Base,
    _base,
    _base_desde_conteos,
    _cola_superior,
    _convolucionar,
    _lectura_partida,
    contrastar_campbell,
    contrastar_campbell_conteos,
)

#: Cota inferior de kappa. Con todos los documentos de cada mes en un mismo dia la raiz es 0
#: y la Beta-Binomial degenera.
KAPPA_MINIMA = 1e-3
#: Para comparar un dia contra otro hacen falta dos documentos y dos dias fuera de la ventana.
MINIMO_FUERA = 2


@dataclass(frozen=True)
class DispersionDiaria:
    """La forma ``kappa`` del efecto diario, estimada con los dias fuera de la ventana.

    ``kappa = inf`` en dos casos que se distinguen: sin exceso sobre Poisson
    (``estimable=True``) o sin un mes con dos documentos y dos dias fuera de la ventana
    (``estimable=False``). En los dos la nula es la binomial de V1.
    """

    kappa: float
    exceso_chi2: float
    meses: int
    estimable: bool


@dataclass(frozen=True)
class FirmaCampbellDispersion:
    """V2: el contraste pre-registrado entero, la dispersion estimada y el contraste nuevo."""

    pre_registrado: FirmaCampbell
    dispersion: DispersionDiaria
    dias_efectivos: tuple[float, ...]
    contraste: Contraste


def dias_efectivos(actividad: np.ndarray, cierre: np.ndarray) -> float:
    """``s(1-s) A^2 / ((1-s)^2 sum_ventana a^2 + s^2 sum_fuera a^2)`` para un mes.

    Es la cantidad de dias independientes que daria la misma varianza a la participacion
    de la ventana; con actividad pareja, los dias habiles del mes.
    """
    a = np.asarray(actividad, dtype=float)
    ventana = np.asarray(cierre, dtype=bool)
    total = float(a.sum())
    s = float(a[ventana].sum()) / total
    if not 0.0 < s < 1.0:
        return float(a.size)
    varianza = (1.0 - s) ** 2 * float(np.sum(a[ventana] ** 2)) + s**2 * float(np.sum(a[~ventana] ** 2))
    return s * (1.0 - s) * total**2 / varianza


def estimar_dispersion(
    conteos: np.ndarray,
    actividad: np.ndarray,
    meses: np.ndarray,
    cierre: np.ndarray,
) -> DispersionDiaria:
    """``kappa`` por momentos sobre los dias FUERA de la ventana (un renglon por dia habil).

    ``meses`` es el periodo de cada dia: el mes por defecto, o la etiqueta de un periodo
    anual (``firma_campbell.periodos_de``).
    """
    conteos = np.asarray(conteos, dtype=float)
    actividad = np.asarray(actividad, dtype=float)
    chi2, grados, pesos, qs = 0.0, 0, [], []
    for mes in np.unique(meses):
        fuera = (meses == mes) & ~cierre
        n, d = float(conteos[fuera].sum()), int(fuera.sum())
        if n < MINIMO_FUERA or d < MINIMO_FUERA:
            continue
        pi = actividad[fuera] / actividad[fuera].sum()
        esperado = n * pi
        chi2 += float(np.sum((conteos[fuera] - esperado) ** 2 / esperado))
        grados += d - 1
        q = float(np.sum(pi**2))
        pesos.append((n - 1.0) * (1.0 - q))
        qs.append(q)
    if not pesos:
        return DispersionDiaria(kappa=math.inf, exceso_chi2=0.0, meses=0, estimable=False)
    exceso = chi2 - grados
    if exceso <= 0.0:
        return DispersionDiaria(kappa=math.inf, exceso_chi2=exceso, meses=len(pesos), estimable=True)
    w, q = np.array(pesos), np.array(qs)

    def falta(kappa: float) -> float:
        return float(np.sum(w / (kappa + q))) - exceso

    if falta(KAPPA_MINIMA) <= 0.0:
        kappa = KAPPA_MINIMA
    else:
        alto = 1.0
        while falta(alto) > 0.0:
            alto *= 2.0
        kappa = float(brentq(falta, KAPPA_MINIMA, alto, xtol=1e-12, rtol=1e-12))
    return DispersionDiaria(kappa=kappa, exceso_chi2=exceso, meses=len(pesos), estimable=True)


def distribucion_nula_beta_binomial(
    ensayos: np.ndarray,
    probabilidades: np.ndarray,
    dias: np.ndarray,
    kappa: float,
) -> np.ndarray:
    """PMF de ``T = sum_m X_m`` con ``X_m ~ BB(N_m, kappa D_m s_m, kappa D_m (1 - s_m))``.

    ``kappa = inf`` (o una ventana con participacion 0 o 1) es la binomial, con las mismas
    operaciones que ``firma_campbell.distribucion_nula``: el resultado es identico.
    """
    return _convolucionar(_pmfs_beta_binomiales(ensayos, probabilidades, dias, kappa))


def _pmfs_beta_binomiales(
    ensayos: np.ndarray, probabilidades: np.ndarray, dias: np.ndarray, kappa: float
) -> list[np.ndarray]:
    pmfs = []
    for n, s, d in zip(
        np.asarray(ensayos, dtype=int),
        np.asarray(probabilidades, dtype=float),
        np.asarray(dias, dtype=float),
        strict=True,
    ):
        if n <= 0:
            continue
        valores = np.arange(n + 1)
        if math.isinf(kappa) or not 0.0 < s < 1.0:
            pmfs.append(binom.pmf(valores, n, s))
        else:
            pmfs.append(betabinom.pmf(valores, n, kappa * d * s, kappa * d * (1.0 - s)))
    return pmfs


def _contraste(pmf: np.ndarray, ensayos: np.ndarray, probs: np.ndarray, observado: int, alfa: float) -> Contraste:
    """La misma lectura que ``firma_campbell._contraste``, sobre una PMF dada."""
    cola = _cola_superior(pmf)
    if observado <= 0:
        p = 1.0
    elif observado >= cola.size:
        p = 0.0
    else:
        p = float(cola[observado])
    criticos = np.flatnonzero(cola <= alfa)
    return _contraste_desde(p, float(cola[criticos[0]]) if criticos.size else 0.0, ensayos, probs, observado, alfa)


def _contraste_desde(
    p: float, tamano: float, ensayos: np.ndarray, probs: np.ndarray, observado: int, alfa: float
) -> Contraste:
    esperado = float(np.sum(ensayos * probs))
    return Contraste(
        estadistico=int(observado),
        esperado=esperado,
        r_agregado=observado / esperado if esperado > 0 else None,
        p_valor=p,
        tamano=tamano,
        dispara=p <= alfa,
    )


def contrastar_campbell_dispersion(
    ajustes: pd.DataFrame,
    actividad: pd.DataFrame,
    *,
    k: int = K_DIAS_CIERRE,
    alfa: float = ALFA,
    periodo: Periodo = PERIODO_MES,
) -> FirmaCampbellDispersion:
    """V2: el contraste pre-registrado normalizado, leido contra la nula Beta-Binomial."""
    v1 = contrastar_campbell(ajustes, actividad, k=k, alfa=alfa, periodo=periodo)
    return _con_dispersion(v1, _base(ajustes, actividad, k, periodo), alfa)


def contrastar_campbell_dispersion_conteos(
    conteos: pd.DataFrame,
    actividad: pd.DataFrame,
    *,
    k: int = K_DIAS_CIERRE,
    alfa: float = ALFA,
    periodo: Periodo = PERIODO_MES,
) -> FirmaCampbellDispersion:
    """V2 desde documentos por dia (``fecha``, ``documentos``)."""
    v1 = contrastar_campbell_conteos(conteos, actividad, k=k, alfa=alfa, periodo=periodo)
    return _con_dispersion(v1, _base_desde_conteos(conteos, actividad, k, periodo), alfa)


def _con_dispersion(v1: FirmaCampbell, base: _Base, alfa: float) -> FirmaCampbellDispersion:
    conteos = np.bincount(np.searchsorted(base.dias, base.dias_ajuste), minlength=base.dias.size)
    dispersion = estimar_dispersion(conteos, base.movimientos, base.periodo_dia, base.cierre)
    dias = tuple(
        dias_efectivos(base.movimientos[base.periodo_dia == etiqueta], base.cierre[base.periodo_dia == etiqueta])
        for etiqueta in np.unique(base.periodo_dia)
    )
    ensayos = np.array([p.ajustes for p in v1.periodos], dtype=int)
    probs = np.array([p.participacion_actividad for p in v1.periodos])
    observado = v1.normalizado.estadistico
    if int(np.sum(ensayos)) > MAX_CONVOLUCION_DIRECTA:
        pmfs = _pmfs_beta_binomiales(ensayos, probs, np.array(dias), dispersion.kappa)
        p, tamano = _lectura_partida(pmfs, observado, alfa)
        contraste = _contraste_desde(p, tamano, ensayos, probs, observado, alfa)
    else:
        pmf = distribucion_nula_beta_binomial(ensayos, probs, np.array(dias), dispersion.kappa)
        contraste = _contraste(pmf, ensayos, probs, observado, alfa)
    return FirmaCampbellDispersion(
        pre_registrado=v1,
        dispersion=dispersion,
        dias_efectivos=dias,
        contraste=contraste,
    )
