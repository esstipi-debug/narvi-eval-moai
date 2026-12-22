"""HTTP tests for the decision-support API (webapp/decisions.py)."""

import pytest

pytest.importorskip("fastapi")
try:
    import python_multipart  # noqa: F401
except ImportError:
    pytest.importorskip("multipart")
from fastapi.testclient import TestClient  # noqa: E402

from webapp.app import app  # noqa: E402

client = TestClient(app)

CARD_KEYS = {"titulo", "veredicto", "guardrails", "opciones", "por_que", "cita", "supuestos"}


def _assert_card(payload: dict) -> None:
    assert CARD_KEYS <= set(payload)
    assert payload["veredicto"]["nivel"] in {"verde", "amarillo", "rojo"}
    assert len(payload["opciones"]) >= 2
    assert sum(1 for o in payload["opciones"] if o["recommended"]) == 1


def test_capacidad_ok():
    r = client.post("/api/decide/capacidad", json={
        "entrada_unidades_dia": 400, "salida_unidades_dia": 400,
        "num_operarios": 5, "unidades_hora_operario": 25, "horas_turno": 8,
    })
    assert r.status_code == 200
    _assert_card(r.json())


def test_capacidad_pydantic_422_on_zero_operarios():
    r = client.post("/api/decide/capacidad", json={
        "entrada_unidades_dia": 400, "salida_unidades_dia": 400,
        "num_operarios": 0, "unidades_hora_operario": 25, "horas_turno": 8,
    })
    assert r.status_code == 422


def test_capacidad_engine_422_spanish_on_zero_load():
    # passes pydantic (>=0) but the engine rejects zero total load with a Spanish message
    r = client.post("/api/decide/capacidad", json={
        "entrada_unidades_dia": 0, "salida_unidades_dia": 0,
        "num_operarios": 1, "unidades_hora_operario": 1, "horas_turno": 1,
    })
    assert r.status_code == 422
    assert "al menos una unidad" in r.json()["detail"]


def test_negociacion_ok():
    r = client.post("/api/decide/negociacion", json={
        "costo_unitario": 60, "precio_venta": 100,
        "margen_minimo_pct": 0.3, "lead_time_actual_dias": 7,
    })
    assert r.status_code == 200
    _assert_card(r.json())


def test_proveedor_ok():
    r = client.post("/api/decide/proveedor", json={
        "actual_precio": 10, "actual_otif": 0.95, "actual_lead": 5, "actual_defectos": 0.01,
        "alt_precio": 12, "alt_otif": 0.85, "alt_lead": 8, "alt_defectos": 0.03,
    })
    assert r.status_code == 200
    _assert_card(r.json())


def test_inventario_ok():
    r = client.post("/api/decide/inventario", json={
        "demanda_media_periodo": 100, "demanda_std_periodo": 20, "lead_time_periodos": 2,
        "nivel_servicio": 0.95, "costo_unitario": 10, "costo_ordenar": 50, "holding_rate_anual": 0.25,
    })
    assert r.status_code == 200
    _assert_card(r.json())


def test_compra_ok():
    r = client.post("/api/decide/compra", json={
        "monto_compra": 5000, "inventario_actual_valor": 50000,
        "cogs_anual": 400000, "ventas_anual": 600000,
    })
    assert r.status_code == 200
    _assert_card(r.json())


def test_compra_with_lead_time_ok():
    r = client.post("/api/decide/compra", json={
        "monto_compra": 5000, "inventario_actual_valor": 50000,
        "cogs_anual": 400000, "ventas_anual": 600000, "lead_time_dias": 30})
    assert r.status_code == 200
    _assert_card(r.json())
    assert any(o["action"].startswith("status_quo:") for o in r.json()["opciones"])


def test_compra_monto_cero_422():
    r = client.post("/api/decide/compra", json={
        "monto_compra": 0, "inventario_actual_valor": 50000,
        "cogs_anual": 400000, "ventas_anual": 600000})
    assert r.status_code == 422
    assert "mayor que cero" in r.json()["detail"]


def test_compra_infinite_lead_time_422():
    # 1e309 es JSON valido y llega al motor como infinito.
    r = client.post("/api/decide/compra", headers={"content-type": "application/json"},
                    content='{"monto_compra": 5000, "inventario_actual_valor": 50000, '
                            '"cogs_anual": 400000, "ventas_anual": 600000, "lead_time_dias": 1e309}')
    assert r.status_code == 422


def test_liquidar_ok():
    r = client.post("/api/decide/liquidar", json={
        "unidades_excedente": 100, "costo_unitario": 20, "precio_actual": 50,
    })
    assert r.status_code == 200
    _assert_card(r.json())


def test_liquidar_with_operator_price_ok():
    r = client.post("/api/decide/liquidar", json={
        "unidades_excedente": 100, "costo_unitario": 20, "precio_actual": 50,
        "precio_propuesto": 30, "holding_rate_anual": 0.25, "meses_retencion": 6})
    assert r.status_code == 200
    _assert_card(r.json())
    assert any(o["action"].startswith("operator:") for o in r.json()["opciones"])


def test_decisiones_page_served():
    r = client.get("/decisiones")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]


def test_liquidar_operator_price_above_current_422():
    r = client.post("/api/decide/liquidar", json={
        "unidades_excedente": 100, "costo_unitario": 20, "precio_actual": 50,
        "precio_propuesto": 500})
    assert r.status_code == 422


def test_decisiones_page_requires_lead_time_for_purchase():
    # Sin plazo no se mide el costo de no comprar (R2): el cockpit lo pide siempre.
    html = client.get("/decisiones").text
    inicio = html.index('{ name: "lead_time_dias"')
    campo = html[inicio:html.index("}", inicio)]
    assert "opt: true" not in campo


def test_decisiones_page_has_operator_fields_and_badges():
    html = client.get("/decisiones").text
    for needle in ("lead_time_dias", "precio_propuesto", "holding_rate_anual",
                   "meses_retencion", "Tu jugada", "No hacer nada", "o-trade"):
        assert needle in html


def test_campana_ok():
    r = client.post("/api/decide/campana", json={
        "unidades_campana": 5000, "dias_al_lanzamiento": 28, "en_estante": 2600,
        "en_camino": 2000, "eta_en_camino": 21, "reservado_contrato": 600,
        "plazo_normal": 42, "plazo_aereo": 10, "dias_campana": 28,
        "precio": 100, "costo_producto": 55, "flete_normal": 5, "pauta": 60000, "prima_aereo": 30,
    })
    assert r.status_code == 200
    data = r.json()
    _assert_card(data)
    assert data["supuestos"]["ledger_balanceado"] is True
    assert data["supuestos"]["aereo_debitado_marketing"] == pytest.approx(30000.0)


def test_campana_reserved_gt_stock_422():
    r = client.post("/api/decide/campana", json={
        "unidades_campana": 100, "dias_al_lanzamiento": 7,
        "en_estante": 50, "reservado_contrato": 60,
    })
    assert r.status_code == 422
    assert "reservado_contrato" in r.json()["detail"]


def test_promo_tronco_completo_y_degradacion_honesta():
    r_full = client.post("/api/decide/promo-tronco", json={
        "sku": "SKU-1", "on_hand": 100, "daily_demand": 10, "promo_lift_pct": 0.5,
        "on_order": 0, "lead_time_p90_days": 20, "unit_cost": 40, "list_price": 100,
    })
    assert r_full.status_code == 200
    full = r_full.json()
    assert full["overall_status"] in {"PASSED", "VIOLATIONS", "NOT_EVALUABLE"}
    assert full["verdicts"]["L2_TIEMPO_COBERTURA"]["status"] in {"VIOLATIONS", "PASSED"}
    assert len(full["sha256_inputs"]) == 64
    assert full["conservation_delta_e6"] == 0

    r_min = client.post("/api/decide/promo-tronco", json={
        "sku": "SKU-1", "on_hand": 100, "daily_demand": 10, "promo_lift_pct": 0.5,
    })
    assert r_min.status_code == 200
    degraded = r_min.json()
    assert degraded["verdicts"]["L2_TIEMPO_COBERTURA"]["status"] == "NOT_EVALUABLE"
    assert degraded["conservation_delta_e6"] == 0


def test_decisiones_page_has_campana_tab():
    html = client.get("/decisiones").text
    assert "Lanzar campaña" in html
    assert "unidades_campana" in html
