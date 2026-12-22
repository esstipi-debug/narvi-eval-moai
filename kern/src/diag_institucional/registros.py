"""Contrato de datos Nivel 0 del diagnostico institucional: leer el registro sucio igual.

Pre-registro (2026-10-30),
seccion 4. Cinco archivos, ninguno exige acceso a planta, y un sexto opcional (propuesta de
enmienda del 2026-11-02):

=====================  ==========================================================
Log de excepciones     ``id``, ``ts_apertura``, ``ts_cierre``, ``usuario_resolutor``, ``tipo``
Recepciones            ``fecha``, ``turno``, ``documento``
Ajustes de inventario  ``fecha_contable``, ``cantidad``, ``valor``, ``documento``
Actividad fisica       ``fecha``, ``movimientos``
Dotacion (opcional)    ``fecha``, ``turno``, ``personas_para_excepciones``
Tramos (opcional)      ``id``, ``usuario_resolutor``, ``ts_inicio``, ``ts_fin``
Conteos (S4)           ``fecha``, ``sku``, ``ubicacion``, ``cantidad_sistema``, ``cantidad_contada``, ``costo_unitario``
Ordenes (S4)           ``fecha``, ``sku``, ``cantidad``, ``estado``, ``documento``; ``valor`` opcional
=====================  ==========================================================

Los dos ultimos los pide la senal S4 (monto en juego) del pre-registro de la prueba del
flanco (2026-11-14), seccion 2. Ese
pre-registro no lista ``documento`` ni ``valor`` para las ordenes; el contrato interno exige
el primero (sin clave no hay duplicado por clave) y acepta el segundo, y los dos quedan
propuestos como enmienda (2026-11-18).

Un tramo de atencion es un intervalo en que el sistema dice que alguien trabajaba el caso: un
estado "en proceso", una tarea confirmada. Lo lee ``presion_bypass`` para estimar h sin
reconstruir el servicio.

**Lo que este modulo garantiza es que la suciedad cosmetica no cambia el dato.** Es la
misma especificacion que ``tests/test_suciedad_cosmetica_no_cambia_el_dato.py`` fija para
``jobs/intake.py``, aplicada a estos registros: los inyectores de
``src/simworld/lens.py`` (espacios y mayusculas en los ids, fechas con barra, filas
duplicadas por doble exportacion) tienen que leerse IGUAL que el archivo limpio. Tres
reglas, todas declaradas:

- un id se normaliza con ``strip().upper()``, y ``""``/``"nan"``/``"None"`` son ausencia,
  nunca un usuario llamado "NAN";
- una fecha con barra se lee dia-primero salvo que la columna demuestre lo contrario (un
  segundo componente mayor que 12 solo puede ser un dia). Es el orden que escribe
  ``lens.inject_mixed_date_formats`` y el de los ERP en castellano;
- una fila repetida se descarta por CLAVE (``id`` de la excepcion, ``documento`` de la
  recepcion y del ajuste, ``id`` + usuario + inicio del tramo), no por contenido: una doble
  exportacion repite la clave, y dos excepciones distintas nunca la comparten. Lo descartado
  se CUENTA (``Lectura``).

**El calendario de turnos es un dato del sitio, no de la verdad.** Saber que el turno
arranca a las 08:00 y dura 8 horas no revela lambda, pe, h ni n; sin ese dato, en cambio,
la formula del servicio reconstruido del pre-registro cruzaria la noche: el caso que el
resolutor cerro ayer a las 15:50 pasaria a ser el "caso anterior" del que abre hoy, y su
servicio incluiria dieciseis horas de planta cerrada. Por eso ``Calendario`` lleva el
reloj de PARED al tiempo OPERATIVO (turnos encadenados, sin las horas fuera de turno),
y todo lo que mide duraciones mide ahi.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

COLUMNAS_EXCEPCIONES = ("id", "ts_apertura", "ts_cierre", "usuario_resolutor", "tipo")
COLUMNAS_RECEPCIONES = ("fecha", "turno", "documento")
COLUMNAS_AJUSTES = ("fecha_contable", "cantidad", "valor", "documento")
COLUMNAS_ACTIVIDAD = ("fecha", "movimientos")
COLUMNAS_DOTACION = ("fecha", "turno", "personas_para_excepciones")
COLUMNAS_TRAMOS = ("id", "usuario_resolutor", "ts_inicio", "ts_fin")
COLUMNAS_CONTEOS = ("fecha", "sku", "ubicacion", "cantidad_sistema", "cantidad_contada", "costo_unitario")
COLUMNAS_ORDENES = ("fecha", "sku", "cantidad", "estado", "documento")
#: Opcional en las ordenes: el monto de la linea. Sin el, S4 no mide ni sus compras ni su cobertura.
COLUMNA_VALOR_ORDEN = "valor"

ESTADO_PROPUESTA = "PROPUESTA"
ESTADO_CONFIRMADA = "CONFIRMADA"
ESTADO_RECIBIDA = "RECIBIDA"
ESTADO_CANCELADA = "CANCELADA"
#: Vocabulario canonico del estado de una orden. El adaptador del export traduce el del ERP;
#: un estado que no esta aca es una fila invalida, no una decision que se adivina.
ESTADOS_ORDEN = (ESTADO_PROPUESTA, ESTADO_CONFIRMADA, ESTADO_RECIBIDA, ESTADO_CANCELADA)

_CLAVE_CONTEO = ["fecha", "sku", "ubicacion"]
_CLAVE_ORDEN = ["documento", "sku"]

#: Lo que una exportacion escribe cuando el campo esta vacio. Normalizado a mayusculas.
_AUSENTES = frozenset({"", "NAN", "NONE", "NAT", "NULL", "<NA>"})

_SEGUNDOS_POR_HORA = 3600.0


@dataclass(frozen=True)
class Calendario:
    """Dias habiles y UN turno por dia, con su hora de inicio y su largo.

    El tiempo OPERATIVO se mide en turnos: ``t = 3.25`` es un cuarto del cuarto turno.
    Encadenar los turnos borra la noche y el fin de semana, que es lo que hace exacta la
    reconstruccion del servicio cuando el resolutor no hace pausas (ver
    ``src/diag_institucional/presion_bypass.py``).

    El campo ``dias`` es un ``ndarray``, asi que ``==`` y ``hash()`` sobre la instancia
    no sirven (mismo aviso que ``WorldState`` en ``src/simworld/world.py``).
    """

    dias: np.ndarray
    inicio_turno_h: float = 8.0
    horas_turno: float = 8.0

    def __post_init__(self) -> None:
        dias = np.asarray(self.dias, dtype="datetime64[D]")
        if dias.ndim != 1 or dias.size == 0:
            raise ValueError("el calendario necesita al menos un dia habil")
        if np.any(np.diff(dias).astype(np.int64) <= 0):
            raise ValueError("los dias del calendario tienen que ser estrictamente crecientes")
        if not 0.0 < self.horas_turno <= 24.0:
            raise ValueError(f"horas_turno fuera de rango: {self.horas_turno}")
        if self.inicio_turno_h < 0.0 or self.inicio_turno_h + self.horas_turno > 24.0:
            raise ValueError("el turno tiene que caber dentro del dia calendario")
        object.__setattr__(self, "dias", dias)

    @property
    def n_turnos(self) -> int:
        return int(self.dias.size)

    def a_calendario(self, t: np.ndarray) -> np.ndarray:
        """Tiempo operativo (turnos) -> ``datetime64[s]``. ``nan`` -> ``NaT``.

        ``t = k`` exacto cae al INICIO del turno ``k``; el final del horizonte
        (``t = n_turnos``) cae al cierre del ultimo turno.
        """
        t = np.asarray(t, dtype=float)
        fuera = ~np.isfinite(t)
        tt = np.where(fuera, 0.0, np.clip(t, 0.0, float(self.n_turnos)))
        k = np.minimum(np.floor(tt).astype(np.int64), self.n_turnos - 1)
        frac = tt - k
        segundos = np.rint((self.inicio_turno_h + frac * self.horas_turno) * _SEGUNDOS_POR_HORA)
        ts = self.dias[k].astype("datetime64[s]") + segundos.astype(np.int64).astype("timedelta64[s]")
        return np.where(fuera, np.datetime64("NaT", "s"), ts)

    def a_operativo(self, ts: np.ndarray) -> np.ndarray:
        """``datetime64`` -> tiempo operativo (turnos). ``NaT`` -> ``nan``.

        Una marca fuera del horario se recorta al borde de su turno, y una marca en un dia
        no habil cae al inicio del siguiente turno: es el primer momento en que alguien
        pudo haber trabajado ese caso.
        """
        ts = np.asarray(ts, dtype="datetime64[s]")
        nat = np.isnat(ts)
        segura = np.where(nat, self.dias[0].astype("datetime64[s]"), ts)
        dia = segura.astype("datetime64[D]")
        k = np.searchsorted(self.dias, dia)
        k_valido = np.minimum(k, self.n_turnos - 1)
        habil = (k < self.n_turnos) & (self.dias[k_valido] == dia)
        segundos = (segura - dia.astype("datetime64[s]")).astype(np.int64)
        frac = np.clip((segundos / _SEGUNDOS_POR_HORA - self.inicio_turno_h) / self.horas_turno, 0.0, 1.0)
        op = np.where(habil, k + frac, k.astype(float))
        return np.where(nat, np.nan, op)

    def periodos(self) -> np.ndarray:
        """El mes contable de cada dia habil, como ``datetime64[M]``."""
        return self.dias.astype("datetime64[M]")


def calendario_habil(
    inicio: str = "2025-01-01",
    meses: int = 12,
    *,
    inicio_turno_h: float = 8.0,
    horas_turno: float = 8.0,
) -> Calendario:
    """Lunes a viernes desde ``inicio`` durante ``meses`` meses calendario, sin feriados."""
    if meses < 1:
        raise ValueError("meses tiene que ser >= 1")
    desde = np.datetime64(inicio, "D")
    hasta = (desde.astype("datetime64[M]") + meses).astype("datetime64[D]")
    todos = np.arange(desde, hasta, dtype="datetime64[D]")
    return Calendario(
        dias=todos[np.is_busday(todos)],
        inicio_turno_h=inicio_turno_h,
        horas_turno=horas_turno,
    )


@dataclass(frozen=True)
class Lectura:
    """Cuantas filas entraron, cuantas se descartaron y por que. Nunca en silencio."""

    filas: int
    duplicadas: int
    invalidas: int


@dataclass(frozen=True)
class LecturaConteos(Lectura):
    """La lectura de conteos nombra ademas QUE dias perdieron filas.

    Un dia de conteo es la suma de sus ubicaciones: si una se descarto (conflicto o cantidad
    ilegible), netear las que quedan da una diferencia que nadie conto. ``claves_incompletas``
    son esos ``(sku, fecha ISO)``; ``sin_clave`` cuenta las filas descartadas sin sku o fecha
    legible, que no se puede decir que dia completaban.
    """

    claves_incompletas: tuple[tuple[str, str], ...] = ()
    sin_clave: int = 0


def _faltan(df: pd.DataFrame, columnas: tuple[str, ...], archivo: str) -> None:
    faltan = [c for c in columnas if c not in df.columns]
    if faltan:
        raise ValueError(f"al {archivo} le faltan columnas del contrato Nivel 0: {faltan}")


def _por_valor_unico(serie: pd.Series, transformar) -> tuple[np.ndarray, np.ndarray]:
    """Aplica ``transformar`` a cada valor DISTINTO una sola vez: una fecha o un usuario se
    repiten miles de veces en un registro. Devuelve ``(codigos, transformados)``; el
    codigo -1 es un faltante del archivo."""
    codigos, unicos = pd.factorize(serie, use_na_sentinel=True)
    return codigos, transformar(pd.Series(np.asarray(unicos, dtype=object), dtype="object"))


def normalizar_id(serie: pd.Series) -> pd.Series:
    """``strip().upper()``; lo que una exportacion escribe por "vacio" pasa a ``<NA>``."""

    def limpiar(unicos: pd.Series) -> np.ndarray:
        texto = [str(v).strip().upper() for v in unicos]
        return np.array([None if t in _AUSENTES else t for t in texto], dtype=object)

    codigos, limpios = _por_valor_unico(serie, limpiar)
    valores = np.full(codigos.size, None, dtype=object)
    presentes = codigos >= 0
    valores[presentes] = limpios[codigos[presentes]]
    return pd.Series(valores, index=serie.index, dtype="string")


def _dia_primero(con_barra: pd.Series) -> bool:
    """Orden de una columna de fechas con barra, leido de la columna entera.

    Un primer componente mayor que 12 solo puede ser un dia; un segundo mayor que 12 solo
    puede ser un dia en la otra posicion. Sin evidencia se asume dia-primero (declarado
    en el encabezado del modulo).
    """
    partes = con_barra.str.split("/", n=2, expand=True)
    primero = pd.to_numeric(partes[0], errors="coerce")
    segundo = pd.to_numeric(partes[1], errors="coerce")
    if bool((primero > 12).any()):
        return True
    if bool((segundo > 12).any()):
        return False
    return True


def parsear_fechas(serie: pd.Series) -> pd.Series:
    """Fechas o marcas de tiempo en ISO o con barra -> ``datetime64[ns]``; ilegible -> ``NaT``.

    ISO: ``2025-03-04``, ``2025-03-04 08:15:00``, ``2025-03-04T08:15:00``. Con barra:
    ``04/03/2025`` con hora opcional (``HH:MM`` o ``HH:MM:SS``).
    """
    codigos, fechas = _por_valor_unico(serie, _parsear_unicos)
    valores = np.full(codigos.size, np.datetime64("NaT", "ns"), dtype="datetime64[ns]")
    presentes = codigos >= 0
    valores[presentes] = fechas.to_numpy(dtype="datetime64[ns]")[codigos[presentes]]
    return pd.Series(valores, index=serie.index)


def _parsear_unicos(serie: pd.Series) -> pd.Series:
    """El parseo de ``parsear_fechas`` sobre valores ya distintos."""
    s = serie.astype("string").str.strip()
    vacio = s.isna() | s.str.upper().isin(_AUSENTES)
    barra = s.str.contains("/", regex=False).fillna(False).astype(bool) & ~vacio
    iso = ~barra & ~vacio
    out = pd.Series(pd.NaT, index=serie.index, dtype="datetime64[ns]")
    if iso.any():
        out.loc[iso] = pd.to_datetime(s[iso], format="ISO8601", errors="coerce")
    if barra.any():
        fecha = "%d/%m/%Y" if _dia_primero(s[barra]) else "%m/%d/%Y"
        for formato in (f"{fecha} %H:%M:%S", f"{fecha} %H:%M", fecha):
            pendiente = barra & out.isna()
            if not pendiente.any():
                break
            out.loc[pendiente] = pd.to_datetime(s[pendiente], format=formato, errors="coerce")
    return out


def _numero(serie: pd.Series) -> pd.Series:
    return pd.to_numeric(serie, errors="coerce")


def leer_excepciones(df: pd.DataFrame) -> tuple[pd.DataFrame, Lectura]:
    """El log de excepciones normalizado: ``id``, ``apertura``, ``cierre``, ``usuario``, ``tipo``.

    Una fila sin ``id`` o sin apertura legible es invalida: no hay caso que contar. Una sin
    cierre es un caso ABIERTO y se conserva (cuenta para pe, no para h).
    """
    _faltan(df, COLUMNAS_EXCEPCIONES, "log de excepciones")
    out = pd.DataFrame(
        {
            "id": normalizar_id(df["id"]),
            "apertura": parsear_fechas(df["ts_apertura"]),
            "cierre": parsear_fechas(df["ts_cierre"]),
            "usuario": normalizar_id(df["usuario_resolutor"]),
            "tipo": normalizar_id(df["tipo"]),
        }
    )
    validas = out["id"].notna() & out["apertura"].notna()
    invalidas = int((~validas).sum())
    out = out[validas]
    antes = len(out)
    out = out.drop_duplicates(subset="id", keep="first").reset_index(drop=True)
    return out, Lectura(filas=len(df), duplicadas=antes - len(out), invalidas=invalidas)


def leer_recepciones(df: pd.DataFrame) -> tuple[pd.DataFrame, Lectura]:
    """Recepciones registradas: ``fecha`` (dia), ``turno``, ``documento``; una por documento."""
    _faltan(df, COLUMNAS_RECEPCIONES, "archivo de recepciones")
    out = pd.DataFrame(
        {
            "fecha": parsear_fechas(df["fecha"]).dt.normalize(),
            "turno": normalizar_id(df["turno"]),
            "documento": normalizar_id(df["documento"]),
        }
    )
    validas = out["fecha"].notna() & out["documento"].notna()
    invalidas = int((~validas).sum())
    out = out[validas]
    antes = len(out)
    out = out.drop_duplicates(subset="documento", keep="first").reset_index(drop=True)
    return out, Lectura(filas=len(df), duplicadas=antes - len(out), invalidas=invalidas)


def leer_ajustes(df: pd.DataFrame) -> tuple[pd.DataFrame, Lectura]:
    """Ajustes de inventario, UNO POR DOCUMENTO: la unidad del contraste de Campbell.

    Las filas identicas (doble exportacion) se descartan antes de agregar; las lineas
    distintas de un mismo documento se suman. Un documento con dos fechas contables es
    invalido: no se puede decir en que dia del periodo cayo.
    """
    _faltan(df, COLUMNAS_AJUSTES, "archivo de ajustes")
    lineas = pd.DataFrame(
        {
            "fecha": parsear_fechas(df["fecha_contable"]).dt.normalize(),
            "documento": normalizar_id(df["documento"]),
            "cantidad": _numero(df["cantidad"]),
            "valor": _numero(df["valor"]),
        }
    )
    validas = lineas["fecha"].notna() & lineas["documento"].notna()
    invalidas = int((~validas).sum())
    lineas = lineas[validas]
    antes = len(lineas)
    lineas = lineas.drop_duplicates()
    duplicadas = antes - len(lineas)
    fechas_por_doc = lineas.groupby("documento")["fecha"].nunique()
    ambiguos = fechas_por_doc.index[fechas_por_doc > 1]
    invalidas += int(lineas["documento"].isin(ambiguos).sum())
    lineas = lineas[~lineas["documento"].isin(ambiguos)]
    out = (
        lineas.groupby("documento", as_index=False)
        .agg(fecha=("fecha", "first"), cantidad=("cantidad", "sum"), valor=("valor", "sum"))
        .sort_values(["fecha", "documento"], kind="stable")
        .reset_index(drop=True)
    )
    return out, Lectura(filas=len(df), duplicadas=duplicadas, invalidas=invalidas)


def leer_actividad(df: pd.DataFrame) -> tuple[pd.DataFrame, Lectura]:
    """Actividad fisica diaria: ``fecha`` -> ``movimientos``, un renglon por dia.

    Las filas identicas se descartan; dos filas DISTINTAS del mismo dia se suman (una
    exportacion partida por almacen, por ejemplo).
    """
    _faltan(df, COLUMNAS_ACTIVIDAD, "archivo de actividad")
    filas = pd.DataFrame(
        {
            "fecha": parsear_fechas(df["fecha"]).dt.normalize(),
            "movimientos": _numero(df["movimientos"]),
        }
    )
    validas = filas["fecha"].notna() & filas["movimientos"].notna() & (filas["movimientos"] >= 0)
    invalidas = int((~validas).sum())
    filas = filas[validas]
    antes = len(filas)
    filas = filas.drop_duplicates()
    duplicadas = antes - len(filas)
    out = filas.groupby("fecha", as_index=False)["movimientos"].sum().sort_values("fecha").reset_index(drop=True)
    return out, Lectura(filas=len(df), duplicadas=duplicadas, invalidas=invalidas)


def leer_dotacion(df: pd.DataFrame) -> tuple[pd.DataFrame, Lectura]:
    """Dotacion para excepciones por turno; repetidos exactos se descartan."""
    _faltan(df, COLUMNAS_DOTACION, "archivo de dotacion")
    filas = pd.DataFrame(
        {
            "fecha": parsear_fechas(df["fecha"]).dt.normalize(),
            "turno": normalizar_id(df["turno"]),
            "personas": _numero(df["personas_para_excepciones"]),
        }
    )
    validas = filas["fecha"].notna() & filas["personas"].notna() & (filas["personas"] >= 0)
    invalidas = int((~validas).sum())
    filas = filas[validas]
    antes = len(filas)
    filas = filas.drop_duplicates().reset_index(drop=True)
    return filas, Lectura(filas=len(df), duplicadas=antes - len(filas), invalidas=invalidas)


def leer_tramos(df: pd.DataFrame) -> tuple[pd.DataFrame, Lectura]:
    """Los tramos de atencion normalizados: ``id``, ``usuario``, ``inicio``, ``fin``.

    Una fila sin ``id``, sin inicio legible o que termina antes de empezar es invalida. Una
    sin fin es un tramo ABIERTO y se conserva: dice que el servicio de su caso no esta
    completo. La clave es ``(id, usuario, inicio)``: dos tramos distintos de un mismo caso y
    usuario no empiezan en el mismo instante.
    """
    _faltan(df, COLUMNAS_TRAMOS, "archivo de tramos")
    out = pd.DataFrame(
        {
            "id": normalizar_id(df["id"]),
            "usuario": normalizar_id(df["usuario_resolutor"]),
            "inicio": parsear_fechas(df["ts_inicio"]),
            "fin": parsear_fechas(df["ts_fin"]),
        }
    )
    validas = out["id"].notna() & out["inicio"].notna() & ~(out["fin"] < out["inicio"])
    invalidas = int((~validas).sum())
    out = out[validas]
    antes = len(out)
    out = out.drop_duplicates(subset=["id", "usuario", "inicio"], keep="first").reset_index(drop=True)
    return out, Lectura(filas=len(df), duplicadas=antes - len(out), invalidas=invalidas)


def leer_conteos(df: pd.DataFrame) -> tuple[pd.DataFrame, LecturaConteos]:
    """Conteos fisicos: ``fecha``, ``sku``, ``ubicacion``, ``sistema``, ``contada``, ``costo``.

    Uno por ``(fecha, sku, ubicacion)``. Una fila repetida identica (doble exportacion) se
    descarta y se cuenta; dos filas DISTINTAS con la misma clave son invalidas las dos: sin
    hora no se sabe cual fue el conteo final, y elegir una seria inventar el piso. Una fila
    sin fecha, sin sku o sin cantidades legibles es invalida, y tambien una cantidad contada
    negativa. Un stock del sistema negativo vale: hay ERP que lo permiten, y es justo lo que
    la senal mira. La ubicacion puede venir vacia (un almacen sin bins).

    Un costo unitario cero, negativo o ilegible queda SIN costo (``NaN``) y la fila vale: un
    costo de 0 no es una medicion, es el dato perdido en la carga (``lens.inject_zero_cost``).

    Lo descartado no se pierde en silencio: :class:`LecturaConteos` nombra cada dia de conteo
    que perdio una fila, para que nadie netee lo que quedo de el.
    """
    _faltan(df, COLUMNAS_CONTEOS, "archivo de conteos")
    costo = _numero(df["costo_unitario"])
    out = pd.DataFrame(
        {
            "fecha": parsear_fechas(df["fecha"]).dt.normalize(),
            "sku": normalizar_id(df["sku"]),
            "ubicacion": normalizar_id(df["ubicacion"]),
            "sistema": _numero(df["cantidad_sistema"]),
            "contada": _numero(df["cantidad_contada"]),
            "costo": costo.where(costo > 0),
        }
    )
    validas = out["fecha"].notna() & out["sku"].notna() & out["sistema"].notna() & (out["contada"] >= 0)
    descartadas = out[~validas]
    out = out[validas]
    antes = len(out)
    out = out.drop_duplicates()
    duplicadas = antes - len(out)
    conflicto = out.duplicated(subset=_CLAVE_CONTEO, keep=False)
    descartadas = pd.concat([descartadas, out[conflicto]])
    out = out[~conflicto].sort_values(["sku", "fecha", "ubicacion"], kind="stable").reset_index(drop=True)
    con_clave = descartadas["sku"].notna() & descartadas["fecha"].notna()
    claves = {
        (str(sku), fecha.date().isoformat())
        for sku, fecha in zip(descartadas.loc[con_clave, "sku"], descartadas.loc[con_clave, "fecha"], strict=True)
    }
    return out, LecturaConteos(
        filas=len(df),
        duplicadas=duplicadas,
        invalidas=len(descartadas),
        claves_incompletas=tuple(sorted(claves)),
        sin_clave=int((~con_clave).sum()),
    )


def leer_ordenes(df: pd.DataFrame) -> tuple[pd.DataFrame, Lectura]:
    """Ordenes o propuestas: ``fecha``, ``sku``, ``documento``, ``estado``, ``cantidad``, ``valor``.

    Una por ``(documento, sku)``. Las filas identicas se descartan y se cuentan; las lineas
    DISTINTAS de un mismo documento y sku se suman (una entrega partida), igual que los
    ajustes de :func:`leer_ajustes`. Una clave con dos fechas o dos estados es invalida: no se
    puede decir cuando ni que se decidio. Una fila sin fecha, sku o documento, con cantidad
    no positiva, con estado fuera de :data:`ESTADOS_ORDEN` o con valor negativo es invalida.

    ``valor`` es opcional. Una orden cuyas lineas no lo traen todas queda sin valor (``NaN``):
    sumar solo las que lo traen mostraria una compra mas chica que la real.

    Sin numero de linea en el contrato, dos lineas IDENTICAS de un mismo documento (misma
    fecha, sku, cantidad, estado y valor) no se distinguen de una doble exportacion: cuentan
    una vez. Es la misma convencion de :func:`leer_ajustes`.
    """
    _faltan(df, COLUMNAS_ORDENES, "archivo de ordenes")
    if COLUMNA_VALOR_ORDEN in df.columns:
        valor = _numero(df[COLUMNA_VALOR_ORDEN])
    else:
        valor = pd.Series(np.nan, index=df.index, dtype=float)
    lineas = pd.DataFrame(
        {
            "fecha": parsear_fechas(df["fecha"]).dt.normalize(),
            "sku": normalizar_id(df["sku"]),
            "documento": normalizar_id(df["documento"]),
            "estado": normalizar_id(df["estado"]),
            "cantidad": _numero(df["cantidad"]),
            "valor": valor,
        }
    )
    estado_valido = lineas["estado"].isin(ESTADOS_ORDEN).fillna(False).astype(bool)
    validas = (
        lineas["fecha"].notna()
        & lineas["sku"].notna()
        & lineas["documento"].notna()
        & (lineas["cantidad"] > 0)
        & estado_valido
        & ~(lineas["valor"] < 0)
    )
    invalidas = int((~validas).sum())
    lineas = lineas[validas]
    antes = len(lineas)
    lineas = lineas.drop_duplicates()
    duplicadas = antes - len(lineas)
    grupos = lineas.groupby(_CLAVE_ORDEN)
    ambiguas = (grupos["fecha"].transform("nunique") > 1) | (grupos["estado"].transform("nunique") > 1)
    invalidas += int(ambiguas.sum())
    lineas = lineas[~ambiguas]
    out = lineas.groupby(_CLAVE_ORDEN, as_index=False).agg(
        fecha=("fecha", "first"),
        estado=("estado", "first"),
        cantidad=("cantidad", "sum"),
        valor=("valor", "sum"),
        con_valor=("valor", "count"),
        lineas=("cantidad", "size"),
    )
    out["valor"] = out["valor"].where(out["con_valor"] == out["lineas"])
    out = (
        out[["fecha", "sku", "documento", "estado", "cantidad", "valor"]]
        .sort_values(["sku", "fecha", "documento"], kind="stable")
        .reset_index(drop=True)
    )
    return out, Lectura(filas=len(df), duplicadas=duplicadas, invalidas=invalidas)
