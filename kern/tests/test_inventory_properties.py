"""Propiedades de ``jobs.inventory_optimization.run`` que valen para TODA demanda valida.

Plan ``specs/003-frontera-determinista/plan.md`` (PR-3, propiedades P8-P10). Se escribieron
contra el codigo de ANTES del refactor, y pasaron: el refactor no puede romperlas.

- **P8, QA es total**: ``run`` devuelve un reporte que su propia compuerta (``jobs.qa.verify``)
  y la coherencia (``src.verify.coherencia.verificar``) aceptan, o levanta ``ValueError``.
  Nunca un reporte que el sistema mismo rechazaria: ese es el hueco entre etapas.
- **P9, ausencia no es cero**: sin historia suficiente los cuatro campos dimensionados son
  ``None``; con la demanda medida en cero, son ``0``.
- **P10, identidades de capital por SKU**: ``investment == cycle_investment + ss_investment``
  y ``ss_investment == safety_stock * unit_cost`` en toda linea dimensionada -- el capital
  calculado antes del tope fue un defecto real.
"""

from __future__ import annotations

import math

import pandas as pd
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from jobs import inventory_optimization as io
from jobs import qa
from src.verify.coherencia import verificar


@pytest.fixture(autouse=True)
def _motor_de_produccion(monkeypatch):
    from src import forecasting_auto

    monkeypatch.setattr(forecasting_auto, "statsforecast_available", lambda: False)


@st.composite
def _demanda(draw) -> pd.DataFrame:
    n_skus = draw(st.integers(1, 4))
    n_semanas = draw(st.integers(1, 26))
    fechas = pd.date_range("2025-01-06", periods=n_semanas, freq="W-MON")
    filas = []
    for i in range(n_skus):
        forma = draw(st.sampled_from(["suave", "intermitente", "cero"]))
        costo = draw(st.sampled_from([5.0, 0.0, 12.5]))
        plazo = draw(st.sampled_from([7, 14, 30]))
        for f in fechas:
            if forma == "cero":
                q = 0
            elif forma == "intermitente":
                q = draw(st.sampled_from([0, 0, 0, draw(st.integers(1, 60))]))
            else:
                q = draw(st.integers(5, 50))
            filas.append({"date": f.date().isoformat(), "product_id": f"S{i}", "quantity": float(q),
                          "unit_cost": costo, "lead_time_days": plazo})
    return pd.DataFrame(filas)


def _correr(demanda: pd.DataFrame):
    try:
        return io.run(demanda)
    except ValueError:
        return None


@settings(max_examples=60)
@given(_demanda())
def test_p8_un_reporte_de_run_lo_acepta_su_propia_compuerta(demanda):
    reporte = _correr(demanda)
    if reporte is None:
        return

    assert qa.verify(reporte) == [], qa.verify(reporte)
    coherencia = verificar(reporte)
    assert coherencia.coherente, coherencia.violaciones


_DIMENSIONADOS = ("forecast", "reorder_point", "safety_stock", "z_factor")


@settings(max_examples=60)
@given(_demanda())
def test_p9_la_ausencia_no_se_viste_de_cero(demanda):
    reporte = _correr(demanda)
    if reporte is None:
        return

    for r in reporte.recommendations:
        if r.policy_kind in ("insufficient_history", "skipped_zero_cost"):
            assert all(getattr(r, c) is None for c in _DIMENSIONADOS), r
        if r.policy_kind == "skipped_zero_demand" and r.forecast is not None:
            assert all(getattr(r, c) == 0 for c in _DIMENSIONADOS), r
        if r.policy_kind == "provisional_cover":
            assert r.safety_stock is None and r.z_factor is None and r.forecast is None, r


@settings(max_examples=60)
@given(_demanda())
def test_p10_el_capital_de_cada_linea_cierra(demanda):
    reporte = _correr(demanda)
    if reporte is None:
        return

    for r in reporte.recommendations:
        assert math.isclose(r.investment, r.cycle_investment + r.ss_investment, rel_tol=1e-9, abs_tol=1e-9), r
        if r.policy_kind in ("(s, Q)", "(R, S)"):
            assert math.isclose(r.ss_investment, r.safety_stock * r.unit_cost, rel_tol=1e-9, abs_tol=1e-9), r
