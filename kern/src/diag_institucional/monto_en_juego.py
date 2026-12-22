"""S4 · monto en juego: cuanto le habria costado a un agente decidir compras sobre un registro
de inventario que no coincide con el piso.

Pre-registro (2026-11-14), seccion 4 (l.39) y seccion 5 (l.50). Diseno aprobado el 2026-11-18. La definicion no se toca: en
cada revision de reposicion, que se habria pedido con el stock del registro y que con el stock
corregido por el conteo siguiente; pedir de mas se valoriza como capital inmovilizado, pedir de
menos como quiebre. S4 pasa con al menos 1 % de las compras de la ventana (umbral ``[I]``, sin
firmar: no se ajusta mirando resultados del sintetico).

**Como se cuenta.** Una revision es una linea de orden en un estado de decision. La corrige el
primer conteo de su SKU POSTERIOR a la fecha de la orden (un conteo del mismo dia ya estaba
asentado cuando se decidio). El error de ese conteo es NETO por SKU: una unidad en el bin
equivocado baja el IRA de S1 y no cambia la compra. Se supone que la diferencia se fue armando
entre el conteo anterior (o el inicio de la ventana) y este, asi que a cada orden le toca la
parte ya armada: ``e(r) = v * (r - p) / (c - p)``. La orden corregida responde uno a uno a esa
parte (nivel objetivo, MRP neto): pide de mas lo que el registro escondia, pide de menos lo que
el registro inventaba.

**El error de un conteo se gasta una sola vez.** Un error que dura hasta el conteo desvia la
compra una vez: lo pedido de mas queda en el sistema y las revisiones siguientes piden normal.
Por eso cada orden absorbe solo el INCREMENTO de ``e(r)`` desde la orden anterior del tramo; si
la orden no alcanza a absorberlo, la deuda pasa a la siguiente y ninguna orden corregida es
negativa. Restar el error entero en cada revision lo contaria tantas veces como revisiones hubo.

**Chips.** Cada numero dice de donde sale: ``medido`` (del export), ``declarado`` (depende de un
parametro que declaro la empresa, como la tasa de mantener o el total de compras) o
``no_medido`` (``None``, nunca 0 ni ``nan``). Una cuenta lleva el chip mas debil de sus entradas.

**Lo que v1 no mide, y lo dice.** El quiebre: las unidades pedidas de menos se cuentan pero no se
valorizan, y una revision que nunca existio (el registro dice que hay, no se pide nada) no se
ve. Por eso cualquier conteo con stock fantasma cuyo tramo toca la ventana impide afirmar que S4
no pasa. Tampoco hay adaptador a un ERP: este modulo lee el contrato interno Nivel 0
(``registros.leer_conteos`` y ``registros.leer_ordenes``).

**Lo que se perdio al leer, tampoco se calla.** Un dia de conteo que perdio una fila (conflicto o
cantidad ilegible) sigue cortando el tramo, pero sus revisiones salen ``conteo_incompleto`` y no
se puede afirmar "no pasa". Una fila de conteo sin sku o fecha, o una orden invalida, impiden
cualquier veredicto: pueden completar un dia que si se neteo, o ser una compra que falta en el
denominador.

Puro y determinista: sin I/O, sin reloj, dataclasses congeladas.
"""

from __future__ import annotations

import bisect
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

import pandas as pd

from src.diag_institucional.registros import (
    ESTADO_CONFIRMADA,
    ESTADO_RECIBIDA,
    ESTADOS_ORDEN,
    Lectura,
    LecturaConteos,
    leer_conteos,
    leer_ordenes,
)

MEDIDO = "medido"
DECLARADO = "declarado"
NO_MEDIDO = "no_medido"
CHIPS = (MEDIDO, DECLARADO, NO_MEDIDO)
_FUERZA = {MEDIDO: 2, DECLARADO: 1, NO_MEDIDO: 0}

PASA = "pasa"
NO_PASA = "no_pasa"
NO_SE_PUEDE_MEDIR = "no_se_puede_medir"

#: La revision tiene un conteo posterior que la corrige.
MEDIDA = "medida"
#: Despues de la orden no hubo conteo de su SKU: no hay contra que corregir el registro.
SIN_CONTEO_POSTERIOR = "sin_conteo_posterior"
#: El conteo que la corrige perdio filas al leerse: netear lo que quedo daria un error falso.
CONTEO_INCOMPLETO = "conteo_incompleto"

#: Pre-registro, seccion 5: umbral elegido ``[I]``, sin firmar.
UMBRAL_S4 = 0.01
#: Propuesto ``[I]`` en el diseno del 2026-11-18, a firmar como enmienda de la seccion 5: por
#: debajo, la estimacion sobre lo cubierto no alcanza para decir que S4 no pasa.
COBERTURA_MINIMA = 0.50
#: Lo que se compro: es lo que inmoviliza capital y lo que suma a las compras de la ventana.
ESTADOS_DECISION = (ESTADO_CONFIRMADA, ESTADO_RECIBIDA)
DIAS_POR_ANIO = 365.0


@dataclass(frozen=True)
class Dato:
    """Un numero con su chip. ``valor`` es ``None`` si y solo si el chip es ``no_medido``."""

    valor: float | None
    chip: str

    def __post_init__(self) -> None:
        if self.chip not in CHIPS:
            raise ValueError(f"chip desconocido: {self.chip!r}; conocidos: {CHIPS}")
        if (self.valor is None) != (self.chip == NO_MEDIDO):
            raise ValueError("un dato no medido no lleva valor, y uno medido o declarado si")


SIN_MEDIR = Dato(None, NO_MEDIDO)


@dataclass(frozen=True)
class RevisionS4:
    """Una orden de la ventana cruzada con el conteo que la corrige."""

    fecha: date
    sku: str
    documento: str
    estado_orden: str
    cantidad: float
    valor: float | None
    medicion: str
    #: Conteo anterior del SKU, o el inicio de la ventana: donde arranca el prorrateo.
    desde: date
    conteo: date | None
    error_atribuido: float | None
    de_mas: float | None
    de_menos: float | None
    cantidad_corregida: float | None
    capital: Dato
    costo_mantener: Dato


@dataclass(frozen=True)
class GrupoS4:
    """Las revisiones de un SKU o de un mes. ``capital`` es ``no_medido`` si falta una parte."""

    clave: str
    revisiones: int
    medidas: int
    de_mas: float
    de_menos: float
    sin_costo: int
    capital: Dato
    costo_mantener: Dato


@dataclass(frozen=True)
class MontoEnJuego:
    """El resultado de S4: el monto, su comparacion con las compras y el veredicto."""

    inicio: date
    fin: date
    revisiones: tuple[RevisionS4, ...]
    por_sku: tuple[GrupoS4, ...]
    por_periodo: tuple[GrupoS4, ...]
    compras: Dato
    compras_cubiertas: Dato
    cobertura: Dato
    #: Suma de las revisiones cuyo capital se midio: cota inferior del monto.
    monto_medido: Dato
    #: El monto entero: ``no_medido`` si alguna revision medida no tiene costo.
    monto: Dato
    #: ``monto_medido`` sobre las compras de la ventana: la cota que decide "pasa".
    pct_medido: Dato
    #: ``monto_medido`` sobre las compras cubiertas: la estimacion que decide "no pasa".
    pct_cubiertas: Dato
    costo_mantener: Dato
    de_mas: float
    de_menos: float
    sin_costo: int
    sin_conteo_posterior: int
    eventos_fantasma: int
    #: Conteos que perdieron filas al leerse y cuyo tramo toca la ventana.
    conteos_incompletos: int
    veredicto: str
    motivos: tuple[str, ...]
    umbral: float
    cobertura_minima: float
    lectura_conteos: LecturaConteos
    lectura_ordenes: Lectura


@dataclass(frozen=True)
class _Eventos:
    """Los conteos de un SKU, uno por dia: fecha, error neto (``None`` si el dia quedo
    incompleto) y costo unitario."""

    fechas: tuple[date, ...]
    errores: tuple[float | None, ...]
    costos: tuple[float | None, ...]


_SIN_EVENTOS = _Eventos(fechas=(), errores=(), costos=())


@dataclass(frozen=True)
class _Tramo:
    sku: str
    desde: date
    conteo: date
    costo: float | None
    tasa: float | None


def _mas_debil(*chips: str) -> str:
    return min(chips, key=_FUERZA.__getitem__)


def _sumar(datos: Sequence[Dato]) -> Dato:
    """Suma completa: si una parte no se midio, el total tampoco. Sin partes, no medido."""
    if not datos or any(d.valor is None for d in datos):
        return SIN_MEDIR
    return Dato(math.fsum(d.valor for d in datos), _mas_debil(*(d.chip for d in datos)))


def _opcional(valor: object) -> float | None:
    return None if pd.isna(valor) else float(valor)


def _dia(valor: object) -> pd.Timestamp:
    """Un dia sin zona horaria: las fechas del export son dias de calendario local."""
    ts = pd.Timestamp(valor)
    if not pd.isna(ts) and ts.tzinfo is not None:
        ts = ts.tz_localize(None)
    return ts.normalize()


def _ventana(inicio: object, fin: object) -> tuple[pd.Timestamp, pd.Timestamp]:
    desde, hasta = _dia(inicio), _dia(fin)
    if pd.isna(desde) or pd.isna(hasta) or desde >= hasta:
        raise ValueError(f"ventana invalida: inicio {inicio!r} tiene que ser anterior a fin {fin!r}")
    return desde, hasta


def _estados(estados_decision: Sequence[str]) -> tuple[str, ...]:
    estados = tuple(str(e).strip().upper() for e in estados_decision)
    desconocidos = [e for e in estados if e not in ESTADOS_ORDEN]
    if not estados or desconocidos:
        raise ValueError(f"estados de decision invalidos: {desconocidos or 'ninguno'}; conocidos: {ESTADOS_ORDEN}")
    return estados


def _validar(tasa: float | None, compras: float | None, umbral: float, cobertura_minima: float) -> None:
    if tasa is not None and not (math.isfinite(tasa) and tasa >= 0):
        raise ValueError(f"tasa_mantener_anual tiene que ser finita y no negativa: {tasa}")
    if compras is not None and not (math.isfinite(compras) and compras > 0):
        raise ValueError(f"compras_declaradas tiene que ser finita y positiva: {compras}")
    if not 0 < umbral < 1:
        raise ValueError(f"umbral fuera de (0, 1): {umbral}")
    if not 0 <= cobertura_minima <= 1:
        raise ValueError(f"cobertura_minima fuera de [0, 1]: {cobertura_minima}")


def _eventos(conteos: pd.DataFrame, incompletas: Sequence[tuple[str, str]]) -> dict[str, _Eventos]:
    """Un evento por (sku, fecha): el error se netea entre ubicaciones y el costo se promedia.

    Un dia que perdio alguna fila al leerse queda como evento SIN error (``None``): el conteo
    existio, asi que sigue cortando el tramo, pero lo que quedo de el no da numero.
    """
    dias: dict[str, dict[date, tuple[float | None, float | None]]] = {}
    if not conteos.empty:
        por_dia = (
            conteos.assign(error=conteos["contada"] - conteos["sistema"])
            .groupby(["sku", "fecha"], sort=True)
            .agg(error=("error", "sum"), costo=("costo", "mean"))
        )
        for (sku, fecha), fila in por_dia.iterrows():
            dias.setdefault(str(sku), {})[fecha.date()] = (float(fila["error"]), _opcional(fila["costo"]))
    for sku, fecha_iso in incompletas:
        dias.setdefault(sku, {})[date.fromisoformat(fecha_iso)] = (None, None)
    return {
        sku: _Eventos(
            fechas=tuple(sorted(por_fecha)),
            errores=tuple(por_fecha[f][0] for f in sorted(por_fecha)),
            costos=tuple(por_fecha[f][1] for f in sorted(por_fecha)),
        )
        for sku, por_fecha in sorted(dias.items())
    }


def _capital(de_mas: float, costo: float | None) -> Dato:
    if de_mas == 0.0:
        return Dato(0.0, MEDIDO)
    return SIN_MEDIR if costo is None else Dato(de_mas * costo, MEDIDO)


def _costo_mantener(capital: Dato, tasa: float | None, dias: int) -> Dato:
    if capital.valor is None:
        return SIN_MEDIR
    if capital.valor == 0.0:
        return Dato(0.0, MEDIDO)
    return SIN_MEDIR if tasa is None else Dato(capital.valor * tasa * dias / DIAS_POR_ANIO, DECLARADO)


def _base(sku: str, r: date, fila: Any, desde: date) -> dict[str, object]:
    return {
        "fecha": r,
        "sku": sku,
        "documento": str(fila.documento),
        "estado_orden": str(fila.estado),
        "cantidad": float(fila.cantidad),
        "valor": _opcional(fila.valor),
        "desde": desde,
    }


def _no_medible(sku: str, r: date, fila: Any, desde: date, conteo: date | None, medicion: str) -> RevisionS4:
    return RevisionS4(
        **_base(sku, r, fila, desde),
        medicion=medicion,
        conteo=conteo,
        error_atribuido=None,
        de_mas=None,
        de_menos=None,
        cantidad_corregida=None,
        capital=SIN_MEDIR,
        costo_mantener=SIN_MEDIR,
    )


def _medida(tramo: _Tramo, r: date, fila: Any, e: float, de_mas: float, de_menos: float) -> RevisionS4:
    capital = _capital(de_mas, tramo.costo)
    return RevisionS4(
        **_base(tramo.sku, r, fila, tramo.desde),
        medicion=MEDIDA,
        conteo=tramo.conteo,
        error_atribuido=e,
        de_mas=de_mas,
        de_menos=de_menos,
        cantidad_corregida=float(fila.cantidad) - de_mas + de_menos,
        capital=capital,
        costo_mantener=_costo_mantener(capital, tramo.tasa, (tramo.conteo - r).days),
    )


def _atribuir(tramo: _Tramo, error: float, filas: list[tuple[date, Any]]) -> list[RevisionS4]:
    """Prorrateo del error del conteo y respuesta uno a uno, gastando el error una sola vez."""
    span = (tramo.conteo - tramo.desde).days
    e_previo, deuda, out = 0.0, 0.0, []
    for r, fila in filas:
        e = error * (r - tramo.desde).days / span
        incremento, e_previo = e - e_previo, e
        de_mas = de_menos = 0.0
        if error > 0:
            deuda += incremento
            de_mas = min(float(fila.cantidad), deuda)
            deuda -= de_mas
        elif error < 0:
            de_menos = max(0.0, -incremento)
        out.append(_medida(tramo, r, fila, e, de_mas, de_menos))
    return out


def _revisiones_de_un_sku(
    sku: str, filas: pd.DataFrame, ev: _Eventos, desde: date, tasa: float | None
) -> list[RevisionS4]:
    """Reparte las ordenes de un SKU entre sus tramos de conteo y las cruza en orden de fecha."""
    tramos: dict[int, list[tuple[date, Any]]] = {}
    for fila in filas.sort_values(["fecha", "documento"], kind="stable").itertuples(index=False):
        r = fila.fecha.date()
        tramos.setdefault(bisect.bisect_right(ev.fechas, r), []).append((r, fila))
    out: list[RevisionS4] = []
    for i in sorted(tramos):
        p = ev.fechas[i - 1] if i > 0 else desde
        if i == len(ev.fechas):
            out.extend(_no_medible(sku, r, fila, p, None, SIN_CONTEO_POSTERIOR) for r, fila in tramos[i])
        elif ev.errores[i] is None:
            out.extend(_no_medible(sku, r, fila, p, ev.fechas[i], CONTEO_INCOMPLETO) for r, fila in tramos[i])
        else:
            tramo = _Tramo(sku=sku, desde=p, conteo=ev.fechas[i], costo=ev.costos[i], tasa=tasa)
            out.extend(_atribuir(tramo, ev.errores[i], tramos[i]))
    return out


def _revisiones(
    decisiones: pd.DataFrame, eventos: dict[str, _Eventos], desde: date, tasa: float | None
) -> tuple[RevisionS4, ...]:
    out: list[RevisionS4] = []
    for sku, filas in decisiones.groupby("sku", sort=True):
        out.extend(_revisiones_de_un_sku(str(sku), filas, eventos.get(str(sku), _SIN_EVENTOS), desde, tasa))
    return tuple(out)


def _errores_en_ventana(eventos: dict[str, _Eventos], desde: date, hasta: date) -> list[float | None]:
    """El error de cada conteo cuyo tramo toca la ventana, incompletos incluidos (``None``)."""
    out: list[float | None] = []
    for ev in eventos.values():
        for j, (c, v) in enumerate(zip(ev.fechas, ev.errores, strict=True)):
            p = ev.fechas[j - 1] if j > 0 else desde
            if c > desde and p <= hasta:
                out.append(v)
    return out


def _grupo(clave: str, revisiones: Sequence[RevisionS4]) -> GrupoS4:
    medidas = [rv for rv in revisiones if rv.medicion == MEDIDA]
    return GrupoS4(
        clave=clave,
        revisiones=len(revisiones),
        medidas=len(medidas),
        de_mas=math.fsum(rv.de_mas for rv in medidas),
        de_menos=math.fsum(rv.de_menos for rv in medidas),
        sin_costo=sum(1 for rv in medidas if rv.capital.valor is None),
        capital=_sumar([rv.capital for rv in medidas]),
        costo_mantener=_sumar([rv.costo_mantener for rv in medidas]),
    )


def _agrupar(revisiones: Sequence[RevisionS4], clave: Callable[[RevisionS4], str]) -> tuple[GrupoS4, ...]:
    grupos: dict[str, list[RevisionS4]] = {}
    for rv in revisiones:
        grupos.setdefault(clave(rv), []).append(rv)
    return tuple(_grupo(k, grupos[k]) for k in sorted(grupos))


def _compras(decisiones: pd.DataFrame, declaradas: float | None) -> Dato:
    """El valor de lo que se compro en la ventana; nunca cantidad x costo del conteo."""
    if len(decisiones) and bool(decisiones["valor"].notna().all()):
        return Dato(math.fsum(decisiones["valor"]), MEDIDO)
    return SIN_MEDIR if declaradas is None else Dato(float(declaradas), DECLARADO)


def _cociente(numerador: Dato, denominador: Dato) -> Dato:
    if numerador.valor is None or denominador.valor is None or denominador.valor <= 0:
        return SIN_MEDIR
    return Dato(numerador.valor / denominador.valor, _mas_debil(numerador.chip, denominador.chip))


def _monto_medido(revisiones: Sequence[RevisionS4]) -> Dato:
    medidos = [rv.capital.valor for rv in revisiones if rv.medicion == MEDIDA and rv.capital.valor is not None]
    return Dato(math.fsum(medidos), MEDIDO) if medidos else SIN_MEDIR


def _cubiertas(revisiones: Sequence[RevisionS4], compras: Dato) -> Dato:
    if compras.chip != MEDIDO:
        return SIN_MEDIR
    return Dato(math.fsum(rv.valor for rv in revisiones if rv.medicion == MEDIDA), MEDIDO)


def _perdidas(conteos: LecturaConteos, ordenes: Lectura) -> list[str]:
    """Filas descartadas que pueden mover cualquier numero: impiden tanto "pasa" como "no pasa".

    Una orden descartada puede ser una compra (denominador corto, porcentaje inflado); una fila
    de conteo sin sku o fecha puede completar cualquier dia que si se neteo.
    """
    motivos = []
    if conteos.sin_clave:
        motivos.append(f"{conteos.sin_clave} filas de conteo sin sku o fecha legible: no se sabe que conteo completan")
    if ordenes.invalidas:
        motivos.append(f"{ordenes.invalidas} filas de ordenes invalidas: pueden faltar decisiones y compras")
    return motivos


def _bloqueos(total: GrupoS4, errores: Sequence[float | None], cobertura: Dato, cobertura_minima: float) -> list[str]:
    """Lo que impide afirmar "no pasa": partes sin valorizar o una cobertura que no alcanza."""
    motivos = []
    fantasmas = sum(1 for v in errores if v is not None and v < 0)
    incompletos = sum(1 for v in errores if v is None)
    if total.sin_costo:
        motivos.append(f"{total.sin_costo} revisiones con unidades de mas y sin costo unitario")
    if fantasmas:
        motivos.append(f"{fantasmas} conteos con stock fantasma: el quiebre no se valoriza en v1")
    if incompletos:
        motivos.append(f"{incompletos} conteos incompletos: perdieron filas y su diferencia no se puede netear")
    if cobertura.valor is None:
        motivos.append("sin valor por linea no se mide la cobertura")
    elif cobertura.valor < cobertura_minima:
        motivos.append(f"cobertura {cobertura.valor:.0%} menor al minimo de {cobertura_minima:.0%}")
    return motivos


def _veredicto(
    compras: Dato, pct_medido: Dato, pct_cubiertas: Dato, perdidas: list[str], bloqueos: list[str], umbral: float
) -> tuple[str, tuple[str, ...]]:
    previos = list(perdidas)
    if compras.valor is None:
        previos.insert(0, "sin compras de la ventana: no hay ordenes con valor ni total declarado")
    elif compras.valor <= 0:
        previos.insert(0, "las compras de la ventana suman cero")
    if previos:
        return NO_SE_PUEDE_MEDIR, tuple(previos)
    if pct_medido.valor is not None and pct_medido.valor >= umbral:
        return PASA, ()
    if bloqueos:
        return NO_SE_PUEDE_MEDIR, tuple(bloqueos)
    if pct_cubiertas.valor is None:
        return NO_SE_PUEDE_MEDIR, ("no hay monto medido sobre lo cubierto",)
    if pct_cubiertas.valor < umbral:
        return NO_PASA, ()
    return NO_SE_PUEDE_MEDIR, ("lo medido no llega al umbral y la estimacion sobre lo cubierto lo supera",)


def medir_monto_en_juego(
    conteos: pd.DataFrame,
    ordenes: pd.DataFrame,
    *,
    inicio: object,
    fin: object,
    tasa_mantener_anual: float | None = None,
    compras_declaradas: float | None = None,
    estados_decision: Sequence[str] = ESTADOS_DECISION,
    umbral: float = UMBRAL_S4,
    cobertura_minima: float = COBERTURA_MINIMA,
) -> MontoEnJuego:
    """S4 sobre los archivos de conteos y de ordenes del contrato Nivel 0, en la ventana dada.

    La regla del pre-registro pide 12 meses; la ventana es un parametro para que el corte sea
    explicito, y las compras se cuentan en la misma ventana que las revisiones. La tasa de
    mantener y el total de compras son DECLARADOS por la empresa: sin ellos, lo que dependa de
    ellos queda ``no_medido``. El total declarado solo se usa si alguna orden no trae valor.
    """
    desde, hasta = _ventana(inicio, fin)
    estados = _estados(estados_decision)
    _validar(tasa_mantener_anual, compras_declaradas, umbral, cobertura_minima)
    leidos_c, lectura_c = leer_conteos(conteos)
    leidos_o, lectura_o = leer_ordenes(ordenes)
    eventos = _eventos(leidos_c, lectura_c.claves_incompletas)
    en_ventana = leidos_o["estado"].isin(estados) & leidos_o["fecha"].between(desde, hasta)
    decisiones = leidos_o[en_ventana.fillna(False).astype(bool)]
    revisiones = _revisiones(decisiones, eventos, desde.date(), tasa_mantener_anual)
    compras = _compras(decisiones, compras_declaradas)
    cubiertas = _cubiertas(revisiones, compras)
    cobertura = _cociente(cubiertas, compras)
    monto_medido = _monto_medido(revisiones)
    total = _grupo("total", revisiones)
    errores = _errores_en_ventana(eventos, desde.date(), hasta.date())
    pct_medido, pct_cubiertas = _cociente(monto_medido, compras), _cociente(monto_medido, cubiertas)
    veredicto, motivos = _veredicto(
        compras,
        pct_medido,
        pct_cubiertas,
        _perdidas(lectura_c, lectura_o),
        _bloqueos(total, errores, cobertura, cobertura_minima),
        umbral,
    )
    return MontoEnJuego(
        inicio=desde.date(),
        fin=hasta.date(),
        revisiones=revisiones,
        por_sku=_agrupar(revisiones, lambda rv: rv.sku),
        por_periodo=_agrupar(revisiones, lambda rv: rv.fecha.strftime("%Y-%m")),
        compras=compras,
        compras_cubiertas=cubiertas,
        cobertura=cobertura,
        monto_medido=monto_medido,
        monto=total.capital,
        pct_medido=pct_medido,
        pct_cubiertas=pct_cubiertas,
        costo_mantener=total.costo_mantener,
        de_mas=total.de_mas,
        de_menos=total.de_menos,
        sin_costo=total.sin_costo,
        sin_conteo_posterior=sum(1 for rv in revisiones if rv.medicion == SIN_CONTEO_POSTERIOR),
        eventos_fantasma=sum(1 for v in errores if v is not None and v < 0),
        conteos_incompletos=sum(1 for v in errores if v is None),
        veredicto=veredicto,
        motivos=motivos,
        umbral=umbral,
        cobertura_minima=cobertura_minima,
        lectura_conteos=lectura_c,
        lectura_ordenes=lectura_o,
    )
