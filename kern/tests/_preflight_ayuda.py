"""Ayudas de los tests del Pre-Flight: arman pares con la regla real del cockpit."""

from __future__ import annotations

from jobs.replenishment_rule import DEMAND_COVER, REORDER_POINT, PlanillaRow, size_line
from src.preflight import LineaPar


def par(sku: str, stock: float, *, demanda: float | None = 10.0, punto: float | None = None,
        en_camino: float | None = None, costo: float | None = 2.0, cobertura: float = 8.0,
        factor: float = 2.0) -> LineaPar:
    """Una fila con el pedido tal cual y con el stock negativo en cero, como lo arma el ensamblador."""
    modo = DEMAND_COVER if punto is None else REORDER_POINT

    def pedido(stock_usado: float) -> float | None:
        fila = PlanillaRow(row=2, sku=sku, on_hand=stock_usado, reorder_point=punto,
                           demand_per_period=demanda, cost=costo, on_order=en_camino)
        linea = size_line(fila, mode=modo, cover_periods=cobertura, order_up_to_factor=factor)
        return None if linea is None else linea.restock_qty

    return LineaPar(sku=sku, stock=stock, en_camino=en_camino, costo=costo,
                    pedido_tal_cual=pedido(stock), pedido_reparado=pedido(max(stock, 0.0)))
