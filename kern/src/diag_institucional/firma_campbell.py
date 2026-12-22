"""Firma de Campbell desde registros Nivel 0 (capa 3): ajustes amontonados en el cierre.

El libro (seccion 2.1, l.414-448) trae la ley de Campbell -- cuanto
mas se usa un indicador para decidir, mas presion hay para corromperlo -- y su
formalizacion: con la deteccion barata y el indicador pagado, el esfuerzo se corre de la
verificacion fisica a la alteracion del registro. El sintoma observable sin entrar a planta
es temporal: los ajustes de inventario se amontonan en los ultimos dias del periodo, que
es cuando el numero se mira.

**El pre-registro (seccion 5) fija el contraste.** Por periodo (mes):

    R = participacion de los ajustes en los ultimos k = 3 dias habiles
        / participacion de la actividad fisica en esos mismos dias

H0: R = 1, unilateral, por permutacion de las fechas de ajuste dentro del periodo
ponderada por actividad, alfa = 0,05, agregado sobre los 12 periodos. Normalizar por
actividad es lo que separa un cierre con mas trabajo legitimo (mas recepciones, mas
despachos, mas ajustes en proporcion) del maquillaje de cierre.

**Como se calcula, y que se declara.**

- La UNIDAD es el documento de ajuste (``registros.leer_ajustes``): una doble exportacion
  repite el documento y no puede contar dos veces.
- El agregado sobre los periodos es ``T = sum_m X_m``, los documentos que cayeron en la
  ventana de cierre. Bajo H0 cada documento cae en un dia con probabilidad proporcional a
  la actividad de ese dia, independiente de los demas, asi que ``X_m ~ Binomial(N_m, s_m)``
  con ``s_m`` la participacion de la actividad de la ventana. Su suma es la distribucion
  EXACTA de la permutacion ponderada -- el limite de infinitas permutaciones -- y se
  obtiene convolucionando doce binomiales. ``p_valor_permutacion`` hace la permutacion
  literal (Monte Carlo) para verificar que coinciden; la evaluacion usa la exacta porque
  no tiene error de Monte Carlo. ``R_agregado = T / sum_m N_m s_m``.
- Una distribucion discreta no alcanza alfa exacto: ``tamano`` es la probabilidad EXACTA
  de disparar bajo H0 para los ``N_m`` y ``s_m`` observados, la tasa de falsos positivos
  esperada sin ruido de muestreo.
- La version SIN normalizar reemplaza ``s_m`` por ``k / dias_habiles_m`` (H0: ajustes
  uniformes entre dias). Existe solo para mostrar en H3 por que hace falta normalizar.
- Los dias habiles son los del archivo de actividad con movimientos > 0. Un ajuste
  fechado fuera de ellos no tiene probabilidad bajo H0; se excluye y se cuenta.

**Periodos anuales y conteos (enmienda del 2026-11-03).** El periodo es el mes por
defecto. ``periodo=(mes, dia)`` usa periodos anuales que cierran ese dia, como el año fiscal
de EE.UU. ``(9, 30)``; la ventana sigue siendo los ultimos ``k`` dias habiles de cada
periodo. ``contrastar_campbell_conteos`` recibe documentos por dia en vez de una fila por
documento, para registros que solo publican agregados. Con mas de
``MAX_CONVOLUCION_DIRECTA`` documentos la PMF de ``T`` no se arma entera: la cola se suma
contra la del ultimo periodo (``_lectura_partida``), con el mismo resultado exacto.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd
from scipy.stats import binom

from src.diag_institucional.registros import Lectura, leer_actividad, leer_ajustes

K_DIAS_CIERRE = 3
ALFA = 0.05
PERIODO_MES = "mes"

#: Arriba de este total de documentos la PMF completa de ``T`` no se arma (convolucion
#: directa, cuadratica): ver ``_lectura_partida``.
MAX_CONVOLUCION_DIRECTA = 200_000

Periodo = str | tuple[int, int]


def periodos_de(dias: np.ndarray, periodo: Periodo = PERIODO_MES) -> np.ndarray:
    """El periodo de cada dia: su mes, o la fecha de cierre de su periodo anual ``(mes, dia)``."""
    dias = np.asarray(dias, dtype="datetime64[D]")
    if periodo == PERIODO_MES:
        return dias.astype("datetime64[M]")
    if not (isinstance(periodo, tuple) and len(periodo) == 2):
        raise ValueError(f"periodo desconocido: {periodo!r}")
    mes, dia = int(periodo[0]), int(periodo[1])
    fechas = pd.DatetimeIndex(dias)
    anio = fechas.year.to_numpy() + ((fechas.month.to_numpy() * 100 + fechas.day.to_numpy()) > mes * 100 + dia)
    cierre = pd.to_datetime({"year": anio, "month": mes, "day": dia})
    return cierre.to_numpy().astype("datetime64[D]")


def ventana_de_cierre(dias: np.ndarray, k: int = K_DIAS_CIERRE, periodo: Periodo = PERIODO_MES) -> np.ndarray:
    """Marca los ultimos ``k`` dias de cada periodo en un vector de dias habiles crecientes."""
    if k < 1:
        raise ValueError("k tiene que ser >= 1")
    dias = np.asarray(dias, dtype="datetime64[D]")
    if dias.size == 0:
        return np.zeros(0, dtype=bool)
    grupos = pd.Series(periodos_de(dias, periodo))
    desde_el_final = grupos.groupby(grupos).cumcount(ascending=False).to_numpy()
    return desde_el_final < k


def _pmfs_binomiales(ensayos: np.ndarray, probabilidades: np.ndarray) -> list[np.ndarray]:
    return [
        binom.pmf(np.arange(n + 1), n, p)
        for n, p in zip(np.asarray(ensayos, dtype=int), np.asarray(probabilidades, dtype=float), strict=True)
        if n > 0
    ]


def _convolucionar(pmfs: list[np.ndarray]) -> np.ndarray:
    pmf = np.array([1.0])
    for otra in pmfs:
        pmf = np.convolve(pmf, otra)
    return pmf


def distribucion_nula(ensayos: np.ndarray, probabilidades: np.ndarray) -> np.ndarray:
    """PMF de ``T = sum_m X_m`` con ``X_m ~ Binomial(ensayos_m, probabilidades_m)`` independientes."""
    return _convolucionar(_pmfs_binomiales(ensayos, probabilidades))


def _lectura_partida(pmfs: list[np.ndarray], observado: int, alfa: float) -> tuple[float, float]:
    """``P(T >= observado)`` y el tamaño exacto sin armar la PMF completa de ``T``.

    Convoluciona todos los periodos menos el ultimo y suma contra la cola del ultimo:
    ``P(T >= t) = sum_x P(cabeza = x) P(ultimo >= t - x)``. Es exacta, y lineal en el
    ultimo periodo; con dos periodos no convoluciona nada.
    """
    if not pmfs:
        return (1.0, 0.0)
    cabeza = _convolucionar(pmfs[:-1])
    cola_ultimo = _cola_superior(pmfs[-1])
    x = np.arange(cabeza.size)
    maximo = cabeza.size - 1 + cola_ultimo.size - 1

    def cola(t: int) -> float:
        if t <= 0:
            return 1.0
        if t > maximo:
            return 0.0
        j = t - x
        sj = np.where(j <= 0, 1.0, np.where(j >= cola_ultimo.size, 0.0, cola_ultimo[np.clip(j, 0, cola_ultimo.size - 1)]))
        return float(np.clip(np.dot(cabeza, sj), 0.0, 1.0))

    bajo, alto = 0, maximo + 1
    while bajo < alto:
        medio = (bajo + alto) // 2
        if cola(medio) <= alfa:
            alto = medio
        else:
            bajo = medio + 1
    return cola(observado), cola(bajo)


def _cola_superior(pmf: np.ndarray) -> np.ndarray:
    """``cola[t] = P(T >= t)``, recortada a [0, 1] contra el error de redondeo."""
    return np.clip(np.cumsum(pmf[::-1])[::-1], 0.0, 1.0)


def p_valor_exacto(ensayos: np.ndarray, probabilidades: np.ndarray, observado: int) -> float:
    """``P(T >= observado)`` bajo H0."""
    cola = _cola_superior(distribucion_nula(ensayos, probabilidades))
    if observado <= 0:
        return 1.0
    if observado >= cola.size:
        return 0.0
    return float(cola[observado])


def tamano_exacto(ensayos: np.ndarray, probabilidades: np.ndarray, alfa: float = ALFA) -> float:
    """Probabilidad exacta de que el contraste dispare bajo H0: ``P(p <= alfa)``."""
    cola = _cola_superior(distribucion_nula(ensayos, probabilidades))
    criticos = np.flatnonzero(cola <= alfa)
    return float(cola[criticos[0]]) if criticos.size else 0.0


@dataclass(frozen=True)
class PeriodoCampbell:
    periodo: str
    dias_habiles: int
    ajustes: int
    en_cierre: int
    participacion_actividad: float
    participacion_dias: float
    r: float | None
    r_sin_normalizar: float | None


@dataclass(frozen=True)
class Contraste:
    """Un contraste agregado sobre los periodos."""

    estadistico: int
    esperado: float
    r_agregado: float | None
    p_valor: float
    tamano: float
    dispara: bool


@dataclass(frozen=True)
class FirmaCampbell:
    periodos: tuple[PeriodoCampbell, ...]
    normalizado: Contraste
    sin_normalizar: Contraste
    alfa: float
    k_dias: int
    ajustes_fuera_de_calendario: int
    lectura_ajustes: Lectura
    lectura_actividad: Lectura


@dataclass(frozen=True)
class _Base:
    """Lo que necesitan el contraste exacto y la permutacion literal, leido una sola vez."""

    dias: np.ndarray
    movimientos: np.ndarray
    cierre: np.ndarray
    periodo_dia: np.ndarray
    dias_ajuste: np.ndarray
    periodo_ajuste: np.ndarray
    fuera: int
    lectura_ajustes: Lectura
    lectura_actividad: Lectura


def _calendario(actividad: pd.DataFrame) -> tuple[pd.DataFrame, Lectura]:
    act, lectura_act = leer_actividad(actividad)
    return act[act["movimientos"] > 0], lectura_act


def _armar_base(
    act: pd.DataFrame,
    lectura_act: Lectura,
    dias_ajuste: np.ndarray,
    lectura_aj: Lectura,
    k: int,
    periodo: Periodo,
) -> _Base:
    dias = act["fecha"].to_numpy("datetime64[D]")
    en_calendario = np.isin(dias_ajuste, dias)
    dentro = dias_ajuste[en_calendario]
    return _Base(
        dias=dias,
        movimientos=act["movimientos"].to_numpy(dtype=float),
        cierre=ventana_de_cierre(dias, k, periodo),
        periodo_dia=periodos_de(dias, periodo),
        dias_ajuste=dentro,
        periodo_ajuste=periodos_de(dentro, periodo),
        fuera=int((~en_calendario).sum()),
        lectura_ajustes=lectura_aj,
        lectura_actividad=lectura_act,
    )


def _base(ajustes: pd.DataFrame, actividad: pd.DataFrame, k: int, periodo: Periodo = PERIODO_MES) -> _Base:
    aj, lectura_aj = leer_ajustes(ajustes)
    act, lectura_act = _calendario(actividad)
    return _armar_base(act, lectura_act, aj["fecha"].to_numpy("datetime64[D]"), lectura_aj, k, periodo)


def _base_desde_conteos(
    conteos: pd.DataFrame, actividad: pd.DataFrame, k: int, periodo: Periodo = PERIODO_MES
) -> _Base:
    """Lo mismo que ``_base`` desde ``fecha`` y ``documentos`` por dia: un documento por unidad."""
    faltan = [c for c in ("fecha", "documentos") if c not in conteos.columns]
    if faltan:
        raise ValueError(f"conteos: faltan columnas {faltan}")
    fechas = pd.to_datetime(conteos["fecha"]).to_numpy().astype("datetime64[D]")
    documentos = conteos["documentos"].to_numpy()
    if np.unique(fechas).size != fechas.size:
        raise ValueError("conteos: una fecha aparece mas de una vez")
    if np.any(documentos < 0) or not np.all(np.equal(np.mod(documentos, 1), 0)):
        raise ValueError("conteos: los documentos tienen que ser enteros no negativos")
    act, lectura_act = _calendario(actividad)
    dias_ajuste = np.repeat(fechas, documentos.astype(np.int64))
    lectura_aj = Lectura(filas=int(len(conteos)), duplicadas=0, invalidas=0)
    return _armar_base(act, lectura_act, dias_ajuste, lectura_aj, k, periodo)


def _contraste(ensayos: np.ndarray, probs: np.ndarray, observado: int, alfa: float) -> Contraste:
    esperado = float(np.sum(ensayos * probs))
    if int(np.sum(ensayos)) > MAX_CONVOLUCION_DIRECTA:
        p, tamano = _lectura_partida(_pmfs_binomiales(ensayos, probs), observado, alfa)
    else:
        p, tamano = p_valor_exacto(ensayos, probs, observado), tamano_exacto(ensayos, probs, alfa)
    return Contraste(
        estadistico=int(observado),
        esperado=esperado,
        r_agregado=observado / esperado if esperado > 0 else None,
        p_valor=p,
        tamano=tamano,
        dispara=p <= alfa,
    )


def contrastar_campbell(
    ajustes: pd.DataFrame,
    actividad: pd.DataFrame,
    *,
    k: int = K_DIAS_CIERRE,
    alfa: float = ALFA,
    periodo: Periodo = PERIODO_MES,
) -> FirmaCampbell:
    """El contraste del pre-registro, normalizado por actividad y sin normalizar."""
    return _firma(_base(ajustes, actividad, k, periodo), k, alfa)


def contrastar_campbell_conteos(
    conteos: pd.DataFrame,
    actividad: pd.DataFrame,
    *,
    k: int = K_DIAS_CIERRE,
    alfa: float = ALFA,
    periodo: Periodo = PERIODO_MES,
) -> FirmaCampbell:
    """El mismo contraste desde documentos por dia (``fecha``, ``documentos``)."""
    return _firma(_base_desde_conteos(conteos, actividad, k, periodo), k, alfa)


def _firma(base: _Base, k: int, alfa: float) -> FirmaCampbell:
    en_cierre = np.isin(base.dias_ajuste, base.dias[base.cierre])
    periodos = []
    for etiqueta in np.unique(base.periodo_dia):
        del_periodo = base.periodo_dia == etiqueta
        mov = base.movimientos[del_periodo]
        cierre = base.cierre[del_periodo]
        s_act = float(mov[cierre].sum() / mov.sum())
        s_dias = float(cierre.sum() / cierre.size)
        n = int((base.periodo_ajuste == etiqueta).sum())
        x = int(((base.periodo_ajuste == etiqueta) & en_cierre).sum())
        periodos.append(
            PeriodoCampbell(
                periodo=str(etiqueta),
                dias_habiles=int(cierre.size),
                ajustes=n,
                en_cierre=x,
                participacion_actividad=s_act,
                participacion_dias=s_dias,
                r=(x / n) / s_act if n > 0 and s_act > 0 else None,
                r_sin_normalizar=(x / n) / s_dias if n > 0 and s_dias > 0 else None,
            )
        )
    ensayos = np.array([p.ajustes for p in periodos], dtype=int)
    observado = int(sum(p.en_cierre for p in periodos))
    return FirmaCampbell(
        periodos=tuple(periodos),
        normalizado=_contraste(
            ensayos, np.array([p.participacion_actividad for p in periodos]), observado, alfa
        ),
        sin_normalizar=_contraste(
            ensayos, np.array([p.participacion_dias for p in periodos]), observado, alfa
        ),
        alfa=alfa,
        k_dias=k,
        ajustes_fuera_de_calendario=base.fuera,
        lectura_ajustes=base.lectura_ajustes,
        lectura_actividad=base.lectura_actividad,
    )


def p_valor_permutacion(
    ajustes: pd.DataFrame,
    actividad: pd.DataFrame,
    *,
    k: int = K_DIAS_CIERRE,
    permutaciones: int = 10_000,
    semilla: int = 0,
    normalizado: bool = True,
    periodo: Periodo = PERIODO_MES,
) -> float:
    """La permutacion LITERAL: cada documento se reasigna a un dia de su periodo con
    probabilidad proporcional a la actividad (o uniforme, sin normalizar), y se cuenta
    cuantas veces el estadistico permutado alcanza al observado. ``(1 + b) / (1 + B)``.
    """
    if permutaciones < 1:
        raise ValueError("permutaciones tiene que ser >= 1")
    base = _base(ajustes, actividad, k, periodo)
    rng = np.random.default_rng(semilla)
    observado = int(np.isin(base.dias_ajuste, base.dias[base.cierre]).sum())
    permutado = np.zeros(permutaciones, dtype=np.int64)
    for etiqueta in np.unique(base.periodo_dia):
        del_periodo = base.periodo_dia == etiqueta
        n = int((base.periodo_ajuste == etiqueta).sum())
        if n == 0:
            continue
        peso = base.movimientos[del_periodo] if normalizado else np.ones(int(del_periodo.sum()))
        dia = rng.choice(int(del_periodo.sum()), size=(permutaciones, n), p=peso / peso.sum())
        permutado += base.cierre[del_periodo][dia].sum(axis=1)
    return float((1 + np.sum(permutado >= observado)) / (1 + permutaciones))
