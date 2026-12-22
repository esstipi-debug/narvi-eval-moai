"""Caminos de una decision: la jugada del operador y el costo de no hacer nada.

Narvi promete "prueba tu decision antes de tomarla". Para eso cada tarjeta de decision
muestra, junto a los caminos que arma el motor, dos caminos mas:

- **La jugada del operador** (accion con prefijo ``operator:``): lo que la persona
  propuso, medido con el mismo motor y los mismos objetivos que los demas caminos. El
  sistema no reemplaza la hipotesis del operador; la pone a competir. Si el sistema
  armara todas las opciones, el operador perderia la practica de formular la suya y de
  ver cuando el modelo se equivoca (libro, cap. 4, sobre Bainbridge 1983).
- **No hacer nada** (accion con prefijo ``status_quo:``): la inaccion tambien tiene un
  costo, y se muestra como un camino mas.

Un costo que no se pudo medir nunca vale cero. Si falta el dato para medir un camino,
ese camino va al final, con puntaje 0, nunca recomendado, y su resumen dice que dato
falta. Mostrarlo como $0 lo haria ganar el ranking justo por lo que no se sabe.

Puro, sin dependencias externas: arma ``Scenario`` y los ordena con
``decision_options.rank``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from nosilo_core.guided import ExecutionOption
from src.decision_options import Objective, Scenario, rank

_INVENTORY_CHIPS = frozenset({"medido", "declarado", "no_medido", "sin_medir"})


def _check_real(val: float | None, name: str) -> float | None:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
        raise ValueError(f"{name} debe ser un numero finito")
    return float(val)


@dataclass(frozen=True)
class InventoryTruthState:
    """Estado epistemico y de reconciliacion del inventario para decisiones de compra."""

    chip: str = "medido"
    book_bias_pct: float | None = None
    inventory_record_accuracy: float | None = None
    ira_min_para_auto: float = 0.85

    def __post_init__(self) -> None:
        if self.chip not in _INVENTORY_CHIPS:
            raise ValueError(f"chip invalido {self.chip!r}; permitidos: {sorted(_INVENTORY_CHIPS)}")
        bias = _check_real(self.book_bias_pct, "book_bias_pct")
        ira = _check_real(self.inventory_record_accuracy, "inventory_record_accuracy")
        floor = _check_real(self.ira_min_para_auto, "ira_min_para_auto")
        assert floor is not None
        if ira is not None and not (0.0 <= ira <= 1.0):
            raise ValueError("inventory_record_accuracy debe estar en [0, 1]")
        if not (0.0 <= floor <= 1.0):
            raise ValueError("ira_min_para_auto debe estar en [0, 1]")
        object.__setattr__(self, "book_bias_pct", bias)
        object.__setattr__(self, "inventory_record_accuracy", ira)
        object.__setattr__(self, "ira_min_para_auto", floor)

    @classmethod
    def from_dato(
        cls,
        dato: Any,
        *,
        book_bias_pct: float | None = None,
        inventory_record_accuracy: float | None = None,
        ira_min_para_auto: float = 0.85,
    ) -> InventoryTruthState:
        chip = getattr(dato, "chip", None)
        if not isinstance(chip, str):
            raise ValueError("dato debe exponer el atributo 'chip'")
        return cls(
            chip=chip,
            book_bias_pct=book_bias_pct,
            inventory_record_accuracy=inventory_record_accuracy,
            ira_min_para_auto=ira_min_para_auto,
        )

#: Prefijo de la accion de la jugada del operador.
OPERATOR_PREFIX = "operator:"
#: Prefijo de la accion de no hacer nada.
STATUS_QUO_PREFIX = "status_quo:"

_DAYS_PER_YEAR = 365


def _money(x: float) -> str:
    """Mismo formato que ``decision_support._money``; no se importa para evitar el import circular."""
    return f"${x:,.0f}"


def unit_money(x: float) -> str:
    """Precio por unidad: con centavos solo cuando los tiene, para que $0.20 no salga como $0."""
    return f"${x:,.0f}" if round(x, 2) == round(x) else f"${x:,.2f}"


def rank_paths(
    measured: list[Scenario],
    objectives: list[Objective],
    unmeasured: list[Scenario] | None = None,
) -> list[ExecutionOption]:
    """Ordena los caminos medidos y agrega al final los no medidos, sin puntaje.

    Los medidos se ordenan con ``decision_options.rank`` (el primero queda recomendado).
    Los no medidos van despues, en el orden recibido, con ``score=0.0`` y
    ``recommended=False``: no compiten porque les falta el dato que los mide.
    """
    if not measured:
        raise ValueError("ningun camino tiene su costo medido")
    options = rank(measured, objectives)
    for s in unmeasured or []:
        options.append(
            ExecutionOption(
                label=s.label,
                summary=s.summary,
                score=0.0,
                action=s.action,
                tradeoffs=s.tradeoffs,
            )
        )
    return options


def compra_paths(
    *,
    monto_compra: float,
    inventario_actual_valor: float,
    cogs_anual: float,
    ventas_anual: float,
    dio_objetivo_max: float,
    lead_time_dias: float | None,
    estado_inventario: InventoryTruthState | None = None,
) -> list[ExecutionOption]:
    """Caminos de una compra: tu jugada, tope sano, escalonar y no comprar.

    Agregado, en plata y dias, con q = monto que se compra:
    ``cobertura(q) = (inventario + q) / cogs_dia`` (el DIO despues de comprar q),
    ``exceso_dio(q) = max(cobertura(q) - dio_objetivo_max, 0)`` y
    ``margen_en_riesgo(q) = max(lead_time - cobertura(q), 0) * venta_dia * margen_bruto``.
    El margen en riesgo pesa 2: con pesos iguales, capital y margen se mueven en espejo
    con q y todas las opciones empatan cuando no hay exceso de DIO.

    Sin plazo de reposicion el margen en riesgo no se puede medir: se ordena solo por
    exceso de DIO y "No comprar" va al final como no medido, porque su costo es
    justamente ese margen. El capital tambien queda afuera: premia comprar menos y, sin
    su contrapeso, haria ganar siempre al monto mas chico por lo que no se sabe.

    Cuando ``estado_inventario`` reporta inventario no medido, stock fantasma
    (``book_bias_pct < 0``) o IRA bajo piso, ``status_quo:purchase:none`` no puede
    competir como opcion libre de riesgo $0.
    """
    cogs_dia = cogs_anual / _DAYS_PER_YEAR
    venta_dia = ventas_anual / _DAYS_PER_YEAR
    margen_bruto = max(1.0 - cogs_anual / ventas_anual, 0.0)

    inv_no_medido = estado_inventario is not None and estado_inventario.chip in {"no_medido", "sin_medir"}
    phantom_bias = (
        estado_inventario is not None
        and estado_inventario.book_bias_pct is not None
        and estado_inventario.book_bias_pct < 0.0
    )
    low_ira = (
        estado_inventario is not None
        and estado_inventario.inventory_record_accuracy is not None
        and estado_inventario.inventory_record_accuracy < estado_inventario.ira_min_para_auto
    )
    inv_no_confiable = inv_no_medido or phantom_bias or low_ira
    inv_efectivo = (
        max(0.0, inventario_actual_valor * (1.0 + estado_inventario.book_bias_pct))
        if phantom_bias and estado_inventario is not None and estado_inventario.book_bias_pct is not None
        else inventario_actual_valor
    )

    tope = max(cogs_dia * dio_objetivo_max - inv_efectivo, 0.0)

    def camino(
        label: str,
        summary: str,
        action: str,
        *,
        q: float,
        capital: float,
        extra_note: str = "",
    ) -> Scenario:
        cobertura = (inv_efectivo + q) / cogs_dia
        metrics = {
            "capital_inmovilizado": capital,
            # Redondeo a millonesimas de dia: el tope sano cae justo en el objetivo y la coma
            # flotante a veces lo deja en +1e-14, lo que sin capital en el ranking lo haria
            # perder contra escalonar por ruido.
            "exceso_dio": max(round(cobertura - dio_objetivo_max, 6), 0.0),
        }
        if lead_time_dias is None:
            riesgo_txt = "no medido"
        else:
            riesgo = max(lead_time_dias - cobertura, 0.0) * venta_dia * margen_bruto
            metrics["margen_en_riesgo"] = riesgo
            riesgo_txt = _money(riesgo)
        tradeoffs = (
            f"Capital inmovilizado {_money(capital)}; DIO {cobertura:.0f} dias; "
            f"Margen en riesgo {riesgo_txt}{extra_note}"
        )
        return Scenario(label, summary, metrics, action=action, tradeoffs=tradeoffs)

    measured = [camino(f"Tu jugada: comprar {_money(monto_compra)}",
                       "Lo que propusiste, medido con los mismos criterios que los demas caminos.",
                       OPERATOR_PREFIX + "purchase:approve", q=monto_compra, capital=monto_compra)]
    # round(tope) > 0: un tope de centavos se mostraria "Comprar hasta $0" junto a "No comprar".
    if monto_compra > tope and round(tope) > 0:
        measured.append(camino(f"Comprar hasta {_money(tope)}",
                               "El monto que mantiene el DIO en el objetivo.",
                               "purchase:cap", q=tope, capital=tope))
    mitad = monto_compra / 2
    measured.append(camino("Escalonar en dos entregas",
                           "La mitad ahora y la mitad despues: menos capital de golpe; "
                           "el riesgo se mide con la primera entrega.",
                           "purchase:stagger", q=mitad, capital=mitad))

    no_comprar = STATUS_QUO_PREFIX + "purchase:none"
    unmeasured: list[Scenario] = []
    if lead_time_dias is None:
        objectives = [Objective("exceso_dio")]
        unmeasured.append(camino("No comprar ahora",
                                 "No medido: falta el plazo de reposicion (lead_time_dias).",
                                 no_comprar, q=0.0, capital=0.0))
    elif inv_no_medido:
        objectives = [Objective("capital_inmovilizado"), Objective("exceso_dio"),
                      Objective("margen_en_riesgo", weight=2.0)]
        unmeasured.append(
            Scenario(
                "No comprar ahora",
                "No medido: el inventario actual no esta medido fisicamente; "
                "no puede competir como opcion libre de riesgo.",
                {},
                action=no_comprar,
                tradeoffs="Capital inmovilizado $0; DIO no medido; Margen en riesgo no medido",
            )
        )
    else:
        objectives = [Objective("capital_inmovilizado"), Objective("exceso_dio"),
                      Objective("margen_en_riesgo", weight=2.0)]
        cobertura_nada = inv_efectivo / cogs_dia
        riesgo_nada = max(lead_time_dias - cobertura_nada, 0.0) * venta_dia * margen_bruto
        if inv_no_confiable and round(riesgo_nada) <= 0:
            unmeasured.append(
                Scenario(
                    "No comprar ahora",
                    "No medido: inventario no confiable (stock fantasma o IRA bajo piso); "
                    "no puede competir como opcion libre de riesgo $0.",
                    {},
                    action=no_comprar,
                    tradeoffs=(
                        "Capital inmovilizado $0; DIO no confiable (IRA bajo piso / sesgo de registro); "
                        "Margen en riesgo no medido"
                    ),
                )
            )
        else:
            extra_note = "; Stock fantasma ajustado" if phantom_bias else ""
            measured.append(camino("No comprar ahora",
                                   "El costo de no hacer nada: margen que se pierde si el stock no "
                                   "cubre el plazo de reposicion.",
                                   no_comprar, q=0.0, capital=0.0, extra_note=extra_note))
    return rank_paths(measured, objectives, unmeasured)


def liquidar_paths(
    *,
    unidades_excedente: float,
    costo_unitario: float,
    precio_liquidacion: float,
    piso_recuperacion: float,
    precio_propuesto: float | None,
    holding_rate_anual: float | None,
    meses_retencion: float | None,
) -> list[ExecutionOption]:
    """Caminos de una liquidacion: el precio del motor, tu precio, scrap y retener.

    Con U unidades a costo c: ``cash(precio) = U * precio`` y
    ``perdida(precio) = max(c - precio, 0) * U``. Scrap: cash 0 y perdida U * c.
    Retener: cash 0, perdida 0 y
    ``costo_de_retener = U * c * holding_rate_anual * meses_retencion / 12``; sin la tasa
    y los meses no se puede medir, y va al final como no medido.
    Objetivos con peso 1: maximizar el cash y minimizar la perdida y el costo de retener.
    """
    u, c = unidades_excedente, costo_unitario

    def camino(label: str, summary: str, action: str, *, cash: float, perdida: float,
               retener: float | None, nota: str = "") -> Scenario:
        metrics = {"cash_liberado": cash, "perdida_vs_costo": perdida}
        if retener is None:
            texto = "no medido"
        else:
            metrics["costo_de_retener"] = retener
            texto = _money(retener)
        tradeoffs = (f"Cash liberado {_money(cash)}; Perdida vs costo {_money(perdida)}; "
                     f"Costo de retener {texto}{nota}")
        return Scenario(label, summary, metrics, action=action, tradeoffs=tradeoffs)

    def vender(precio: float) -> tuple[float, float]:
        return u * precio, max(c - precio, 0.0) * u

    cash, perdida = vender(precio_liquidacion)
    measured = [camino(f"Liquidar a {unit_money(precio_liquidacion)}",
                       f"Libera {_money(cash)} y descongestiona el almacen.",
                       "liquidate:markdown", cash=cash, perdida=perdida, retener=0.0)]
    unmeasured: list[Scenario] = []
    if precio_propuesto is not None:
        cash_tu, perdida_tu = vender(precio_propuesto)
        if precio_propuesto > precio_liquidacion:
            # Sin elasticidad precio-demanda medida, asumir que se vende 100% a mayor precio
            # haria que un precio arbitrario gane el ranking sin sustento empirico.
            unmeasured.append(
                camino(
                    f"Tu jugada: liquidar a {unit_money(precio_propuesto)}",
                    "No medido: falta curva de elasticidad precio-demanda.",
                    OPERATOR_PREFIX + "liquidate:price",
                    cash=cash_tu,
                    perdida=perdida_tu,
                    retener=0.0,
                    nota=(
                        "; No medido: falta curva de elasticidad precio-demanda sobre "
                        f"{unit_money(precio_liquidacion)}; supone que se vende todo a ese precio"
                    ),
                )
            )
        else:
            nota = "; debajo del piso de recuperacion" if precio_propuesto < piso_recuperacion else ""
            measured.append(camino(f"Tu jugada: liquidar a {unit_money(precio_propuesto)}",
                                   "Tu precio, medido con los mismos criterios que los demas caminos.",
                                   OPERATOR_PREFIX + "liquidate:price",
                                   cash=cash_tu, perdida=perdida_tu, retener=0.0, nota=nota))
    measured.append(camino("Donar o dar de baja (scrap)",
                           "Si el precio cae al piso, el beneficio fiscal o de espacio puede "
                           "superar la venta.",
                           "liquidate:scrap", cash=0.0, perdida=u * c, retener=0.0))

    retener = STATUS_QUO_PREFIX + "liquidate:hold"
    if holding_rate_anual is None or meses_retencion is None:
        if holding_rate_anual is None and meses_retencion is None:
            falta = "faltan la tasa anual de mantener y los meses de retencion"
        elif holding_rate_anual is None:
            falta = "falta la tasa anual de mantener"
        else:
            falta = "faltan los meses de retencion"
        unmeasured.append(camino("Retener el stock", f"No medido: {falta}.",
                                 retener, cash=0.0, perdida=0.0, retener=None))
    else:
        costo = u * c * holding_rate_anual * meses_retencion / 12
        measured.append(camino("Retener el stock",
                               "El costo de no hacer nada: mantener el stock cuesta aunque no "
                               "se venda.",
                               retener, cash=0.0, perdida=0.0, retener=costo))
    objectives = [Objective("cash_liberado", maximize=True), Objective("perdida_vs_costo"),
                  Objective("costo_de_retener")]
    return rank_paths(measured, objectives, unmeasured)
