"""Mundo sintetico del diagnostico institucional: la verdad que los registros Nivel 0 esconden.

Pre-registro (2026-10-30),
seccion 7. Como el resto de ``src/simworld/``, esto NO es una capacidad del agente: es la
vara contra la que se mide si dos capas del problema se detectan solo con registros. Nada
de aca lee un estimador, y ningun estimador lee esto: ``src/diag_institucional/`` recibe
los mismos cinco archivos que exportaria un ERP, sucios.

**Capa 1, la cola de excepciones.** Un turno por dia habil (``registros.Calendario``) y el
tiempo medido en turnos OPERATIVOS: la noche y el fin de semana no existen para la cola, y
lo que queda abierto al cerrar el turno espera al siguiente. Las piezas, todas declaradas:

- excepciones que llegan a la cola como un proceso de renovacion gamma con coeficiente
  de variacion al cuadrado ``ca2`` (la ``c_a^2`` de Kingman en el libro, l.259: la
  variabilidad de las llegadas A LA COLA). No se genera ``ca2`` sobre las recepciones y se
  adelgaza despues, porque adelgazar con probabilidad pe lleva el SCV a
  ``pe*ca2 + 1 - pe`` y borraria la rafaga que el libro describe;
- ``n`` resolutores que atienden en orden de llegada, servicio exponencial de media
  ``servicio_medio_h`` (``c_s^2 = 1``), sin pausas salvo que se pidan: ``pausa_min``
  (enmienda ``f45041e``) le da a cada resolutor una pausa por turno, que empieza
  en su primer momento libre desde la mitad del turno -- termina el caso en curso aunque
  haya cola -- y se corta al cierre. Es determinista: con o sin pausa los sorteos son los
  mismos, y con 0 minutos la atencion es literalmente la publicada;
- **desvio a workaround**: la excepcion cuya espera en cola superaria ``tau`` no se
  atiende ni se registra (pre-registro: "esas excepciones no entran al log"). En orden de
  llegada eso no altera la espera de nadie mas, asi que basta comparar la espera virtual;
- recepciones: una por excepcion (la que la origino) mas las limpias, Poisson por turno,
  hasta ``recepciones_por_turno`` en media. Lo que define la celda es B, asi que ``pe``
  se despeja: ``pe = B*h*n/lambda``;
- **sub-registro**: cada recepcion se registra con probabilidad ``1 - u``. Que pasa con la
  excepcion de una recepcion no registrada lo decide ``acople``: ``acoplado`` (primario)
  -- la excepcion vive y muere con su documento: se atiende igual, consume al resolutor,
  pero no deja renglon -- o ``independiente`` -- el log es otro sistema y la registra
  igual. El pre-registro no lo fija; su tabla de sesgos atribuye el sub-registro solo a
  lambda, que es el caso acoplado (enmienda E2);
- **tramos de atencion** (propuesta de enmienda del 2026-11-02): ``tramos_cola`` exporta, por
  caso del log, el intervalo en que su resolutor lo atendio, como lo registraria un sistema
  que marca "en proceso". La pausa cae ENTRE casos (el resolutor termina el que tiene en
  curso), asi que el tramo es exactamente el servicio sorteado: la verdad que el log
  contiene cuando registra el tramo, y que la reconstruccion de la seccion 5 infla.

``tau`` sale de una regla del libro, no de un ajuste: en el regimen subcritico "las esperas
son compatibles con la ventana del transportista" y en la zona critica la superan y
"disparan workarounds preventivos" (l.258-259). La ventana se fija entonces en el percentil
95 de la espera a B = 0,80 en el sistema de referencia M/M/n SIN desvio (``src/queuing.mmc``,
Erlang-C): en el borde del regimen subcritico, 95 de cada 100 excepciones de ese sistema
esperan menos que la ventana. Con n = 2 son 6,64 servicios medios (3,3 h con servicios de 30
min). En el mundo CON desvio la fraccion que llega al umbral es bastante menor (~1% a
B = 0,80): lo desviado no suma carga, asi que mas alla de tau la espera virtual decae a la
tasa de servicio completa y no a ``n*mu - lambda`` (cola M/M/c+D).

**Capa 3, el calendario contable.** Actividad diaria con un patron semanal suave y ruido
lognormal; ajustes como documentos Poisson proporcionales a la actividad. Dos variaciones:

- **firma de Campbell sembrada** ``concentracion = c``: en los ultimos ``k`` dias habiles
  del mes la tasa de ajuste por movimiento se multiplica por ``c(1-s)/(1-c*s)``, con ``s``
  la participacion de la actividad de esa ventana. Asi el R esperado de cada periodo es
  exactamente ``c``: "concentracion 2x" significa R = 2, el mismo numero que mide el
  contraste (enmienda E8);
- **estacionalidad legitima**: +50% de actividad en la ventana de cierre, ajustes
  proporcionales. R normalizado esperado = 1; sin normalizar, no.

**Ruido.** ``ensuciar`` reusa tal cual tres inyectores de ``src/simworld/lens.py`` --
filas duplicadas, fechas con barra y espacios/minusculas en los ids -- renombrando la
columna al nombre que el inyector espera. ``inject_mixed_date_formats`` NO se aplica a las
marcas de tiempo del log ni de los tramos: su ``strftime("%d/%m/%Y")`` borra la hora, y la
hora es el dato del que sale h.
"""

from __future__ import annotations

import heapq
import math
from dataclasses import dataclass

import numpy as np
import pandas as pd

from src.diag_institucional.registros import Calendario, calendario_habil
from src.queuing import mmc
from src.simworld.lens import (
    inject_duplicate_rows,
    inject_mixed_date_formats,
    inject_whitespace_case,
)

#: Semillas base (la fecha del pre-registro). Cada pieza tiene su propio flujo, asi que
#: generar una no cambia el sorteo de otra.
BASE_COLA = 20261030
BASE_CAMPBELL = 20261031
BASE_SUCIEDAD = 20261032

RESOLUTORES = 2
SERVICIO_MEDIO_H = 0.5
RECEPCIONES_POR_TURNO = 120.0
B_REFERENCIA_TAU = 0.80
PROB_EXCESO_TAU = 0.05

TIPOS = ("cantidad", "documento", "calidad", "etiqueta")
PROB_TIPOS = (0.40, 0.30, 0.20, 0.10)
TURNO = "T1"

ACOPLADO = "acoplado"
INDEPENDIENTE = "independiente"
ACOPLES = (ACOPLADO, INDEPENDIENTE)

#: Patron semanal de la actividad, lunes a domingo (el fin de semana solo cuenta con un
#: calendario que lo incluya). Suave a proposito: hace que la participacion de la ventana
#: de cierre varie de mes a mes sin ser una estacionalidad.
FACTOR_DIA_SEMANA = (1.10, 1.05, 1.00, 0.95, 0.90, 1.00, 1.00)


def tau_por_regla(n: int, servicio_medio: float) -> float:
    """Ventana del transportista: percentil 95 de la espera en cola a B = 0,80 en M/M/n.

    Misma unidad que ``servicio_medio``. ``P(W > t) = P(esperar) * exp(-(n*mu - lambda) t)``.
    """
    if servicio_medio <= 0:
        raise ValueError("servicio_medio tiene que ser > 0")
    mu = 1.0 / servicio_medio
    lam = B_REFERENCIA_TAU * n * mu
    espera = mmc(lam, mu, n).prob_wait
    if espera <= PROB_EXCESO_TAU:
        return 0.0
    return math.log(espera / PROB_EXCESO_TAU) / (n * mu - lam)


@dataclass(frozen=True)
class ParametrosCola:
    """Lo que define un mundo de la capa 1. ``tau_en_servicios=None`` aplica la regla del
    libro; ``math.inf`` apaga el desvio. ``pausa_min`` son los minutos de pausa por turno y
    por resolutor; 0 es el mundo publicado."""

    b: float
    ca2: float = 1.0
    n: int = RESOLUTORES
    servicio_medio_h: float = SERVICIO_MEDIO_H
    recepciones_por_turno: float = RECEPCIONES_POR_TURNO
    tau_en_servicios: float | None = None
    pausa_min: float = 0.0

    def __post_init__(self) -> None:
        if not (math.isfinite(self.b) and self.b > 0):
            raise ValueError(f"B tiene que ser > 0: {self.b}")
        if not (math.isfinite(self.ca2) and self.ca2 > 0):
            raise ValueError(f"ca2 tiene que ser > 0: {self.ca2}")
        if self.n < 1:
            raise ValueError("n tiene que ser >= 1")
        if self.servicio_medio_h <= 0 or self.recepciones_por_turno <= 0:
            raise ValueError("servicio_medio_h y recepciones_por_turno tienen que ser > 0")
        if self.tau_en_servicios is not None and not self.tau_en_servicios >= 0:
            raise ValueError("tau_en_servicios tiene que ser >= 0 (o None para la regla)")
        if not (math.isfinite(self.pausa_min) and self.pausa_min >= 0):
            raise ValueError(f"pausa_min tiene que ser finita y >= 0: {self.pausa_min}")


@dataclass(frozen=True)
class VerdadCola:
    """Los parametros VERDADEROS en unidades de turno: lo que el estimador intenta recuperar."""

    b: float
    ca2: float
    lam: float
    pe: float
    h: float
    n: int
    servicio_medio: float
    tau: float
    tau_en_servicios: float
    pausa: float = 0.0

    @property
    def tasa_excepciones(self) -> float:
        return self.lam * self.pe

    @property
    def b_neta(self) -> float:
        """B sobre la capacidad que dejan las pausas, ``B / (1 - pausa)``. La verdad sigue
        siendo ``b``: h es la tasa de servicio sin pausas, como en el pre-registro."""
        return self.b / (1.0 - self.pausa)


def verdad_de(params: ParametrosCola, calendario: Calendario) -> VerdadCola:
    """Despeja pe de B y fija tau. Falla si la celda pide pe > 1 o si la pausa no cabe en
    la segunda mitad del turno."""
    servicio_medio = params.servicio_medio_h / calendario.horas_turno
    h = 1.0 / servicio_medio
    pe = params.b * h * params.n / params.recepciones_por_turno
    if pe > 1.0:
        raise ValueError(f"la celda pide pe = {pe:.3f} > 1: subi recepciones_por_turno")
    pausa = params.pausa_min / 60.0 / calendario.horas_turno
    if pausa >= 0.5:
        raise ValueError(f"una pausa de {params.pausa_min:g} min no cabe en la segunda mitad del turno")
    if params.tau_en_servicios is None:
        tau = tau_por_regla(params.n, servicio_medio)
    else:
        tau = params.tau_en_servicios * servicio_medio
    return VerdadCola(
        b=params.b,
        ca2=params.ca2,
        lam=params.recepciones_por_turno,
        pe=pe,
        h=h,
        n=params.n,
        servicio_medio=servicio_medio,
        tau=tau,
        tau_en_servicios=tau / servicio_medio,
        pausa=pausa,
    )


@dataclass(frozen=True)
class FisicaCola:
    """Lo que paso en el piso, excepcion por excepcion, en tiempo operativo (turnos). Las
    pausas van aparte, una fila por pausa tomada (vacias si el mundo no tiene pausas).

    Los campos ndarray hacen ``==`` y ``hash()`` inutilizables; comparar campo a campo.
    """

    calendario: Calendario
    verdad: VerdadCola
    llegada: np.ndarray
    servicio: np.ndarray
    tipo: np.ndarray
    desviada: np.ndarray
    resolutor: np.ndarray
    inicio: np.ndarray
    fin: np.ndarray
    limpias_por_turno: np.ndarray
    u_registro_excepcion: np.ndarray
    u_registro_limpia: np.ndarray
    pausa_resolutor: np.ndarray
    pausa_inicio: np.ndarray
    pausa_fin: np.ndarray


def _llegadas_gamma(rng: np.random.Generator, tasa: float, ca2: float, horizonte: float) -> np.ndarray:
    """Renovacion gamma de tasa ``tasa`` y SCV ``ca2`` en ``[0, horizonte)``."""
    forma = 1.0 / ca2
    esperado = tasa * horizonte
    lote = int(esperado * 1.25 + 10.0 * math.sqrt(esperado * max(ca2, 1.0)) + 50)
    saltos = rng.standard_gamma(forma, size=lote)
    tiempos = np.cumsum(saltos) / (tasa * forma)
    while tiempos[-1] < horizonte:
        extra = np.cumsum(rng.standard_gamma(forma, size=lote)) / (tasa * forma)
        tiempos = np.concatenate([tiempos, tiempos[-1] + extra])
    return tiempos[tiempos < horizonte]


def _atender(llegada: np.ndarray, servicio: np.ndarray, n: int, tau: float) -> tuple[np.ndarray, ...]:
    """Orden de llegada, ``n`` servidores, desvio si la espera virtual supera ``tau``.

    El servidor libre hace mas tiempo toma el caso; con todos ocupados, el primero que se
    libera. Devuelve ``(desviada, resolutor, inicio, fin)``.
    """
    libres = [(0.0, j) for j in range(n)]
    heapq.heapify(libres)
    m = llegada.size
    desviada = [False] * m
    resolutor = [-1] * m
    inicio = [math.nan] * m
    fin = [math.nan] * m
    servicios = servicio.tolist()
    for i, a in enumerate(llegada.tolist()):
        libre, j = libres[0]
        comienzo = a if a > libre else libre
        if comienzo - a > tau:
            desviada[i] = True
            continue
        termina = comienzo + servicios[i]
        heapq.heapreplace(libres, (termina, j))
        resolutor[i] = j
        inicio[i] = comienzo
        fin[i] = termina
    return (
        np.array(desviada, dtype=bool),
        np.array(resolutor, dtype=np.int64),
        np.array(inicio, dtype=float),
        np.array(fin, dtype=float),
    )


def _atender_con_pausas(
    llegada: np.ndarray,
    servicio: np.ndarray,
    n: int,
    tau: float,
    pausa: float,
    n_turnos: int,
) -> tuple[np.ndarray, ...]:
    """``_atender`` con una pausa de largo ``pausa`` (en turnos) por resolutor y por turno.

    La pausa del turno ``k`` empieza en el primer momento libre desde ``k + 0,5``: el
    resolutor ocupado termina el caso en curso y para, aunque haya cola. Termina a mas
    tardar en ``k + 1``, y si el primer momento libre ya es ese cierre o despues, la pausa
    de ese turno no se toma. Una pausa que ya empezo, o que empieza cuando termine el caso
    en curso, es inevitable: se asienta en la linea de tiempo de cada resolutor ANTES de
    decidir quien toma el caso que llega, y la regla de asignacion queda igual.

    Devuelve ``(desviada, resolutor, inicio, fin, pausa_resolutor, pausa_inicio, pausa_fin)``.
    """
    libre = [0.0] * n
    proxima = [0] * n
    pausas: list[tuple[int, float, float]] = []

    def asentar(j: int, hasta: float) -> None:
        while proxima[j] < n_turnos:
            k = proxima[j]
            desde = max(k + 0.5, libre[j])
            if desde > max(hasta, libre[j]):
                return  # la mitad del turno llega despues: el caso puede empezar antes
            proxima[j] = k + 1
            if desde >= k + 1:
                continue  # ocupado hasta el cierre: esa pausa no se toma
            libre[j] = min(desde + pausa, k + 1.0)
            pausas.append((j, desde, libre[j]))

    m = llegada.size
    desviada = [False] * m
    resolutor = [-1] * m
    inicio = [math.nan] * m
    fin = [math.nan] * m
    servicios = servicio.tolist()
    for i, a in enumerate(llegada.tolist()):
        for j in range(n):
            asentar(j, a)
        j = min(range(n), key=lambda r: (libre[r], r))
        comienzo = a if a > libre[j] else libre[j]
        if comienzo - a > tau:
            desviada[i] = True
            continue
        libre[j] = comienzo + servicios[i]
        resolutor[i] = j
        inicio[i] = comienzo
        fin[i] = libre[j]
    for j in range(n):
        asentar(j, math.inf)  # las pausas despues de la ultima llegada, para el registro
    p_res, p_ini, p_fin = zip(*pausas) if pausas else ((), (), ())
    return (
        np.array(desviada, dtype=bool),
        np.array(resolutor, dtype=np.int64),
        np.array(inicio, dtype=float),
        np.array(fin, dtype=float),
        np.array(p_res, dtype=np.int64),
        np.array(p_ini, dtype=float),
        np.array(p_fin, dtype=float),
    )


def simular_fisica(params: ParametrosCola, calendario: Calendario, semilla: int) -> FisicaCola:
    """Sortea y atiende un año de excepciones. Misma semilla, misma fisica, siempre.

    Los flujos aleatorios dependen solo de la semilla: dos celdas que difieren en B (con el
    mismo ``ca2``) comparten los mismos sorteos estandarizados, escalados a otra tasa.
    """
    verdad = verdad_de(params, calendario)
    horizonte = float(calendario.n_turnos)
    s_llegada, s_servicio, s_tipo, s_limpias, s_reg_exc, s_reg_limpia = np.random.SeedSequence(
        [BASE_COLA, semilla]
    ).spawn(6)
    llegada = _llegadas_gamma(np.random.default_rng(s_llegada), verdad.tasa_excepciones, params.ca2, horizonte)
    m = llegada.size
    servicio = np.random.default_rng(s_servicio).exponential(verdad.servicio_medio, size=m)
    tipo = np.random.default_rng(s_tipo).choice(len(TIPOS), size=m, p=PROB_TIPOS)
    if verdad.pausa > 0:
        desviada, resolutor, inicio, fin, p_res, p_ini, p_fin = _atender_con_pausas(
            llegada, servicio, params.n, verdad.tau, verdad.pausa, calendario.n_turnos
        )
    else:
        desviada, resolutor, inicio, fin = _atender(llegada, servicio, params.n, verdad.tau)
        p_res, p_ini, p_fin = np.empty(0, dtype=np.int64), np.empty(0), np.empty(0)
    limpias = np.random.default_rng(s_limpias).poisson(verdad.lam * (1.0 - verdad.pe), size=calendario.n_turnos)
    return FisicaCola(
        calendario=calendario,
        verdad=verdad,
        llegada=llegada,
        servicio=servicio,
        tipo=tipo,
        desviada=desviada,
        resolutor=resolutor,
        inicio=inicio,
        fin=fin,
        limpias_por_turno=limpias,
        u_registro_excepcion=np.random.default_rng(s_reg_exc).random(m),
        u_registro_limpia=np.random.default_rng(s_reg_limpia).random(int(limpias.sum())),
        pausa_resolutor=p_res,
        pausa_inicio=p_ini,
        pausa_fin=p_fin,
    )


def _texto_ts(ts: np.ndarray) -> np.ndarray:
    texto = np.char.replace(np.datetime_as_string(ts, unit="s"), "T", " ").astype(object)
    texto[np.isnat(ts)] = ""
    return texto


def _numerados(prefijo: str, cantidad: int, ancho: int) -> list[str]:
    return [f"{prefijo}-{i:0{ancho}d}" for i in range(1, cantidad + 1)]


def _en_log(fisica: FisicaCola, subregistro: float, acople: str) -> np.ndarray:
    """Las excepciones que el log registra, en orden de llegada: lo que numera sus ids."""
    if not 0.0 <= subregistro < 1.0:
        raise ValueError(f"subregistro fuera de [0, 1): {subregistro}")
    if acople not in ACOPLES:
        raise ValueError(f"acople desconocido: {acople!r}; conocidos: {ACOPLES}")
    en_log = ~fisica.desviada
    if acople == ACOPLADO:
        en_log = en_log & (fisica.u_registro_excepcion >= subregistro)
    return np.flatnonzero(en_log)


def _usuarios(n: int) -> np.ndarray:
    return np.array([f"RES-{j + 1:02d}" for j in range(n)], dtype=object)


def registros_cola(
    fisica: FisicaCola,
    *,
    subregistro: float = 0.0,
    acople: str = ACOPLADO,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """El log de excepciones y el archivo de recepciones, LIMPIOS, como los exportaria un ERP.

    Los ids son correlativos entre lo REGISTRADO: una recepcion que nunca entro al sistema
    no consume un numero de documento, asi que los huecos no delatan nada.
    """
    idx = _en_log(fisica, subregistro, acople)
    cal = fisica.calendario
    horizonte = float(cal.n_turnos)
    exc_registrada = fisica.u_registro_excepcion >= subregistro
    limpia_registrada = fisica.u_registro_limpia >= subregistro

    fin = fisica.fin[idx]
    cerrado = np.isfinite(fin) & (fin <= horizonte)
    asignado = np.isfinite(fisica.inicio[idx]) & (fisica.inicio[idx] < horizonte)
    usuarios = _usuarios(fisica.verdad.n)
    excepciones = pd.DataFrame(
        {
            "id": _numerados("EXC", idx.size, 7),
            "ts_apertura": _texto_ts(cal.a_calendario(fisica.llegada[idx])),
            "ts_cierre": _texto_ts(cal.a_calendario(np.where(cerrado, fin, np.nan))),
            "usuario_resolutor": np.where(asignado, usuarios[np.maximum(fisica.resolutor[idx], 0)], None),
            "tipo": np.asarray(TIPOS, dtype=object)[fisica.tipo[idx]],
        }
    )

    turno_exc = np.floor(fisica.llegada).astype(np.int64)
    turno_limpia = np.repeat(np.arange(cal.n_turnos), fisica.limpias_por_turno)
    turnos = np.sort(np.concatenate([turno_exc[exc_registrada], turno_limpia[limpia_registrada]]))
    recepciones = pd.DataFrame(
        {
            "fecha": np.datetime_as_string(cal.dias[turnos], unit="D"),
            "turno": TURNO,
            "documento": _numerados("REC", turnos.size, 7),
        }
    )
    return excepciones, recepciones


def tramos_cola(
    fisica: FisicaCola,
    *,
    subregistro: float = 0.0,
    acople: str = ACOPLADO,
) -> pd.DataFrame:
    """Los tramos de atencion que exportaria un sistema que marca "en proceso", LIMPIOS.

    Uno por caso del log que un resolutor empezo, con los MISMOS ids que ``registros_cola``
    para el mismo ``subregistro`` y ``acople``. Un caso que sigue en curso al final del
    horizonte deja su tramo abierto (``ts_fin`` vacio).
    """
    idx = _en_log(fisica, subregistro, acople)
    cal = fisica.calendario
    horizonte = float(cal.n_turnos)
    inicio, fin = fisica.inicio[idx], fisica.fin[idx]
    empezado = np.isfinite(inicio) & (inicio < horizonte)
    cerrado = np.isfinite(fin) & (fin <= horizonte)
    return pd.DataFrame(
        {
            "id": np.asarray(_numerados("EXC", idx.size, 7), dtype=object)[empezado],
            "usuario_resolutor": _usuarios(fisica.verdad.n)[fisica.resolutor[idx][empezado]],
            "ts_inicio": _texto_ts(cal.a_calendario(inicio[empezado])),
            "ts_fin": _texto_ts(cal.a_calendario(np.where(cerrado, fin, np.nan)[empezado])),
        }
    )


def dotacion_cola(fisica: FisicaCola) -> pd.DataFrame:
    """El roster: ``n`` personas para excepciones en cada turno."""
    cal = fisica.calendario
    return pd.DataFrame(
        {
            "fecha": np.datetime_as_string(cal.dias, unit="D"),
            "turno": TURNO,
            "personas_para_excepciones": fisica.verdad.n,
        }
    )


def resumen_fisica(fisica: FisicaCola) -> dict[str, float]:
    """Lo realizado en el piso: cuanto se desvio, que tan ocupados estuvieron y cuanto de
    su tiempo se llevaron las pausas."""
    horizonte = float(fisica.calendario.n_turnos)
    atendida = ~fisica.desviada
    ocupado = np.clip(np.minimum(fisica.fin[atendida], horizonte) - fisica.inicio[atendida], 0.0, None)
    fisicas = int(fisica.llegada.size)
    recepciones = fisicas + int(fisica.limpias_por_turno.sum())
    capacidad = fisica.verdad.n * horizonte
    return {
        "excepciones": fisicas,
        "desviadas": int(fisica.desviada.sum()),
        "frac_desviada": float(fisica.desviada.mean()) if fisicas else 0.0,
        "utilizacion": float(ocupado.sum() / capacidad),
        "frac_pausa": float((fisica.pausa_fin - fisica.pausa_inicio).sum() / capacidad),
        "lambda_realizada": recepciones / horizonte,
        "pe_realizada": fisicas / recepciones if recepciones else 0.0,
    }


@dataclass(frozen=True)
class ParametrosCampbell:
    """Lo que define un mundo de la capa 3. ``concentracion=1`` y ``estacional=False`` es el
    mundo limpio. ``dispersion_dia`` (forma gamma de un efecto diario multiplicativo) agrega
    sobredispersion; ``None`` deja los ajustes Poisson puros."""

    concentracion: float = 1.0
    estacional: bool = False
    k_dias: int = 3
    movimientos_base: float = 800.0
    ajustes_por_movimiento: float = 1.0 / 800.0
    ruido_actividad: float = 0.20
    alza_estacional: float = 0.50
    dispersion_dia: float | None = None

    def __post_init__(self) -> None:
        if not (math.isfinite(self.concentracion) and self.concentracion > 0):
            raise ValueError("concentracion tiene que ser > 0")
        if self.k_dias < 1:
            raise ValueError("k_dias tiene que ser >= 1")
        if self.movimientos_base <= 0 or self.ajustes_por_movimiento <= 0:
            raise ValueError("movimientos_base y ajustes_por_movimiento tienen que ser > 0")
        if self.dispersion_dia is not None and not self.dispersion_dia > 0:
            raise ValueError("dispersion_dia tiene que ser > 0 (o None)")


@dataclass(frozen=True)
class VerdadCampbell:
    """Por periodo: participacion de la actividad de la ventana y multiplicador sembrado."""

    periodos: tuple[str, ...]
    participacion_ventana: tuple[float, ...]
    multiplicador: tuple[float, ...]
    ajustes: tuple[int, ...]
    r_esperado: float


def _ventana(dias: np.ndarray, k: int) -> np.ndarray:
    meses = pd.Series(dias.astype("datetime64[M]"))
    return meses.groupby(meses).cumcount(ascending=False).to_numpy() < k


def generar_campbell(
    params: ParametrosCampbell,
    calendario: Calendario,
    semilla: int,
) -> tuple[pd.DataFrame, pd.DataFrame, VerdadCampbell]:
    """Actividad diaria y ajustes (un documento por renglon), LIMPIOS, mas la verdad."""
    s_act, s_aj, s_val = np.random.SeedSequence([BASE_CAMPBELL, semilla]).spawn(3)
    dias = calendario.dias
    ventana = _ventana(dias, params.k_dias)
    rng_act = np.random.default_rng(s_act)
    dia_semana = (dias.astype("datetime64[D]").view("int64") - 4) % 7
    sigma = params.ruido_actividad
    actividad = (
        params.movimientos_base
        * np.asarray(FACTOR_DIA_SEMANA)[dia_semana]
        * np.exp(rng_act.normal(0.0, sigma, size=dias.size) - sigma**2 / 2.0)
        * np.where(ventana & params.estacional, 1.0 + params.alza_estacional, 1.0)
    )
    actividad = np.maximum(np.rint(actividad), 1.0)

    meses = dias.astype("datetime64[M]")
    etiquetas, mes_idx = np.unique(meses, return_inverse=True)
    total_mes = np.bincount(mes_idx, weights=actividad)
    s_mes = np.bincount(mes_idx, weights=actividad * ventana) / total_mes
    c = params.concentracion
    if np.any(c * s_mes >= 1.0):
        raise ValueError(f"concentracion {c} imposible: la ventana ya pesa {s_mes.max():.3f} del mes")
    mult_mes = c * (1.0 - s_mes) / (1.0 - c * s_mes)
    intensidad = params.ajustes_por_movimiento * actividad * np.where(ventana, mult_mes[mes_idx], 1.0)

    rng_aj = np.random.default_rng(s_aj)
    if params.dispersion_dia is not None:
        forma = params.dispersion_dia
        intensidad = intensidad * rng_aj.gamma(forma, 1.0 / forma, size=dias.size)
    conteo = rng_aj.poisson(intensidad)

    rng_val = np.random.default_rng(s_val)
    total = int(conteo.sum())
    signo = np.where(rng_val.random(total) < 0.6, -1.0, 1.0)
    cantidad = signo * (1.0 + rng_val.poisson(4.0, size=total))
    costo = np.round(rng_val.lognormal(np.log(20.0), 0.6, size=total), 2)
    ajustes = pd.DataFrame(
        {
            "fecha_contable": np.datetime_as_string(np.repeat(dias, conteo), unit="D"),
            "cantidad": cantidad,
            "valor": np.round(cantidad * costo, 2),
            "documento": _numerados("AJU", total, 6),
        }
    )
    actividad_df = pd.DataFrame(
        {"fecha": np.datetime_as_string(dias, unit="D"), "movimientos": actividad.astype(np.int64)}
    )
    verdad = VerdadCampbell(
        periodos=tuple(str(e) for e in etiquetas),
        participacion_ventana=tuple(float(x) for x in s_mes),
        multiplicador=tuple(float(x) for x in mult_mes),
        ajustes=tuple(int(x) for x in np.bincount(mes_idx, weights=conteo)),
        r_esperado=c,
    )
    return actividad_df, ajustes, verdad


def _con_nombre(df: pd.DataFrame, columna: str, alias: str, inyector, rng: np.random.Generator) -> pd.DataFrame:
    """Aplica un inyector de ``lens`` que espera la columna ``alias`` sobre ``columna``."""
    if alias in df.columns:
        raise ValueError(f"la tabla ya trae una columna {alias!r}: el renombrado la pisaria")
    sucio = inyector(df.rename(columns={columna: alias}), rng)
    return sucio.rename(columns={alias: columna})


def ensuciar(
    df: pd.DataFrame,
    *,
    fechas: tuple[str, ...] = (),
    ids: tuple[str, ...] = (),
    semilla: int = 0,
) -> pd.DataFrame:
    """Duplicados, fechas con barra y espacios/minusculas, con los inyectores de ``lens``.

    Mismo orden que ``lens.apply_dirt``: primero lo que cambia el dato (el duplicado),
    despues lo cosmetico, para que cada copia reciba su propio formato.
    """
    rng = np.random.default_rng([BASE_SUCIEDAD, semilla])
    if "quantity" in df.columns:
        raise ValueError("la tabla ya trae una columna 'quantity': el inyector de duplicados la usaria")
    out = inject_duplicate_rows(df.assign(quantity=1.0), rng).drop(columns="quantity")
    for columna in fechas:
        out = _con_nombre(out, columna, "date", inject_mixed_date_formats, rng)
    for columna in ids:
        out = _con_nombre(out, columna, "product_id", inject_whitespace_case, rng)
    return out.reset_index(drop=True)


#: Que columnas ensucia ``generar_mundo`` en cada archivo.
SUCIEDAD = {
    "excepciones": {"fechas": (), "ids": ("id", "usuario_resolutor", "tipo")},
    "recepciones": {"fechas": ("fecha",), "ids": ("turno", "documento")},
    "ajustes": {"fechas": ("fecha_contable",), "ids": ("documento",)},
    "actividad": {"fechas": ("fecha",), "ids": ()},
    "dotacion": {"fechas": ("fecha",), "ids": ("turno",)},
    "tramos": {"fechas": (), "ids": ("id", "usuario_resolutor")},
}


@dataclass(frozen=True)
class MundoInstitucional:
    """Los cinco archivos Nivel 0 de un mundo, mas la verdad que los genero."""

    calendario: Calendario
    excepciones: pd.DataFrame
    recepciones: pd.DataFrame
    ajustes: pd.DataFrame
    actividad: pd.DataFrame
    dotacion: pd.DataFrame
    fisica: FisicaCola
    verdad_campbell: VerdadCampbell


def generar_mundo(
    cola: ParametrosCola,
    campbell: ParametrosCampbell,
    *,
    semilla: int,
    subregistro: float = 0.0,
    acople: str = ACOPLADO,
    sucio: bool = True,
    calendario: Calendario | None = None,
) -> MundoInstitucional:
    """Un mundo completo: las dos capas sobre el mismo calendario, sucias si se pide."""
    cal = calendario if calendario is not None else calendario_habil()
    fisica = simular_fisica(cola, cal, semilla)
    excepciones, recepciones = registros_cola(fisica, subregistro=subregistro, acople=acople)
    actividad, ajustes, verdad_campbell = generar_campbell(campbell, cal, semilla)
    tablas = {
        "excepciones": excepciones,
        "recepciones": recepciones,
        "ajustes": ajustes,
        "actividad": actividad,
        "dotacion": dotacion_cola(fisica),
    }
    if sucio:
        tablas = {
            nombre: ensuciar(tabla, semilla=semilla * 10 + i, **SUCIEDAD[nombre])
            for i, (nombre, tabla) in enumerate(tablas.items())
        }
    return MundoInstitucional(calendario=cal, fisica=fisica, verdad_campbell=verdad_campbell, **tablas)
