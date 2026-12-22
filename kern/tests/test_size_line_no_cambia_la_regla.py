"""La regla de una linea salio a ``jobs/replenishment_rule.py`` sin cambiar de conducta.

``_bucle_viejo`` es la copia literal del bucle de ``jobs/excel_replenishment_job.py::run`` en
``e852ec6`` (l.507-569), de antes de sacar ``size_line``. El reporte de ``run`` tiene que dar lo
mismo que esa copia: lineas, pedido y los tres contadores. ``n_netted`` cuenta tambien una fila
sin senal de planificacion que trae stock en camino -- la cuenta antes de saltarla --, y ningun
test lo fijaba: sin este, sacar la regla podia correr ese contador sin que nada se pusiera rojo.

El Pre-Flight (``webapp/preflight.py``) llama a ``size_line`` dos veces por fila; por eso la regla
tiene que ser exactamente la que despacha el cockpit.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from openpyxl import Workbook

from jobs import excel_replenishment_job as job
from jobs.replenishment_rule import PlanillaRow, ReplenishmentLine, size_line
from src.ddmrp import net_flow_position
from webapp import cockpit_samples as samples


def _bucle_viejo(payload, *, cover_periods=8.0, order_up_to_factor=2.0, optimized_targets=None,
                 prefer_optimized_policy=True, overrides=None):
    """Copia literal del bucle de ``run`` en ``e852ec6``. Devuelve lineas, pedido y contadores."""
    overrides = job._checked_overrides(overrides)
    mode = payload["mode"]
    optimized_by_key = (
        {job._match_key(sku): target for sku, target in optimized_targets.items()}
        if optimized_targets and prefer_optimized_policy else {}
    )
    lines: list[ReplenishmentLine] = []
    restock: dict[str, tuple[int, float]] = {}
    n_unplanned = n_optimized = n_netted = 0
    for row in payload["rows"]:
        position = net_flow_position(row.on_hand, row.on_order or 0.0, 0.0)
        if row.on_order is not None:
            n_netted += 1
        optimized = optimized_by_key.get(job._match_key(row.sku))
        if optimized is not None:
            reorder_point = optimized["reorder_point"]
            order_up_to = optimized["order_up_to"]
            target = order_up_to if order_up_to is not None else reorder_point * order_up_to_factor
            qty = max(0.0, round(target - position, 1)) if position < reorder_point else 0.0
            lines.append(ReplenishmentLine(row.sku, row.on_hand, target, qty,
                                           source="kern_optimized", trigger=reorder_point,
                                           on_order=row.on_order, position=position))
            n_optimized += 1
        elif mode == "demand-cover":
            if row.demand_per_period is None:
                n_unplanned += 1
                continue
            target = row.demand_per_period * cover_periods
            qty = max(0.0, round(target - position, 1))
            lines.append(ReplenishmentLine(row.sku, row.on_hand, target, qty,
                                           source="client_sheet", trigger=None,
                                           on_order=row.on_order, position=position))
        else:
            if row.reorder_point is None:
                n_unplanned += 1
                continue
            target = row.reorder_point * order_up_to_factor
            qty = max(0.0, round(target - position, 1)) if position < row.reorder_point else 0.0
            lines.append(ReplenishmentLine(row.sku, row.on_hand, target, qty,
                                           source="client_sheet", trigger=row.reorder_point,
                                           on_order=row.on_order, position=position))
        if row.sku in overrides:
            lines[-1] = replace(lines[-1], restock_qty=overrides[row.sku], override_of=qty)
            qty = overrides[row.sku]
        if qty > 0:
            restock[row.sku] = (row.row, qty)
    return tuple(lines), {sku: qty for sku, (_r, qty) in restock.items()}, n_unplanned, n_optimized, n_netted


def _con_fila_sin_senal(path: Path) -> Path:
    """Punto de reorden con una fila sin punto y con stock en camino: entra a n_netted y no a las lineas."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Stock"
    ws.append(["Codigo", "Stock", "Punto Reorden", "En transito", "Costo"])
    ws.append(["A-1", 3, 10, 0, 5.0])
    ws.append(["A-2", 4, None, 6, 7.0])  # sin senal, con en camino
    ws.append(["A-3", -2, 8, 1, 2.5])
    ws.append(["A-4", 50, 10, None, 1.0])
    wb.save(path)
    return path


def _planillas(tmp_path: Path) -> list[Path]:
    rutas = [samples.build_sample(s.id, tmp_path / s.id) for s in samples.SAMPLES]
    for ruta in rutas:
        ruta.parent.mkdir(parents=True, exist_ok=True)
    return [*rutas, _con_fila_sin_senal(tmp_path / "sin_senal.xlsx")]


@pytest.fixture()
def planillas(tmp_path):
    for s in samples.SAMPLES:
        (tmp_path / s.id).mkdir()
    return _planillas(tmp_path)


def _variantes(payload) -> list[dict]:
    """Sin nada, con un ajuste humano y con objetivos optimizados (con y sin objetivo de reposicion)."""
    lineas, *_ = _bucle_viejo(payload)
    primera = lineas[0].sku
    return [
        {},
        {"overrides": {primera: 0.0}},
        {"overrides": {primera: 17.0}, "cover_periods": 4.0, "order_up_to_factor": 3.0},
        {"optimized_targets": {primera: {"reorder_point": 10.0, "order_up_to": None}}},
        {"optimized_targets": {f" {primera.upper()} ": {"reorder_point": 999.0, "order_up_to": 1500.0}}},
        {"optimized_targets": {primera: {"reorder_point": 10.0, "order_up_to": 40.0}},
         "prefer_optimized_policy": False},
    ]


def test_las_clases_se_reexportan_con_el_mismo_nombre():
    assert job.PlanillaRow is PlanillaRow
    assert job.ReplenishmentLine is ReplenishmentLine


def test_run_da_lo_mismo_que_el_bucle_viejo(planillas):
    for ruta in planillas:
        payload = job.prepare(str(ruta), {})
        for variante in _variantes(payload):
            lineas, pedido, sin_senal, optimizadas, neteadas = _bucle_viejo(payload, **variante)
            report = job.run(payload, **variante)
            contexto = f"{ruta.name} {variante}"
            assert report.lines == lineas, contexto
            assert report.restock == pedido, contexto
            assert (report.n_unplanned, report.n_optimized, report.n_netted) == (
                sin_senal, optimizadas, neteadas), contexto


def test_la_fila_sin_senal_con_en_camino_cuenta_en_el_neteo(planillas):
    payload = job.prepare(str(planillas[-1]), {})
    report = job.run(payload)

    assert report.n_unplanned == 1
    assert report.n_netted == 3  # A-1, A-2 (sin senal) y A-3; A-4 no trae en camino
    assert "A-2" not in {ln.sku for ln in report.lines}


_FILA = st.builds(
    PlanillaRow,
    row=st.just(2),
    sku=st.just("A"),
    on_hand=st.integers(-500, 500).map(float),
    reorder_point=st.one_of(st.none(), st.integers(0, 400).map(float)),
    demand_per_period=st.one_of(st.none(), st.integers(0, 100).map(float)),
    on_order=st.one_of(st.none(), st.integers(0, 200).map(float)),
)
_OPTIMIZADO = st.one_of(st.none(), st.fixed_dictionaries({
    "reorder_point": st.integers(0, 300).map(float),
    "order_up_to": st.one_of(st.none(), st.integers(0, 600).map(float)),
}))


@settings(max_examples=300)
@given(fila=_FILA, modo=st.sampled_from(["demand-cover", "reorder-point"]),
       cobertura=st.integers(1, 12).map(float), factor=st.integers(1, 4).map(float), optimizado=_OPTIMIZADO)
def test_size_line_es_la_regla_vieja_fila_por_fila(fila, modo, cobertura, factor, optimizado):
    objetivos = {fila.sku: optimizado} if optimizado is not None else None
    lineas, *_ = _bucle_viejo({"mode": modo, "rows": (fila,)}, cover_periods=cobertura,
                              order_up_to_factor=factor, optimized_targets=objetivos)

    obtenida = size_line(fila, mode=modo, cover_periods=cobertura, order_up_to_factor=factor,
                         optimized=optimizado)

    assert obtenida == (lineas[0] if lineas else None)
