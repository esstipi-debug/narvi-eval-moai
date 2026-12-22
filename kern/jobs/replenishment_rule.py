"""La regla de reposicion de UNA linea de la planilla, sin lectura ni escritura.

Salio de ``jobs/excel_replenishment_job.py::run`` el 2026-11-19 (plan ``specs/004-preflight``)
para que dos llamadores apliquen la misma regla sin copiarla:

* ``excel_replenishment_job.run``, que arma el plan del cockpit y lo deja preparado;
* el Pre-Flight (``webapp/preflight.py``), que la corre dos veces por fila -- con el stock tal
  cual y con el stock negativo llevado a cero -- y resta: lo que pide de mas una politica que
  opera sobre ese dato sin limpiarlo.

``tests/test_size_line_no_cambia_la_regla.py`` fija que es la misma regla de antes, contra una
copia literal del bucle viejo. Las dos clases viven aca porque la regla las devuelve; el modulo
del job las reexporta con el mismo nombre.
"""

from __future__ import annotations

from dataclasses import dataclass

from src.ddmrp import net_flow_position

DEMAND_COVER = "demand-cover"
REORDER_POINT = "reorder-point"


@dataclass(frozen=True)
class PlanillaRow:
    row: int
    sku: str
    on_hand: float
    reorder_point: float | None
    demand_per_period: float | None
    cost: float | None = None
    #: Units already on an open purchase order and not yet received, when the
    #: planilla carries a column for it. ``None`` means the client did not supply
    #: it - NEVER 0.0, which would be a claim that nothing is inbound. That
    #: distinction is the whole point: assuming zero is what makes the plan
    #: re-order stock that is already paid for and on its way.
    on_order: float | None = None


@dataclass(frozen=True)
class ReplenishmentLine:
    sku: str
    on_hand: float
    target: float
    restock_qty: float
    # "kern_optimized" when this line's target came from a prior
    # inventory_optimization step's fresh (R,S) policy; "client_sheet" when it
    # came from the planilla's own reorder-point/demand column (today's only
    # behavior, still the default). Per-line, never blended silently - a
    # client must be able to tell which number drove which line.
    source: str = "client_sheet"
    # The reorder trigger actually used: Kern's optimized reorder_point when
    # source=="kern_optimized"; the client's own ROP in reorder-point mode;
    # None in demand-cover mode (no trigger concept there today).
    trigger: float | None = None
    #: Units on open POs that were netted out of this line, or ``None`` when the
    #: planilla carried no such column. Per-line and never blended: a client has
    #: to be able to tell a line that was netted from one that was not.
    on_order: float | None = None
    #: The inventory position the quantity was actually sized against -
    #: ``net_flow_position(on_hand, on_order or 0, 0)``. Equals ``on_hand`` when
    #: nothing was netted. Emitted so the arithmetic is auditable from the
    #: deliverable instead of having to be re-derived.
    #:
    #: Defaults to ``None``, not to ``0.0``: a zero here would be a *claim* that
    #: the line was sized against an empty position, and every line ``run()``
    #: emits carries a real value. The same defaulting mistake - a plausible
    #: constant standing in for a measurement - is what let an earlier report
    #: declare a cutoff it had not used.
    position: float | None = None
    #: The engine's own quantity when a human replaced it (``run(overrides=...)``);
    #: ``None`` when ``restock_qty`` IS the engine's number. Kept, never blended.
    override_of: float | None = None


def size_line(
    row: PlanillaRow,
    *,
    mode: str,
    cover_periods: float,
    order_up_to_factor: float,
    optimized: dict | None = None,
) -> ReplenishmentLine | None:
    """La linea de ``row`` con su cantidad a pedir, o ``None`` si no hay con que planificarla.

    Se dimensiona contra la POSICION (estante mas en camino, ``src.ddmrp.net_flow_position``), y
    eso incluye el disparador: una fila bajo su punto de reorden cuyo pedido en camino ya la cubre
    no se vuelve a pedir. ``optimized`` (``{"reorder_point": R, "order_up_to": S | None}``) es la
    politica de un paso previo de ``inventory_optimization`` y, si viene, reemplaza la columna
    de la planilla en los dos modos.

    ``None`` es una fila sin senal: sin demanda en modo cobertura, sin punto de reorden en modo
    punto de reorden. Una senal en blanco nunca se lee como 0: eso no repondria nunca o, con
    stock negativo, pediria contra un punto de reorden de 0.
    """
    # qualified_demand=0.0: una planilla no trae demanda comprometida; ver run().
    position = net_flow_position(row.on_hand, row.on_order or 0.0, 0.0)
    if optimized is not None:
        reorder_point = optimized["reorder_point"]
        order_up_to = optimized["order_up_to"]
        target = order_up_to if order_up_to is not None else reorder_point * order_up_to_factor
        qty = max(0.0, round(target - position, 1)) if position < reorder_point else 0.0
        return ReplenishmentLine(row.sku, row.on_hand, target, qty, source="kern_optimized",
                                 trigger=reorder_point, on_order=row.on_order, position=position)
    if mode == DEMAND_COVER:
        if row.demand_per_period is None:
            return None
        target = row.demand_per_period * cover_periods
        qty = max(0.0, round(target - position, 1))
        return ReplenishmentLine(row.sku, row.on_hand, target, qty, source="client_sheet",
                                 trigger=None, on_order=row.on_order, position=position)
    if row.reorder_point is None:
        return None
    target = row.reorder_point * order_up_to_factor
    qty = max(0.0, round(target - position, 1)) if position < row.reorder_point else 0.0
    return ReplenishmentLine(row.sku, row.on_hand, target, qty, source="client_sheet",
                             trigger=row.reorder_point, on_order=row.on_order, position=position)
