"""Presion de bypass B desde registros Nivel 0 (capa 1 del diagnostico institucional).

El libro (§1.6, l.249-272) define ``B = lambda * pe / (h * n)`` y tres
regimenes: subcritico (B < 0,80), zona critica (0,80 <= B < 1) y divergencia supercritica
(B >= 1), donde "el excedente neto de excepciones crece al ritmo lambda*pe - h*n" y se
desvia a workarounds FUERA del sistema. El libro mide lambda en el porton y h cronometrando
veinte excepciones: trabajo en planta. Aca solo hay registros, asi que la pregunta del
pre-registro no es "medir B" sino que parte de B se identifica desde los registros y con
que sesgo. Los estimadores son los de su seccion 5, sin cambios de formula:

- ``lambda_hat`` = recepciones registradas por turno. Sub-registro => ``lambda_hat <= lambda``.
- ``pe_hat`` = excepciones registradas / recepciones registradas. Lo desviado a un
  workaround nunca entra al log, asi que el sesgo crece con B.
- ``h_hat`` = 1 / media del servicio reconstruido por usuario:
  ``servicio_i = cierre_i - max(apertura_i, cierre del caso anterior del mismo usuario)``.
  Se calcula en TIEMPO OPERATIVO (``Calendario``): sin eso el caso anterior de ayer
  definiria el inicio del de hoy y el servicio incluiria la noche. Con resolutores que
  atienden en orden de llegada y sin pausas la reconstruccion es EXACTA: un servidor que
  no se detiene empieza el caso siguiente o cuando termino el anterior (si el caso
  esperaba) o cuando el caso llego (si el servidor estaba libre). Las pausas la inflan:
  ``h_hat <= h`` y por eso ``B_hat >= B``. La enmienda ``f45041e`` mide ese sesgo
  y fija dos reconstrucciones alternativas para compararlas con esta (``tope`` y
  ``mediana``, en ``h_desde_servicio``); ninguna la reemplaza: la de la seccion 5 sigue
  siendo la que ``estimar_b`` usa si no se le pide otra.

  Cuando el sistema REGISTRA en que tramos alguien trabajo cada caso (un estado "en proceso",
  el sexto archivo de ``registros``), ``estimar_b(..., servicio_h="registrado")`` estima h
  con la suma de esos tramos en tiempo operativo (``servicio_registrado``): no supone orden
  de llegada ni ausencia de pausas (propuesta de enmienda del 2026-11-02). Tampoco es la
  verdad: un tramo de ESTADO contiene el trabajo y puede contener mas -- el estado prendido
  sin nadie trabajando, otro caso del mismo usuario a la vez --, asi que ``h_hat <= h``
  sigue valiendo y B_hat sigue siendo cota superior, mas ajustada. El solape entre tramos de
  un mismo usuario se informa al lado, y un caso sin tramo completo se cuenta y no entra.
- ``n_hat`` = dotacion del roster si existe; si no, la concurrencia maxima observada de
  intervalos de servicio reconstruidos (el maximo sobre los turnos). Cota inferior de n.

**El regimen no sale solo de B_hat, y la razon es estructural.** Un log censurado por el
desvio contiene solo lo que se atendio, y lo atendido no puede superar la capacidad: con
B >= 1, ``B_hat`` es la UTILIZACION y queda clavado cerca de 1 sea B 1,1 o 1,5. El
pre-registro (H1b) agrega "el crecimiento del backlog". Pero en un mundo donde una
excepcion se desvia cuando su espera superaria el umbral, el backlog REGISTRADO tampoco
puede crecer: tiene techo. Lo que si queda en el log es la firma de un crecimiento
BLOQUEADO -- la masa de las esperas apretada contra el techo. Es el resultado clasico de
la cola con capacidad finita (M/M/1/K: la probabilidad del estado k es proporcional a
rho^k, creciente en k si y solo si rho > 1): con deriva positiva la densidad de la espera
CRECE hacia el techo; con deriva negativa decrece; con deriva cero es plana. De ahi
``presion_techo`` = fraccion de los casos que esperaron cuya espera supera la mitad de la
espera maxima observada, con umbral 0,5 -- la frontera teorica de deriva cero, no un
numero ajustado. Es la operacionalizacion declarada de "crecimiento del backlog"
(propuesta de enmienda E4 en el informe).

Nunca devuelve un numero inventado: lo que no se puede estimar sale ``None`` y la
advertencia dice por que.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd

from src.diag_institucional.registros import (
    Calendario,
    Lectura,
    leer_dotacion,
    leer_excepciones,
    leer_recepciones,
    leer_tramos,
)
from src.queuing import ggc_approx

#: Umbrales del libro (l.258-260).
B_CRITICO = 0.80
B_SUPERCRITICO = 1.0

#: Frontera teorica de deriva cero de la presion contra el techo (ver encabezado).
UMBRAL_PRESION_TECHO = 0.5

#: Debajo de esto la forma de la distribucion de esperas no se puede leer.
MIN_ESPERAS_PARA_TECHO = 30

SUBCRITICO = "subcritico"
CRITICO = "critico"
SUPERCRITICO = "supercritico"
REGIMENES = (SUBCRITICO, CRITICO, SUPERCRITICO)

FUENTE_DOTACION = "dotacion"
FUENTE_CONCURRENCIA = "concurrencia"

#: Como sale h_hat de los servicios reconstruidos. La primaria es la de la seccion 5; las
#: otras dos las fijo la enmienda ``f45041e`` ANTES de correr con pausas.
H_PREREGISTRO = "preregistro"
H_TOPE = "tope"
H_MEDIANA = "mediana"
RECONSTRUCCIONES_H = (H_PREREGISTRO, H_TOPE, H_MEDIANA)

#: Cerca lejana de Tukey, ``Q3 + 3*IQR``: no supone forma. Con servicio exponencial cae en
#: ~4,7 servicios medios y le saca a la media el 0,9% (lo que cuesta sin pausas).
CERCA_LEJANA_IQR = 3.0

#: De que serie de servicios sale h_hat. ``reconstruido`` es la formula de la seccion 5 y el
#: default; ``registrado`` suma los tramos de atencion que el sistema registro (propuesta de
#: enmienda del 2026-11-02) y pide el archivo de tramos.
SERVICIO_RECONSTRUIDO = "reconstruido"
SERVICIO_REGISTRADO = "registrado"
FUENTES_SERVICIO = (SERVICIO_RECONSTRUIDO, SERVICIO_REGISTRADO)


def regimen_de_b(b: float) -> str:
    """El regimen del libro para un valor de B (verdadero o estimado)."""
    if not math.isfinite(b) or b < 0:
        raise ValueError(f"B tiene que ser finito y >= 0: {b}")
    if b >= B_SUPERCRITICO:
        return SUPERCRITICO
    if b >= B_CRITICO:
        return CRITICO
    return SUBCRITICO


@dataclass(frozen=True)
class ServicioReconstruido:
    """Un renglon por caso cerrado con usuario, en tiempo operativo, ordenado por usuario y cierre."""

    usuario: np.ndarray
    inicio: np.ndarray
    fin: np.ndarray
    servicio: np.ndarray
    espera: np.ndarray


def _medibles(apertura: np.ndarray, cierre: np.ndarray, usuario: np.ndarray) -> np.ndarray:
    """El caso cerrado, con usuario y con ``cierre >= apertura``: el unico con servicio que medir."""
    usuario = pd.Series(usuario, dtype="object")
    return np.isfinite(apertura) & np.isfinite(cierre) & usuario.notna().to_numpy() & (cierre >= apertura)


def reconstruir_servicio(apertura: np.ndarray, cierre: np.ndarray, usuario: np.ndarray) -> ServicioReconstruido:
    """``servicio_i = cierre_i - max(apertura_i, cierre del caso anterior del mismo usuario)``.

    Entra solo el caso cerrado, con usuario y con ``cierre >= apertura``: un caso abierto
    no tiene servicio que medir, y uno que cierra antes de abrir es un error de registro.
    """
    apertura = np.asarray(apertura, dtype=float)
    cierre = np.asarray(cierre, dtype=float)
    usuario = pd.Series(usuario, dtype="object")
    ok = _medibles(apertura, cierre, usuario)
    codigos, nombres = pd.factorize(usuario[ok])
    a, c = apertura[ok], cierre[ok]
    orden = np.lexsort((a, c, codigos))
    a, c, codigos = a[orden], c[orden], codigos[orden]
    mismo = np.r_[False, codigos[1:] == codigos[:-1]]
    anterior = np.where(mismo, np.r_[-np.inf, c[:-1]], -np.inf)
    inicio = np.maximum(a, anterior)
    return ServicioReconstruido(
        usuario=np.asarray(nombres)[codigos] if len(codigos) else np.array([], dtype=object),
        inicio=inicio,
        fin=c,
        servicio=c - inicio,
        espera=inicio - a,
    )


@dataclass(frozen=True)
class ServicioRegistrado:
    """El servicio que el sistema registro: por caso, la suma de sus tramos en tiempo operativo.

    ``servicio`` trae un valor por caso con servicio registrado COMPLETO, en el orden de los ids
    pedidos. Lo que no lo tiene se cuenta y nunca se rellena: ``sin_tramo`` (ninguno) y
    ``tramo_abierto`` (alguno sin fin: sumar el resto lo subestimaria). ``fuera_de_calendario``
    cuenta los casos cuyos tramos duran en el reloj de pared y 0 en tiempo operativo: trabajo
    que el calendario no ve. ``solape`` es ``1 - union / suma`` de los tramos de cada usuario;
    ``None`` si no hay tramos que medir.
    """

    servicio: np.ndarray
    sin_tramo: int
    tramo_abierto: int
    fuera_de_calendario: int
    solape: float | None


def _solape(usuario: np.ndarray, inicio: np.ndarray, fin: np.ndarray) -> float | None:
    """Cuanto del tiempo registrado de un usuario se pisa con otro de sus casos.

    Ordenados por inicio, cada tramo suma a la union solo lo que pasa del alcance de los
    anteriores del mismo usuario: el maximo de sus fines, no el fin del inmediato anterior.
    """
    d = pd.DataFrame({"usuario": pd.Series(usuario, dtype="object"), "inicio": inicio, "fin": fin})
    d = d[d["usuario"].notna()].sort_values(["usuario", "inicio"], kind="stable")
    suma = float((d["fin"] - d["inicio"]).sum())
    if suma <= 0:
        return None
    alcance = d.groupby("usuario")["fin"].cummax().groupby(d["usuario"]).shift(1)
    union = float((d["fin"] - np.maximum(d["inicio"], alcance.fillna(-np.inf))).clip(lower=0.0).sum())
    return 1.0 - union / suma


def servicio_registrado(ids: np.ndarray, tramos: pd.DataFrame, calendario: Calendario) -> ServicioRegistrado:
    """El servicio registrado de cada caso de ``ids``, en el reloj de la reconstruccion.

    ``tramos`` es la salida de ``leer_tramos``; los de un caso que no esta en ``ids`` no cuentan.
    Se mide en tiempo operativo (``Calendario``): la noche que cruza un tramo no es servicio.
    Los tramos solapados de un mismo usuario se suman enteros -- repartirlos supondria que el
    trabajo se divide parejo --, y el solape se informa al lado.
    """
    ids = pd.Index(np.asarray(ids, dtype=object))
    propios = tramos[tramos["id"].isin(ids)]
    inicio = calendario.a_operativo(propios["inicio"].to_numpy("datetime64[s]"))
    fin = calendario.a_operativo(propios["fin"].to_numpy("datetime64[s]"))
    t = pd.DataFrame(
        {
            "id": propios["id"].to_numpy(dtype=object),
            "duracion": fin - inicio,
            "pared": (propios["fin"] - propios["inicio"]).dt.total_seconds().to_numpy(),
        }
    )
    abiertos = t.loc[t["duracion"].isna(), "id"].unique()
    completo = ~t["id"].isin(abiertos).to_numpy()
    por_caso = t[completo].groupby("id")[["duracion", "pared"]].sum().reindex(ids)
    con_servicio = por_caso["duracion"].notna().to_numpy()
    return ServicioRegistrado(
        servicio=por_caso["duracion"].to_numpy(dtype=float)[con_servicio],
        sin_tramo=int((~ids.isin(t["id"])).sum()),
        tramo_abierto=int(ids.isin(abiertos).sum()),
        fuera_de_calendario=int(((por_caso["pared"] > 0) & (por_caso["duracion"] == 0)).sum()),
        solape=_solape(propios["usuario"].to_numpy(dtype=object)[completo], inicio[completo], fin[completo]),
    )


def _validar_reconstruccion(reconstruccion: str) -> None:
    if reconstruccion not in RECONSTRUCCIONES_H:
        raise ValueError(f"reconstruccion de h desconocida: {reconstruccion!r}; conocidas: {RECONSTRUCCIONES_H}")


def h_desde_servicio(servicio: np.ndarray, reconstruccion: str = H_PREREGISTRO) -> float | None:
    """h_hat desde los servicios reconstruidos; ``None`` si no hay servicio que medir.

    - ``preregistro``: 1 / media (seccion 5).
    - ``tope``: 1 / media de los servicios recortados a la cerca lejana de Tukey de la misma
      muestra. La pausa queda DENTRO del servicio reconstruido del caso que la sigue; el
      tope acota cuanto puede inflarlo.
    - ``mediana``: ln 2 / mediana. Vale solo si el servicio es exponencial (media = mediana /
      ln 2), que es lo que siembra el generador: mide el MEJOR caso de la mediana. Con otra
      forma de servicio lleva un sesgo de forma que la evaluacion no mide.
    """
    _validar_reconstruccion(reconstruccion)
    servicio = np.asarray(servicio, dtype=float)
    if servicio.size == 0:
        return None
    if reconstruccion == H_MEDIANA:
        mediana = float(np.median(servicio))
        return math.log(2.0) / mediana if mediana > 0 else None
    if reconstruccion == H_TOPE:
        q1, q3 = np.percentile(servicio, [25.0, 75.0])
        servicio = np.minimum(servicio, q3 + CERCA_LEJANA_IQR * (q3 - q1))
    media = float(np.mean(servicio))
    return 1.0 / media if media > 0 else None


def concurrencia_maxima(inicio: np.ndarray, fin: np.ndarray) -> int:
    """Maximo de intervalos ``[inicio, fin)`` abiertos a la vez. Uno que termina justo
    cuando otro empieza no se solapa con el."""
    inicio = np.asarray(inicio, dtype=float)
    fin = np.asarray(fin, dtype=float)
    if inicio.size == 0:
        return 0
    tiempos = np.concatenate([inicio, fin])
    pasos = np.concatenate([np.ones(inicio.size), -np.ones(fin.size)])
    orden = np.lexsort((pasos, tiempos))
    return int(np.cumsum(pasos[orden]).max())


def presion_de_techo(esperas: np.ndarray) -> float | None:
    """Fraccion de los casos que ESPERARON cuya espera supera la mitad de la maxima.

    ``None`` con menos de ``MIN_ESPERAS_PARA_TECHO`` esperas: no hay forma que leer.
    """
    esperas = np.asarray(esperas, dtype=float)
    w = esperas[np.isfinite(esperas) & (esperas > 0.0)]
    if w.size < MIN_ESPERAS_PARA_TECHO:
        return None
    return float(np.mean(w > w.max() / 2.0))


def clasificar_regimen(b_hat: float, presion: float | None) -> str:
    """B_hat con los umbrales del libro, salvo que el backlog empuje contra su techo.

    La presion puede SUBIR el regimen a supercritico y nunca bajarlo: un backlog clavado
    en el techo es divergencia aunque el log censurado haga ver un B_hat menor.
    """
    if presion is not None and presion > UMBRAL_PRESION_TECHO:
        return SUPERCRITICO
    return regimen_de_b(b_hat)


@dataclass(frozen=True)
class EstimacionB:
    """Todo lo que el estimador vio, lo que estimo y lo que no pudo. Tiempos en turnos.

    ``h_hat`` es el de la serie que pide ``servicio_h``; con tramos, los dos h van al lado.
    """

    turnos: int
    recepciones: int
    casos: int
    casos_cerrados: int
    lambda_hat: float | None
    pe_hat: float | None
    h_hat: float | None
    reconstruccion_h: str
    servicio_h: str
    h_hat_reconstruido: float | None
    h_hat_registrado: float | None
    casos_con_servicio_registrado: int | None
    solape_tramos: float | None
    n_hat: int | None
    fuente_n: str
    b_hat: float | None
    regimen_por_b: str | None
    presion_techo: float | None
    regimen: str | None
    espera_media: float | None
    espera_maxima: float | None
    ca2_hat: float | None
    cs2_hat: float | None
    wq_predicha: float | None
    advertencias: tuple[str, ...]
    lectura_excepciones: Lectura
    lectura_recepciones: Lectura
    lectura_tramos: Lectura | None


def _scv(x: np.ndarray) -> float | None:
    if x.size < 2:
        return None
    media = float(np.mean(x))
    if media <= 0:
        return None
    return float(np.var(x) / media**2)


def _n_de_dotacion(dotacion: pd.DataFrame, calendario: Calendario) -> int | None:
    filas, _ = leer_dotacion(dotacion)
    dias = filas["fecha"].to_numpy("datetime64[D]")
    en_ventana = (dias >= calendario.dias[0]) & (dias <= calendario.dias[-1])
    personas = filas.loc[en_ventana, "personas"]
    if personas.empty:
        return None
    return int(personas.max())


def _validar_servicio(servicio_h: str, tramos: pd.DataFrame | None) -> None:
    if servicio_h not in FUENTES_SERVICIO:
        raise ValueError(f"servicio de h desconocido: {servicio_h!r}; conocidos: {FUENTES_SERVICIO}")
    if servicio_h == SERVICIO_REGISTRADO and tramos is None:
        raise ValueError("el servicio registrado necesita el archivo de tramos (tramos=...)")


def _avisos_registrado(registrado: ServicioRegistrado, cerrados: int) -> list[str]:
    """Lo que el servicio registrado no cubre, en voz alta. Hablan de ``h_hat_registrado``, se
    use o no para B_hat: un caso sin servicio completo queda afuera (nunca como 0), y uno cuyo
    trabajo el calendario no ve entra con 0 y se nombra."""
    avisos = []
    if registrado.sin_tramo:
        avisos.append(
            f"servicio registrado: {registrado.sin_tramo} de {cerrados} casos cerrados sin tramo, "
            "fuera de h_hat_registrado"
        )
    if registrado.tramo_abierto:
        avisos.append(
            f"servicio registrado: {registrado.tramo_abierto} casos cerrados con un tramo abierto, "
            "fuera de h_hat_registrado"
        )
    if registrado.fuera_de_calendario:
        avisos.append(
            f"servicio registrado: {registrado.fuera_de_calendario} casos con todos sus tramos fuera del calendario, "
            "entran con 0 a h_hat_registrado"
        )
    return avisos


def estimar_b(
    excepciones: pd.DataFrame,
    recepciones: pd.DataFrame,
    calendario: Calendario,
    dotacion: pd.DataFrame | None = None,
    *,
    reconstruccion_h: str = H_PREREGISTRO,
    tramos: pd.DataFrame | None = None,
    servicio_h: str = SERVICIO_RECONSTRUIDO,
) -> EstimacionB:
    """B_hat y su regimen desde el log de excepciones, las recepciones y (si hay) el roster.

    ``reconstruccion_h`` elige como sale h_hat de una serie de servicios (``h_desde_servicio``);
    ``servicio_h``, de cual: la reconstruida (seccion 5, el default) o la registrada, que pide
    ``tramos``. Con ``tramos`` el resultado trae siempre los dos h, cuantos casos tienen
    servicio registrado completo, el solape y los avisos de lo registrado, salga B_hat de la
    serie que salga. Las dos series miden los mismos casos: los cerrados con usuario en el log.
    Lo demas -- lambda, pe, n, las esperas y la presion de techo -- sale igual del mismo log.
    """
    _validar_reconstruccion(reconstruccion_h)
    _validar_servicio(servicio_h, tramos)
    exc, lectura_exc = leer_excepciones(excepciones)
    rec, lectura_rec = leer_recepciones(recepciones)
    advertencias: list[str] = []
    turnos = calendario.n_turnos
    desde, hasta = calendario.dias[0], calendario.dias[-1]

    dias_rec = rec["fecha"].to_numpy("datetime64[D]")
    n_rec = int(((dias_rec >= desde) & (dias_rec <= hasta)).sum())

    dias_apertura = exc["apertura"].to_numpy("datetime64[D]")
    en_ventana = (dias_apertura >= desde) & (dias_apertura <= hasta)
    exc = exc[en_ventana]
    casos = len(exc)
    apertura = calendario.a_operativo(exc["apertura"].to_numpy("datetime64[s]"))
    cierre = calendario.a_operativo(exc["cierre"].to_numpy("datetime64[s]"))

    lambda_hat = n_rec / turnos if n_rec > 0 else None
    pe_hat = casos / n_rec if n_rec > 0 else None
    if n_rec == 0:
        advertencias.append("sin recepciones registradas en la ventana: lambda y pe no se estiman")

    usuario = exc["usuario"].to_numpy(dtype=object)
    rec_serv = reconstruir_servicio(apertura, cierre, usuario)
    cerrados = int(rec_serv.servicio.size)
    h_reconstruido = h_desde_servicio(rec_serv.servicio, reconstruccion_h)
    registrado, lectura_tramos, h_registrado = None, None, None
    if tramos is not None:
        leidos, lectura_tramos = leer_tramos(tramos)
        ids = exc["id"].to_numpy(dtype=object)[_medibles(apertura, cierre, usuario)]
        registrado = servicio_registrado(ids, leidos, calendario)
        h_registrado = h_desde_servicio(registrado.servicio, reconstruccion_h)
    if servicio_h == SERVICIO_REGISTRADO:
        servicio, h_hat, que = registrado.servicio, h_registrado, "servicio registrado"
    else:
        servicio, h_hat, que = rec_serv.servicio, h_reconstruido, "servicio"
    if h_hat is None:
        advertencias.append(f"sin casos cerrados con {que} positivo: h no se estima")
    if registrado is not None:
        advertencias.extend(_avisos_registrado(registrado, cerrados))

    if dotacion is not None:
        n_hat, fuente_n = _n_de_dotacion(dotacion, calendario), FUENTE_DOTACION
    else:
        n_hat, fuente_n = concurrencia_maxima(rec_serv.inicio, rec_serv.fin), FUENTE_CONCURRENCIA
    if not n_hat:
        n_hat = None
        advertencias.append(f"n no se estima desde la {fuente_n}")

    b_hat = None
    if lambda_hat is not None and pe_hat is not None and h_hat is not None and n_hat is not None:
        b_hat = lambda_hat * pe_hat / (h_hat * n_hat)

    presion = presion_de_techo(rec_serv.espera)
    if presion is None:
        advertencias.append(f"menos de {MIN_ESPERAS_PARA_TECHO} casos con espera: sin presion de techo")
    regimen_por_b = regimen_de_b(b_hat) if b_hat is not None else None
    regimen = clasificar_regimen(b_hat, presion) if b_hat is not None else None

    ca2_hat = _scv(np.diff(np.sort(apertura[np.isfinite(apertura)])))
    cs2_hat = _scv(servicio)
    wq_predicha = None
    if b_hat is not None and b_hat < B_SUPERCRITICO and ca2_hat is not None and cs2_hat is not None:
        try:
            wq_predicha = ggc_approx(
                lambda_hat * pe_hat, h_hat, n_hat, math.sqrt(ca2_hat), math.sqrt(cs2_hat)
            ).wq
        except ValueError as exc_cola:
            advertencias.append(f"cola de referencia sin estimar: {exc_cola}")

    return EstimacionB(
        turnos=turnos,
        recepciones=n_rec,
        casos=casos,
        casos_cerrados=cerrados,
        lambda_hat=lambda_hat,
        pe_hat=pe_hat,
        h_hat=h_hat,
        reconstruccion_h=reconstruccion_h,
        servicio_h=servicio_h,
        h_hat_reconstruido=h_reconstruido,
        h_hat_registrado=h_registrado,
        casos_con_servicio_registrado=int(registrado.servicio.size) if registrado is not None else None,
        solape_tramos=registrado.solape if registrado is not None else None,
        n_hat=n_hat,
        fuente_n=fuente_n,
        b_hat=b_hat,
        regimen_por_b=regimen_por_b,
        presion_techo=presion,
        regimen=regimen,
        espera_media=float(np.mean(rec_serv.espera)) if cerrados else None,
        espera_maxima=float(np.max(rec_serv.espera)) if cerrados else None,
        ca2_hat=ca2_hat,
        cs2_hat=cs2_hat,
        wq_predicha=wq_predicha,
        advertencias=tuple(advertencias),
        lectura_excepciones=lectura_exc,
        lectura_recepciones=lectura_rec,
        lectura_tramos=lectura_tramos,
    )
