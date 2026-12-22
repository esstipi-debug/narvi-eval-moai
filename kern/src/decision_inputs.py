"""Los insumos de la tarjeta de compra (``src/decision_support.py::aprobar_compra``), desde la planilla.

Hoy, para ver esa tarjeta, el comprador abre ``/decisiones`` y tipea a mano cuatro cifras que
ya estan en la planilla que subio al cockpit. Aca se derivan de la planilla las que se pueden
medir, y se dice cual falta tipear (plan ``specs/004-preflight``, Tarea 6). Las cuentas viven en
el motor: la capa web solo las pasa (``webapp/vistas.py``).

Cada campo dice de donde sale: ``planilla`` (chip ``medido``), ``persona`` (``declarado`` cuando
lo tipea) u ``omision`` (el valor por omision de la tarjeta, leido de su firma). Un valor que no
se puede medir entero -- una linea con pedido sin costo -- no se prellena con una cuenta a
medias: pasa a tipearse y la nota dice cuanto suma lo valorizado.

Formulas (para validar con supply chain):

* ``monto_compra`` = suma de cantidad a pedir x costo, de las lineas con pedido;
* ``inventario_actual_valor`` = suma de stock x costo, de todas las filas;
* ``cogs_anual`` = suma de demanda por periodo x costo x periodos por ano (con columna de
  demanda; los periodos por ano los declara la persona). En modo punto de reorden se tipea.
"""

from __future__ import annotations

import inspect
import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from src.decision_support import aprobar_compra
from src.diag_institucional.monto_en_juego import DECLARADO, MEDIDO, NO_MEDIDO
from src.excel_twin import fmt_number
from src.preflight import costo_valido

OMISION = "omision"
ORIGEN_PLANILLA, ORIGEN_PERSONA, ORIGEN_OMISION = "planilla", "persona", "omision"
DEMAND_COVER = "demand-cover"
MAX_PERIODOS_POR_ANIO = 366.0
#: Lo que la tarjeta acepta. ``periodos_por_anio`` no es suyo: es el puente al COGS.
CAMPOS_TARJETA = tuple(inspect.signature(aprobar_compra).parameters)
#: Los valores por omision de la tarjeta, leidos de su firma para que no haya dos fuentes.
POR_OMISION = {nombre: float(p.default) for nombre, p in inspect.signature(aprobar_compra).parameters.items()
               if nombre in ("dio_objetivo_max", "dso_dias", "dpo_dias")}
_ETIQUETAS = {
    "monto_compra": "Monto de la compra",
    "inventario_actual_valor": "Valor del inventario actual",
    "ventas_anual": "Ventas del año",
    "periodos_por_anio": "Períodos de demanda por año",
    "cogs_anual": "Costo de lo vendido en el año (COGS)",
    "dio_objetivo_max": "DIO objetivo máximo",
    "dso_dias": "Días de cobro (DSO)",
    "dpo_dias": "Días de pago (DPO)",
    "lead_time_dias": "Plazo de reposición en días (opcional)",
}


@dataclass(frozen=True)
class Insumo:
    """Un campo de la tarjeta: su valor (o ``None``), su chip, de donde sale y por que."""

    campo: str
    etiqueta: str
    valor: float | None
    chip: str
    origen: str
    nota: str = ""


@dataclass(frozen=True)
class InsumosCompra:
    campos: tuple[Insumo, ...]
    a_tipear: tuple[str, ...]
    bloqueos: tuple[str, ...]

    @property
    def listo(self) -> bool:
        """Todo lo que la tarjeta necesita tiene valor y nada la bloquea."""
        return not self.bloqueos and not self.a_tipear

    def valores(self) -> dict[str, float]:
        """Los argumentos de ``aprobar_compra``: solo sus campos y solo los que tienen valor."""
        return {c.campo: c.valor for c in self.campos if c.valor is not None and c.campo in CAMPOS_TARJETA}


def _tipeado(campo: str, valor: float | None, tope: float | None = None) -> float | None:
    if valor is None:
        return None
    if isinstance(valor, bool) or not isinstance(valor, (int, float)) or not math.isfinite(valor) or valor <= 0:
        raise ValueError(f"{campo} tiene que ser un número mayor que cero, y vale {valor!r}")
    if tope is not None and valor > tope:
        raise ValueError(f"{campo} no puede pasar de {fmt_number(tope)}, y vale {fmt_number(valor)}")
    return float(valor)


def _de_la_persona(campo: str, valor: float | None, falta: str) -> Insumo:
    if valor is not None:
        return Insumo(campo, _ETIQUETAS[campo], valor, DECLARADO, ORIGEN_PERSONA, "lo tipeó la persona")
    return Insumo(campo, _ETIQUETAS[campo], None, NO_MEDIDO, ORIGEN_PERSONA, falta)


def _suma(pares: Sequence[tuple[float, float | None]]) -> tuple[float, int]:
    """Suma de cantidad x costo valido, y cuantas cantidades positivas quedaron sin costo."""
    total = math.fsum(q * c for q, c in pares if c is not None)
    return total, sum(1 for q, c in pares if c is None and q > 0)


def _monto(lineas: Sequence[Any], costo: dict[str, float | None], tipeado: float | None) -> Insumo:
    if tipeado is not None:
        return _de_la_persona("monto_compra", tipeado, "")
    con_pedido = [ln for ln in lineas if ln.restock_qty > 0]
    total, sin_costo = _suma([(ln.restock_qty, costo.get(ln.sku)) for ln in con_pedido])
    if sin_costo:
        return _de_la_persona("monto_compra", None, f"Falta el costo de {sin_costo} línea(s) con pedido; lo "
                                                    f"valorizado suma {fmt_number(round(total, 2))}.")
    return Insumo("monto_compra", _ETIQUETAS["monto_compra"], total, MEDIDO, ORIGEN_PLANILLA,
                  f"Cantidad a pedir por costo, de las {len(con_pedido)} líneas con pedido.")


def _inventario(filas: Sequence[Any], costo: dict[str, float | None], tipeado: float | None) -> Insumo:
    if tipeado is not None:
        return _de_la_persona("inventario_actual_valor", tipeado, "")
    if any(f.on_hand < 0 for f in filas):
        return Insumo("inventario_actual_valor", _ETIQUETAS["inventario_actual_valor"], None, NO_MEDIDO,
                      ORIGEN_PLANILLA, "Hay stock negativo: el valor del inventario no se toma de esta planilla.")
    total, sin_costo = _suma([(f.on_hand, costo.get(f.sku)) for f in filas])
    if sin_costo:
        return _de_la_persona("inventario_actual_valor", None,
                              f"Falta el costo de {sin_costo} código(s) con stock; lo valorizado suma "
                              f"{fmt_number(round(total, 2))}.")
    return Insumo("inventario_actual_valor", _ETIQUETAS["inventario_actual_valor"], total, MEDIDO,
                  ORIGEN_PLANILLA, f"Stock por costo, de los {len(filas)} códigos.")


def _cogs(filas: Sequence[Any], costo: dict[str, float | None], modo: str, periodos: float | None,
          tipeado: float | None) -> list[Insumo]:
    if modo != DEMAND_COVER:
        return [_de_la_persona("cogs_anual", tipeado, "La planilla no trae demanda: el costo de lo vendido en el "
                                                      "año se tipea.")]
    insumo_periodos = _de_la_persona("periodos_por_anio", periodos,
                                     "Cuántos períodos de demanda tiene un año: 52 si es semanal, 12 si es mensual.")
    if tipeado is not None:
        return [insumo_periodos, _de_la_persona("cogs_anual", tipeado, "")]
    if periodos is None:
        return [insumo_periodos, Insumo("cogs_anual", _ETIQUETAS["cogs_anual"], None, NO_MEDIDO, ORIGEN_PLANILLA,
                                        "Sale de la demanda de la planilla cuando se declaran los períodos por año.")]
    por_periodo, sin_costo = _suma([(f.demand_per_period, costo.get(f.sku)) for f in filas
                                    if f.demand_per_period is not None])
    if sin_costo:
        return [insumo_periodos, _de_la_persona("cogs_anual", None,
                                                f"Falta el costo de {sin_costo} código(s) con demanda.")]
    return [insumo_periodos, Insumo("cogs_anual", _ETIQUETAS["cogs_anual"], por_periodo * periodos, DECLARADO,
                                    ORIGEN_PLANILLA, f"Demanda por costo de la planilla, por {fmt_number(periodos)} "
                                                     "períodos por año declarados.")]


def _bloqueos(filas: Sequence[Any], lineas: Sequence[Any]) -> tuple[str, ...]:
    bloqueos = []
    negativos = sum(1 for f in filas if f.on_hand < 0)
    if negativos:
        bloqueos.append(f"{negativos} código(s) con stock negativo: el valor del inventario no se puede tomar de "
                        "esta planilla. El aviso del Pre-Flight lo detalla.")
    if not any(ln.restock_qty > 0 for ln in lineas):
        bloqueos.append("Ninguna línea pide: no hay compra que evaluar.")
    return tuple(bloqueos)


def insumos_compra(
    filas: Sequence[Any],
    lineas: Sequence[Any],
    *,
    modo: str,
    ventas_anual: float | None = None,
    periodos_por_anio: float | None = None,
    cogs_anual: float | None = None,
    monto_compra: float | None = None,
    inventario_actual_valor: float | None = None,
    lead_time_dias: float | None = None,
) -> InsumosCompra:
    """Los campos de la tarjeta, con lo que se mide de la planilla y lo que falta tipear.

    ``filas`` son las filas de la planilla (``.sku``, ``.on_hand``, ``.cost``,
    ``.demand_per_period``) y ``lineas`` las del plan (``.sku``, ``.restock_qty``). Lo tipeado
    tiene que ser finito y mayor que cero (``ValueError`` si no).
    """
    tipeados = {
        "ventas_anual": _tipeado("ventas_anual", ventas_anual),
        "periodos_por_anio": _tipeado("periodos_por_anio", periodos_por_anio, MAX_PERIODOS_POR_ANIO),
        "cogs_anual": _tipeado("cogs_anual", cogs_anual),
        "monto_compra": _tipeado("monto_compra", monto_compra),
        "inventario_actual_valor": _tipeado("inventario_actual_valor", inventario_actual_valor),
        "lead_time_dias": _tipeado("lead_time_dias", lead_time_dias),
    }
    costo = {f.sku: costo_valido(f.cost) for f in filas}
    campos = [
        _monto(lineas, costo, tipeados["monto_compra"]),
        _inventario(filas, costo, tipeados["inventario_actual_valor"]),
        _de_la_persona("ventas_anual", tipeados["ventas_anual"], "No está en la planilla."),
        *_cogs(filas, costo, modo, tipeados["periodos_por_anio"], tipeados["cogs_anual"]),
        *[Insumo(n, _ETIQUETAS[n], v, OMISION, ORIGEN_OMISION, "Valor por omisión de la tarjeta.")
          for n, v in POR_OMISION.items()],
        _de_la_persona("lead_time_dias", tipeados["lead_time_dias"],
                       "Opcional: sin él, «No comprar» sale «No medido»."),
    ]
    a_tipear = tuple(c.campo for c in campos
                     if c.origen == ORIGEN_PERSONA and c.valor is None and c.campo != "lead_time_dias")
    return InsumosCompra(campos=tuple(campos), a_tipear=a_tipear, bloqueos=_bloqueos(filas, lineas))
