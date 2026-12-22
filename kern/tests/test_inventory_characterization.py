"""Foto del comportamiento de ``jobs.inventory_optimization.run``: la red del refactor.

Plan ``specs/003-frontera-determinista/plan.md`` (PR-3). ``run`` era una funcion de 595 lineas
y complejidad 28 que arma el registro por SKU en cinco lugares, y el orden correcto vivia en
comentarios: cada vez que se rompio hubo que agregar una invariante a QA despues del hecho.
Partirla en etapas solo es seguro si los numeros salen IDENTICOS, y eso es lo que esto mide:
el ``JobReport`` completo de siete escenarios, guardado como JSON canonico en
``tests/fixtures/inventory_characterization/`` y comparado campo por campo. Los dos ultimos
(``ramas_de_la_revision``, ``historia_corta_con_min_periods``) se agregaron despues de la
revision de codigo de PR-3, y sus fotos se grabaron con el ``run`` de ANTES del refactor.

Las condiciones, todas del plan:

- texto JSON canonico y no ``==``: un ``NaN`` rompe la igualdad;
- flotantes redondeados a 12 cifras significativas;
- ``src.forecasting_auto.statsforecast_available`` forzado a ``False`` (pendiente P-11: con
  ``statsforecast`` instalado, ``auto`` usa AutoETS/TSB y produccion no lo instala);
- los cinco tipos de registro (dimensionado, cobertura, historia insuficiente, demanda cero,
  costo cero) en archivos distintos, porque la rejilla semanal rellena con ceros; y las
  ramas del tope por fecha de fin y de la vida util cubiertas, con ``days_to_expiry`` puesto
  a mano porque ``intake`` no lo emite.

Para regrabar la foto -- solo cuando un cambio de NUMEROS es la intencion, y diciendolo en el
commit --: ``KERN_REGRABAR_CARACTERIZACION=1 pytest tests/test_inventory_characterization.py``.
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import math
import os
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from jobs import inventory_optimization as io

FOTOS = Path(__file__).resolve().parent / "fixtures" / "inventory_characterization"
REGRABAR = os.environ.get("KERN_REGRABAR_CARACTERIZACION") == "1"


@pytest.fixture(autouse=True)
def _motor_de_produccion(monkeypatch):
    from src import forecasting_auto

    monkeypatch.setattr(forecasting_auto, "statsforecast_available", lambda: False)


def _semanas(n: int) -> pd.DatetimeIndex:
    return pd.date_range("2025-01-06", periods=n, freq="W-MON")


def _filas(pid: str, cantidades, **columnas) -> list[dict]:
    return [
        {"date": f.date().isoformat(), "product_id": pid, "quantity": float(q), **columnas}
        for f, q in zip(_semanas(len(cantidades)), cantidades, strict=True)
    ]


def _cartera() -> pd.DataFrame:
    """30 semanas, una fila por SKU y semana: todas las ramas que dimensionan."""
    rng = np.random.default_rng(7)
    n = 30
    suave = lambda media, sd: np.maximum(0, np.round(rng.normal(media, sd, n)))  # noqa: E731
    intermitente = np.where(rng.random(n) < 0.7, 0.0, np.round(rng.uniform(5, 40, n)))
    base = {"unit_cost": 5.0, "lead_time_days": 14}
    filas = [
        *_filas("A1-sq", suave(20, 4), **base),
        *_filas("A2-rs", intermitente, **base),
        *_filas("A3-cero", np.zeros(n), **base),
        *_filas("A4-sin-costo", suave(15, 3), unit_cost=0.0, lead_time_days=14),
        *_filas("A5-lote", suave(30, 6), **base, moq=100, order_multiple=12),
        *_filas("A6-fin", suave(25, 5), **base),
        *_filas("A7-vencida", suave(25, 5), **base),
        *_filas("A8-rs-fin", intermitente[::-1].copy(), **base),
        *_filas("A9-perecible", suave(40, 8), **base, days_to_expiry=10),
        *_filas("A10-sigma-plazo", suave(18, 5), **base, lead_time_std=3),
    ]
    return pd.DataFrame(filas)


def _corta() -> pd.DataFrame:
    """Cuatro semanas: coberturas provisionales y negativas."""
    base = {"unit_cost": 5.0, "lead_time_days": 14}
    return pd.DataFrame([
        *_filas("B1-cobertura", [10, 14, 12, 9], **base),
        *_filas("B2-cobertura-fin", [30, 28, 35, 31], **base),
        *_filas("B3-sin-costo", [5, 6, 7, 5], unit_cost=0.0, lead_time_days=14),
        *_filas("B4-sin-venta", [0, 0, 0, 0], **base),
    ])


def _un_periodo() -> pd.DataFrame:
    return pd.DataFrame(_filas("C1-un-dato", [12], unit_cost=5.0, lead_time_days=14))


def _ramas_de_la_revision() -> pd.DataFrame:
    """Las ramas que la revision de codigo de PR-3 marco sin foto.

    Servicio realizado desde lineas de pedido, un multiplo que llega por parametro, lote con
    vida util, un (R,S) con terminos del proveedor (la regla se lleva, no se aplica) y un SKU
    que pasa por las tres etapas que mueven ``Q`` en cadena: lote, tope por fecha de fin y
    vida util. Fechas como ``datetime``, que es lo que entrega ``intake``: con texto y un
    ``period_freq`` dado, la rejilla no casa y toda la cartera sale demanda cero.
    """
    rng = np.random.default_rng(11)
    n = 30
    suave = lambda media, sd: np.maximum(0, np.round(rng.normal(media, sd, n)))  # noqa: E731
    intermitente = np.where(rng.random(n) < 0.7, 0.0, np.round(rng.uniform(5, 40, n)))
    base = {"unit_cost": 5.0, "lead_time_days": 14}
    frame = pd.DataFrame([
        *_filas("D1-servicio", suave(20, 4), **base),
        *_filas("D2-multiplo", suave(26, 5), **base),
        *_filas("D3-lote-perecible", suave(35, 6), **base, moq=60, order_multiple=12, days_to_expiry=14),
        *_filas("D4-rs-lote", intermitente, **base, moq=50, order_multiple=10),
        *_filas("D5-fin-lote-perecible", suave(30, 6), **base, moq=40, order_multiple=8, days_to_expiry=28),
    ])
    frame["date"] = pd.to_datetime(frame["date"])
    return frame


def _lineas_de_pedido() -> pd.DataFrame:
    filas = []
    for i, f in enumerate(_semanas(30)[-8:]):
        prometida = f + pd.Timedelta(days=3)
        filas.append({
            "product_id": "D1-servicio", "ordered_qty": 20.0, "delivered_qty": 20.0 - (i % 4 == 0) * 5,
            "promised_date": prometida, "delivered_date": prometida + pd.Timedelta(days=(i % 3) - 1),
            "unit_price": 9.0,
        })
    frame = pd.DataFrame(filas)
    frame.attrs["service_note"] = "nota de servicio del archivo"
    return frame


def _calidad_de_lectura():
    from jobs.intake import IntakeQuality

    return IntakeQuality(
        n_raw=160, n_dropped_bad_date=3, n_dropped_bad_quantity=1, n_dropped_negative_quantity=2,
        synthesized=(("lead_time_days", 30),), n_canonical_rows=150,
    )


def _fin(semanas: int, *, n: int = 30) -> datetime.date:
    """Una fecha de fin a ``semanas`` del fin del historico (como la da ``intake.end_date_map``)."""
    return (_semanas(n)[-1] + pd.Timedelta(weeks=semanas)).date()


ESCENARIOS = {
    "cartera": lambda: io.run(
        _cartera(),
        service_levels={"A1-sq": 0.97},
        lead_time_stds={"A2-rs": 0.5},
        observed_fill_rates={"A5-lote": 0.80, "A1-sq": 0.99},
        on_hand_by_sku={"A1-sq": 15.0, "A5-lote": 400.0, "A6-fin": 3.0},
        on_order_by_sku={"A1-sq": 40.0, "A5-lote": 0.0},
        minimum_order_quantities={"A6-fin": 25.0},
        end_dates={"A6-fin": _fin(6), "A7-vencida": _fin(-2), "A8-rs-fin": _fin(4), "A1-sq": _fin(400)},
        position_note="posicion del archivo", horizon_note="fechas del archivo",
    ),
    "cartera_con_presupuesto": lambda: io.run(_cartera(), budget=600.0, holding_rate=0.3, order_cost=90.0),
    "cartera_por_clase": lambda: io.run(_cartera(), differentiate_by_class=True, service_level=0.9),
    "historia_corta": lambda: io.run(
        _corta(),
        on_hand_by_sku={"B1-cobertura": 4.0}, on_order_by_sku={"B1-cobertura": 1.0},
        end_dates={"B2-cobertura-fin": _fin(2, n=4)},
    ),
    "un_periodo": lambda: io.run(_un_periodo()),
    "ramas_de_la_revision": lambda: io.run(
        _ramas_de_la_revision(),
        order_lines=_lineas_de_pedido(), stockout_days={"D1-servicio": 3}, delivery_promise_days=2.0,
        intake_quality=_calidad_de_lectura(), intake_quality_threshold=0.1,
        period_freq="W-MON", oos_origins=2, min_periods=8,
        order_multiples={"D2-multiplo": 24.0}, end_dates={"D5-fin-lote-perecible": _fin(5)},
    ),
    "historia_corta_con_min_periods": lambda: io.run(_corta(), min_periods=3, oos_origins=1),
}


def _canonico(valor: object) -> object:
    if dataclasses.is_dataclass(valor) and not isinstance(valor, type):
        return {f.name: _canonico(getattr(valor, f.name)) for f in dataclasses.fields(valor)}
    if isinstance(valor, dict):
        return {str(k): _canonico(v) for k, v in sorted(valor.items(), key=lambda kv: str(kv[0]))}
    if isinstance(valor, (list, tuple)):
        return [_canonico(v) for v in valor]
    if isinstance(valor, (bool, np.bool_)):
        return bool(valor)
    if isinstance(valor, (int, np.integer)):
        return int(valor)
    if isinstance(valor, (float, np.floating)):
        x = float(valor)
        if math.isnan(x):
            return "NaN"
        if math.isinf(x):
            return "inf" if x > 0 else "-inf"
        return float(f"{x:.12g}")
    if valor is None or isinstance(valor, str):
        return valor
    if isinstance(valor, pd.DataFrame):
        return _canonico(valor.to_dict(orient="records"))
    if isinstance(valor, (pd.Timestamp, datetime.date)):
        return valor.isoformat()
    raise TypeError(f"la foto no sabe serializar {type(valor).__name__}: agregalo a _canonico")


def _texto(reporte) -> str:
    return json.dumps(_canonico(reporte), sort_keys=True, indent=1, ensure_ascii=True) + "\n"


@pytest.mark.parametrize("nombre", sorted(ESCENARIOS))
def test_el_reporte_sale_identico_a_la_foto(nombre):
    texto = _texto(ESCENARIOS[nombre]())
    foto = FOTOS / f"{nombre}.json"
    if REGRABAR:
        FOTOS.mkdir(parents=True, exist_ok=True)
        foto.write_text(texto, encoding="utf-8")
        pytest.skip(f"foto regrabada: {foto.name}")

    assert foto.exists(), f"falta la foto {foto}; grabala con KERN_REGRABAR_CARACTERIZACION=1"
    assert texto == foto.read_text(encoding="utf-8")


def test_la_foto_cubre_todas_las_ramas():
    """Control: una foto que no pasa por una rama no protege esa rama del refactor."""
    tipos, horizontes, vida_util = set(), set(), set()
    for construir in ESCENARIOS.values():
        for r in construir().recommendations:
            tipos.add(r.policy_kind)
            horizontes.add(r.horizon_verdict)
            vida_util.add(r.perishable_verdict)

    assert {"(s, Q)", "(R, S)", "provisional_cover", "insufficient_history", "skipped_zero_demand",
            "skipped_zero_cost"} <= tipos
    assert {"applied", "expired", "inert", "no_date"} <= {h for h in horizontes if h}
    assert {v for v in vida_util if v}, "ningun SKU paso por la vida util"


def test_la_foto_cubre_las_ramas_que_marco_la_revision():
    """Control del sexto y septimo escenario: si dejan de pasar por su rama, no la protegen."""
    reporte = ESCENARIOS["ramas_de_la_revision"]()
    por_sku = {r.product_id: r for r in reporte.recommendations}

    assert por_sku["D1-servicio"].realized_service.provenance == "observed"
    assert por_sku["D2-multiplo"].lot_rule and por_sku["D2-multiplo"].order_quantity_unconstrained is not None
    assert por_sku["D3-lote-perecible"].lot_rule and por_sku["D3-lote-perecible"].perishable_verdict
    assert por_sku["D4-rs-lote"].policy_kind == "(R, S)" and por_sku["D4-rs-lote"].lot_rule
    cadena = por_sku["D5-fin-lote-perecible"]
    assert cadena.order_quantity_unconstrained != cadena.order_quantity_before_horizon  # lote
    assert cadena.horizon_verdict == "applied"
    assert cadena.order_quantity_before_shelf_life is not None
    assert reporte.service_note and reporte.intake_quality is not None

    corta = ESCENARIOS["historia_corta_con_min_periods"]()
    assert {r.policy_kind for r in corta.recommendations} - {"provisional_cover"}, "min_periods no se uso"
