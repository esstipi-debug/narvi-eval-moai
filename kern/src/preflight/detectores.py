"""Los seis detectores del Pre-Flight. Cada uno devuelve un ``Hallazgo``, tambien cuando da cero.

Una entrada ``None`` es un archivo que no llego: la clase sale ``no_evaluado`` con lo que falta,
nunca "0 hallazgos". Los conteos y las sumas son ``medido``; un plazo declarado es ``declarado``;
el efecto en plata que estos datos no alcanzan a medir sale ``no_medido``. Las sumas van con
``math.fsum`` para que el orden de las filas no mueva ni un centavo (P5 y P8 de
``tests/test_preflight_propiedades.py``).
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from src.diag_institucional.monto_en_juego import DECLARADO, MEDIDO, SIN_MEDIR, Dato
from src.excel_twin import fmt_number
from src.planilla_mirror import STATE_ALERT, STATE_NOTE, STATE_OK
from src.preflight.contrafactual import costo_valido
from src.preflight.hallazgos import (
    CODIGOS,
    DIAS,
    DINERO,
    FILAS,
    FRACCION,
    LINEAS,
    MAX_MUESTRAS,
    N1,
    N2,
    N3,
    N4,
    N5,
    N6A,
    N6B,
    NOMBRES,
    PROVEEDORES,
    UNIDADES,
    Hallazgo,
    LineaPar,
    MedidaDeMas,
    Metrica,
    no_evaluado,
    plegar_codigo,
)

#: Desde aca, tantas recepciones "antes de su orden" no son errores sueltos: es una columna de
#: fechas leida con el dia y el mes al reves.
FRACCION_DIA_MES = 0.20
#: Lo que pide un proveedor para tener plazo "propio": un plazo repetido en dos no dice nada.
MIN_PROVEEDORES_REPETIDO = 3
_VACIOS = frozenset({"", "nan", "none", "nat", "null", "<na>"})


@dataclass(frozen=True)
class PlazoDeclarado:
    """Un plazo que el archivo DECLARA: por SKU (maestro) o por proveedor (recepciones).

    ``dias`` es ``None`` si la celda vino vacia; un texto que no es numero llega como ``nan`` y
    es imposible, no vacio.
    """

    clave: str
    dias: float | None
    origen: str
    proveedor: str | None = None


@dataclass(frozen=True)
class BrechaPlazo:
    """Lo que dicen las recepciones del plazo declarado, ya medido por ``score_supplier`` y
    ``run_gap_value`` en ``webapp/preflight.py``."""

    evaluados: int
    con_brecha: int
    muestras: tuple[str, ...]
    caja_liberable: Dato
    exposicion: Dato
    motivos: tuple[str, ...] = ()


def _cuenta(n: int) -> Dato:
    return Dato(float(n), MEDIDO)


def _dias(valor: float) -> Dato:
    return Dato(round(valor, 6), MEDIDO)


def _plata(montos: Sequence[float], faltan: bool) -> tuple[Dato, Dato]:
    """Parcial (lo valorizado) y completo (sin medir si falto algun costo)."""
    parcial = Dato(math.fsum(montos), MEDIDO)
    return parcial, (SIN_MEDIR if faltan else parcial)


def _valorizar(cantidades: Sequence[tuple[float, float | None]]) -> tuple[Dato, Dato]:
    """``(cantidad, costo)`` -> parcial y completo. Una cantidad 0 no necesita costo."""
    montos = [q * c for q, c in ((q, costo_valido(c)) for q, c in cantidades) if c is not None]
    faltan = any(q > 0 and costo_valido(c) is None for q, c in cantidades)
    return _plata(montos, faltan)


def _pct(fraccion: float) -> str:
    return f"{fraccion * 100:.0f} %"


def _pide(par: LineaPar) -> bool:
    return par.pedido_tal_cual is not None and par.pedido_tal_cual > 0


# -- N1 stock negativo -----------------------------------------------------------------------


def _detalle_n1(conteo: int, medida: MedidaDeMas, compensados: int) -> str:
    if not conteo:
        return "Ningún código con stock negativo."
    texto = (f"{conteo} código(s) con stock negativo. El estante no baja de cero, así que una política que lee "
             f"ese stock pide de más: {fmt_number(medida.unidades.valor)} unidades.")
    if compensados:
        texto += f" En {compensados}, el stock en camino lo compensa: sin efecto en el pedido de hoy."
    if medida.sin_senal:
        texto += f" {medida.sin_senal} sin señal de planificación: su efecto no se mide."
    return texto


def stock_negativo(pares: Sequence[LineaPar], medida: MedidaDeMas) -> Hallazgo:
    """N1. Los codigos con stock negativo y lo que la politica pide de mas por ellos."""
    negativos = [p for p in pares if p.stock < 0]
    compensados = sum(1 for ln in medida.lineas if ln.de_mas == 0)
    sin_linea = sorted((p.sku for p in negativos if p.pedido_tal_cual is None), key=plegar_codigo)
    metricas = (
        Metrica("unidades_de_mas", "Unidades pedidas de más", medida.unidades, UNIDADES),
        Metrica("capital_parcial", "Capital pedido de más, lo valorizado", medida.capital_parcial, DINERO),
        Metrica("capital_completo", "Capital pedido de más, completo", medida.capital_completo, DINERO),
        Metrica("sin_efecto_hoy", "Compensados por stock en camino", _cuenta(compensados), CODIGOS),
        Metrica("sin_senal", "Sin señal de planificación", _cuenta(medida.sin_senal), CODIGOS),
    )
    return Hallazgo(
        clase=N1, nombre=NOMBRES[N1], evaluado=True, estado=STATE_ALERT if negativos else STATE_OK,
        conteo=len(negativos), total=len(pares), detalle=_detalle_n1(len(negativos), medida, compensados),
        metricas=metricas, muestras=tuple([ln.sku for ln in medida.lineas] + sin_linea)[:MAX_MUESTRAS],
    )


# -- N2 costo faltante -----------------------------------------------------------------------


def costo_faltante(pares: Sequence[LineaPar]) -> Hallazgo:
    """N2. Las lineas con pedido sin costo valido: el valor del plan pasa a ser una cota inferior."""
    con_pedido = [p for p in pares if _pide(p)]
    sin_costo = [p for p in con_pedido if costo_valido(p.costo) is None]
    parcial, completo = _valorizar([(p.pedido_tal_cual, p.costo) for p in con_pedido])
    if sin_costo:
        detalle = (f"{len(sin_costo)} línea(s) con pedido sin costo, o con costo en cero: el valor del plan es "
                   "una cota inferior y no alcanza para decir que queda bajo un umbral.")
    elif con_pedido:
        detalle = "Todas las líneas con pedido tienen costo."
    else:
        detalle = "Ninguna línea pide: no hay valor que revisar."
    metricas = (
        Metrica("lineas_sin_costo", "Líneas con pedido sin costo", _cuenta(len(sin_costo)), LINEAS),
        Metrica("unidades_sin_valorizar", "Unidades sin valorizar",
                Dato(math.fsum(p.pedido_tal_cual for p in sin_costo), MEDIDO), UNIDADES),
        Metrica("valor_plan_parcial", "Valor del plan, lo valorizado", parcial, DINERO),
        Metrica("valor_plan_completo", "Valor del plan, completo", completo, DINERO),
    )
    return Hallazgo(
        clase=N2, nombre=NOMBRES[N2], evaluado=True, estado=STATE_NOTE if sin_costo else STATE_OK,
        conteo=len(sin_costo), total=len(con_pedido), detalle=detalle, metricas=metricas,
        muestras=tuple(sorted((p.sku for p in sin_costo), key=plegar_codigo))[:MAX_MUESTRAS],
    )


# -- N3 codigos huerfanos --------------------------------------------------------------------


def _vacio(codigo: object) -> bool:
    if codigo is None or (isinstance(codigo, float) and math.isnan(codigo)):
        return True
    return plegar_codigo(codigo) in _VACIOS


def _por_clave(codigos: Sequence[object]) -> dict[str, str]:
    """Clave plegada -> una etiqueta del archivo (la menor, para que el orden de las filas no importe)."""
    etiquetas: dict[str, str] = {}
    for codigo in codigos:
        if _vacio(codigo):
            continue
        clave, etiqueta = plegar_codigo(codigo), str(codigo).strip()
        if clave not in etiquetas or etiqueta < etiquetas[clave]:
            etiquetas[clave] = etiqueta
    return etiquetas


def particion_de_codigos(stock: Sequence[object], maestro: Sequence[object]
                         ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Coinciden, solo en el stock y solo en el maestro, por clave plegada y en su orden.

    Un codigo vacio no esta en ningun lado: es una fila sin codigo, no un huerfano.
    """
    en_stock, en_maestro = _por_clave(stock), _por_clave(maestro)
    coinciden = tuple(en_stock[k] for k in sorted(en_stock.keys() & en_maestro.keys()))
    solo_stock = tuple(en_stock[k] for k in sorted(en_stock.keys() - en_maestro.keys()))
    solo_maestro = tuple(en_maestro[k] for k in sorted(en_maestro.keys() - en_stock.keys()))
    return coinciden, solo_stock, solo_maestro


def _solo_ceros(solo_stock: Sequence[str], solo_maestro: Sequence[str]) -> bool:
    """Algun huerfano de un lado es el del otro con los ceros a la izquierda perdidos."""
    sin_ceros = {plegar_codigo(c).lstrip("0") for c in solo_maestro} - {""}
    return any(plegar_codigo(c).lstrip("0") in sin_ceros for c in solo_stock)


def huerfanos(pares: Sequence[LineaPar], codigos_maestro: Sequence[object] | None) -> Hallazgo:
    """N3. Codigos del stock sin ficha en el maestro, y del maestro que el stock no trae."""
    if codigos_maestro is None:
        return no_evaluado(N3, "Falta el maestro de productos: sin él no se sabe qué códigos no tienen ficha.")
    coinciden, solo_stock, solo_maestro = particion_de_codigos([p.sku for p in pares], codigos_maestro)
    claves = {plegar_codigo(c) for c in solo_stock}
    expuestos = [p for p in pares if plegar_codigo(p.sku) in claves and _pide(p)]
    parcial, completo = _valorizar([(p.pedido_tal_cual, p.costo) for p in expuestos])
    conteo = len(solo_stock) + len(solo_maestro)
    if conteo:
        detalle = (f"{len(solo_stock)} código(s) del stock sin ficha en el maestro, y {len(solo_maestro)} del "
                   "maestro que el stock no trae: una política que lee este stock nunca los repone. "
                   f"Sobre los primeros se piden {fmt_number(math.fsum(p.pedido_tal_cual for p in expuestos))} "
                   "unidades: exposición, no error medido.")
        if _solo_ceros(solo_stock, solo_maestro):
            detalle += (" Algunos difieren solo en ceros a la izquierda: si un archivo guarda el código como "
                        "número, los ceros se pierden (control «Códigos guardados como número» del espejo).")
    else:
        detalle = "Todos los códigos del stock tienen ficha en el maestro, y todos los del maestro están en el stock."
    metricas = (
        Metrica("solo_en_stock", "Códigos del stock sin ficha", _cuenta(len(solo_stock)), CODIGOS),
        Metrica("solo_en_maestro", "Códigos del maestro que el stock no trae", _cuenta(len(solo_maestro)), CODIGOS),
        Metrica("unidades_expuestas", "Unidades pedidas sobre códigos sin ficha",
                Dato(math.fsum(p.pedido_tal_cual for p in expuestos), MEDIDO), UNIDADES),
        Metrica("capital_expuesto_parcial", "Capital expuesto, lo valorizado", parcial, DINERO),
        Metrica("capital_expuesto_completo", "Capital expuesto, completo", completo, DINERO),
        Metrica("error", "Error en el pedido", SIN_MEDIR, DINERO),
    )
    muestras = tuple(f"stock: {c}" for c in solo_stock) + tuple(f"maestro: {c}" for c in solo_maestro)
    return Hallazgo(
        clase=N3, nombre=NOMBRES[N3], evaluado=True, estado=STATE_NOTE if conteo else STATE_OK,
        conteo=conteo, total=len(coinciden) + conteo, detalle=detalle, metricas=metricas,
        muestras=muestras[:MAX_MUESTRAS],
    )


# -- N4 fechas invertidas --------------------------------------------------------------------


def _detalle_n4(n: int, invertidas: int, cero: int, con: float, sin: float | None) -> str:
    fraccion = invertidas / n
    if fraccion > FRACCION_DIA_MES:
        texto = (f"{invertidas} de {n} recepciones ({_pct(fraccion)}) llegan antes de su orden: son demasiadas "
                 "para ser errores sueltos. Lo más probable es que el día y el mes se hayan leído al revés; "
                 "conviene revisar el formato de las fechas antes de usar este plazo.")
    elif invertidas:
        texto = (f"{invertidas} de {n} recepciones llegan antes de su orden. Con ellas el plazo observado promedia "
                 f"{fmt_number(con)} días; sin ellas, {fmt_number(sin)} días.")
    else:
        texto = "Ninguna recepción llega antes de su orden."
    if cero:
        texto += (f" {cero} recepción(es) el mismo día de la orden: plazo cero observado. No es una fecha "
                  "invertida, pero conviene revisarla.")
    return texto


def fechas_invertidas(fechas: Sequence[tuple[date, date]] | None) -> Hallazgo:
    """N4. Recepciones anteriores a su orden, y cuanto corren el plazo observado."""
    if fechas is None:
        return no_evaluado(N4, "Faltan las recepciones (fecha de orden y de recepción): sin ellas no se revisan.")
    dias = [(recepcion - orden).days for orden, recepcion in fechas]
    if not dias:
        return Hallazgo(clase=N4, nombre=NOMBRES[N4], evaluado=True, estado=STATE_OK, conteo=0, total=0,
                        detalle="Las recepciones no traen filas con las dos fechas.")
    invertidas = [d for d in dias if d < 0]
    validos = [d for d in dias if d >= 0]
    cero = sum(1 for d in dias if d == 0)
    con = math.fsum(dias) / len(dias)
    sin = math.fsum(validos) / len(validos) if validos else None
    fraccion = len(invertidas) / len(dias)
    estado = STATE_ALERT if fraccion > FRACCION_DIA_MES else STATE_NOTE if invertidas else STATE_OK
    metricas = (
        Metrica("filas_invertidas", "Recepciones antes de su orden", _cuenta(len(invertidas)), FILAS),
        Metrica("fraccion", "Fracción de las recepciones", Dato(round(fraccion, 6), MEDIDO), FRACCION),
        Metrica("plazo_medio_con", "Plazo observado con ellas", _dias(con), DIAS),
        Metrica("plazo_medio_sin", "Plazo observado sin ellas", SIN_MEDIR if sin is None else _dias(sin), DIAS),
        Metrica("sesgo_dias", "Cuánto corren el plazo", SIN_MEDIR if sin is None else _dias(sin - con), DIAS),
        Metrica("plazo_cero", "Recepciones el mismo día de la orden", _cuenta(cero), FILAS),
        Metrica("efecto_en_plata", "Efecto en plata", SIN_MEDIR, DINERO),
    )
    return Hallazgo(clase=N4, nombre=NOMBRES[N4], evaluado=True, estado=estado, conteo=len(invertidas),
                    total=len(dias), detalle=_detalle_n4(len(dias), len(invertidas), cero, con, sin),
                    metricas=metricas)


# -- N5 plazos imposibles --------------------------------------------------------------------


def _imposible(dias: float, techo: float) -> bool:
    return not math.isfinite(dias) or dias <= 0 or dias > techo


def _texto_plazo(plazo: PlazoDeclarado) -> str:
    valor = "no numérico" if not math.isfinite(plazo.dias) else f"{fmt_number(plazo.dias)} días"
    return f"{plazo.origen}: {plazo.clave} = {valor}"


def plazos_imposibles(plazos: Sequence[PlazoDeclarado] | None, pares: Sequence[LineaPar],
                      techo: float) -> Hallazgo:
    """N5. Plazos declarados en cero o negativos, no numericos o sobre el techo."""
    if plazos is None:
        return no_evaluado(N5, "Ningún archivo trae plazo declarado (maestro o recepciones).")
    con_valor = [p for p in plazos if p.dias is not None]
    if not con_valor:
        return no_evaluado(N5, "Los plazos declarados vienen vacíos: no hay qué revisar.")
    malos = [p for p in con_valor if _imposible(p.dias, techo)]
    claves = {plegar_codigo(p.clave) for p in malos if p.origen == "maestro"}
    if pares:
        parcial, completo = _valorizar([(max(p.stock, 0.0), p.costo) for p in pares if plegar_codigo(p.sku) in claves])
    else:
        parcial = completo = SIN_MEDIR
    if malos:
        detalle = (f"{len(malos)} de {len(con_valor)} plazos declarados son imposibles: cero o negativos, no "
                   f"numéricos o de más de {fmt_number(techo)} días. Una política que dimensiona con ese plazo usa "
                   "un dato que no existe; su efecto en el pedido no se mide.")
    else:
        detalle = f"Los {len(con_valor)} plazos declarados son mayores que cero y no pasan de {fmt_number(techo)} días."
    metricas = (
        Metrica("plazos_imposibles", "Plazos imposibles", _cuenta(len(malos)), FILAS),
        Metrica("stock_encima_parcial", "Stock valorizado sobre esos SKU, lo valorizado", parcial, DINERO),
        Metrica("stock_encima_completo", "Stock valorizado sobre esos SKU, completo", completo, DINERO),
        Metrica("error", "Error en el pedido", SIN_MEDIR, DINERO),
    )
    return Hallazgo(
        clase=N5, nombre=NOMBRES[N5], evaluado=True, estado=STATE_ALERT if malos else STATE_OK,
        conteo=len(malos), total=len(con_valor), detalle=detalle, metricas=metricas,
        muestras=tuple(sorted(_texto_plazo(p) for p in malos))[:MAX_MUESTRAS],
    )


# -- N6a plazo repetido ----------------------------------------------------------------------


def _modal(valores: Sequence[float]) -> float:
    """El valor que mas se repite; con empate, el menor (para que el orden no decida)."""
    return min(Counter(valores).items(), key=lambda kv: (-kv[1], kv[0]))[0]


def plazo_repetido(plazos: Sequence[PlazoDeclarado] | None, umbral: float) -> Hallazgo:
    """N6a. Casi todos los proveedores declaran el mismo plazo: sospecha de plazo copiado, no medicion."""
    if plazos is None:
        return no_evaluado(N6A, "Ningún archivo trae plazo declarado por proveedor.")
    por_proveedor: dict[str, list[float]] = {}
    for plazo in plazos:
        if plazo.proveedor and plazo.dias is not None and math.isfinite(plazo.dias) and plazo.dias > 0:
            por_proveedor.setdefault(str(plazo.proveedor).strip(), []).append(plazo.dias)
    modales = {prov: _modal(valores) for prov, valores in por_proveedor.items()}
    n = len(modales)
    if n < MIN_PROVEEDORES_REPETIDO:
        return no_evaluado(N6A, f"Hay {n} proveedor(es) con plazo declarado: hacen falta "
                                f"{MIN_PROVEEDORES_REPETIDO} para decir que el plazo está copiado.")
    repetido = _modal(list(modales.values()))
    con_el = sorted(prov for prov, valor in modales.items() if valor == repetido)
    fraccion = len(con_el) / n
    metricas = (
        Metrica("proveedores_con_el_mismo_plazo", "Proveedores con el mismo plazo", _cuenta(len(con_el)), PROVEEDORES),
        Metrica("plazo_repetido", "Plazo repetido", Dato(repetido, DECLARADO), DIAS),
        Metrica("fraccion", "Fracción de los proveedores", Dato(round(fraccion, 6), MEDIDO), FRACCION),
    )
    if fraccion < umbral:
        return Hallazgo(clase=N6A, nombre=NOMBRES[N6A], evaluado=True, estado=STATE_OK, conteo=0, total=n,
                        detalle="El plazo declarado varía entre proveedores.", metricas=metricas)
    detalle = (f"{len(con_el)} de {n} proveedores ({_pct(fraccion)}) declaran el mismo plazo, "
               f"{fmt_number(repetido)} días. Puede ser legítimo; también es la forma que deja un plazo copiado "
               "de una plantilla y nunca medido. Con recepciones, N6b lo compara con lo observado.")
    return Hallazgo(clase=N6A, nombre=NOMBRES[N6A], evaluado=True, estado=STATE_NOTE, conteo=len(con_el),
                    total=n, detalle=detalle, metricas=metricas, muestras=tuple(con_el)[:MAX_MUESTRAS])


# -- N6b plazo declarado contra observado ----------------------------------------------------


def _positivo(dato: Dato) -> bool:
    return dato.valor is not None and dato.valor > 0


def brecha_de_plazo(brecha: BrechaPlazo | None) -> Hallazgo:
    """N6b. Proveedores cuyo plazo observado se aleja 10 % o mas del declarado, y su efecto."""
    if brecha is None:
        return no_evaluado(N6B, "Faltan recepciones con plazo declarado: sin ellas no se compara lo declarado "
                                "con lo observado.")
    if brecha.evaluados == 0:
        return no_evaluado(N6B, " ".join(("Ningún proveedor tiene plazo declarado y observado para comparar.",
                                          *brecha.motivos)))
    if brecha.con_brecha:
        detalle = (f"{brecha.con_brecha} de {brecha.evaluados} proveedores entregan con un plazo que se aleja "
                   "10 % o más del declarado.")
    else:
        detalle = f"Ningún proveedor se aleja 10 % o más de su plazo declarado ({brecha.evaluados} evaluados)."
    if _positivo(brecha.caja_liberable) or _positivo(brecha.exposicion):
        libera = fmt_number(brecha.caja_liberable.valor) if brecha.caja_liberable.valor is not None else "no medido"
        falta = fmt_number(brecha.exposicion.valor) if brecha.exposicion.valor is not None else "no medido"
        detalle += f" Con la demanda, el buffer cambia: libera {libera} y falta {falta}."
    if brecha.motivos:
        detalle += " Su efecto en plata no se mide del todo: " + "; ".join(brecha.motivos) + "."
    encontro = brecha.con_brecha or _positivo(brecha.caja_liberable) or _positivo(brecha.exposicion)
    metricas = (
        Metrica("proveedores_con_brecha", "Proveedores con brecha", _cuenta(brecha.con_brecha), PROVEEDORES),
        Metrica("caja_liberable", "Caja liberable", brecha.caja_liberable, DINERO),
        Metrica("exposicion", "Exposición (buffer que falta)", brecha.exposicion, DINERO),
    )
    return Hallazgo(clase=N6B, nombre=NOMBRES[N6B], evaluado=True, estado=STATE_NOTE if encontro else STATE_OK,
                    conteo=brecha.con_brecha, total=brecha.evaluados, detalle=detalle, metricas=metricas,
                    muestras=tuple(brecha.muestras)[:MAX_MUESTRAS])
