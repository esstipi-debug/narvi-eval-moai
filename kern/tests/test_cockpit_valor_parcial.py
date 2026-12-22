"""Un plan con una linea que pide sin costo no se firma como "bajo el umbral financiero".

El valor del plan suma cantidad x costo de las lineas con costo. Si alguna linea pide y no tiene un
costo valido (vacio, cero o negativo), ese valor es una cota inferior: no alcanza para afirmar que
el plan esta bajo el umbral que separa la firma del cockpit de la de Finanzas (plan
``specs/004-preflight``, Tarea 8). Antes, esa linea valia $0 para el umbral y el plan se firmaba.
"""

from __future__ import annotations

import io

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402
from openpyxl import Workbook  # noqa: E402

import webapp.app as host  # noqa: E402
from webapp import cockpit  # noqa: E402

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
ENCABEZADO = ("Codigo", "Descripcion", "Stock", "Punto Reorden", "Costo")


@pytest.fixture
def client(tmp_path, monkeypatch):
    (tmp_path / "subidas").mkdir()
    monkeypatch.setattr(host, "JOBS_OUTPUT_DIR", tmp_path / "subidas")
    monkeypatch.setattr(cockpit, "SESSIONS_DIR", tmp_path / "sesiones")
    return TestClient(host.app)


def _plan(client, costos, **ajustes):
    libro = Workbook()
    hoja = libro.active
    hoja.append(list(ENCABEZADO))
    for i, costo in enumerate(costos, start=1):
        hoja.append([f"A{i}", f"Repuesto {i}", 2, 10, costo])  # 2 bajo el punto 10: pide 18
    buffer = io.BytesIO()
    libro.save(buffer)
    ingesta = client.post("/api/cockpit/intake", files={"file": ("p.xlsx", buffer.getvalue(), XLSX)})
    assert ingesta.status_code == 200, ingesta.text
    plan = client.post("/api/cockpit/solve", json={"session": ingesta.json()["session"], **ajustes})
    assert plan.status_code == 200, plan.text
    return plan.json()


def _aprobar(client, plan):
    return client.post("/api/cockpit/approve-t2", json={
        "session": plan["session"], "changeset_key": plan["changeset"]["key"],
        "content_hash": plan["changeset"]["content_hash"]})


@pytest.mark.parametrize("costo", [None, 0, -3])
def test_valor_parcial_no_certifica_bajo_umbral(client, costo):
    plan = _plan(client, [5.0, costo])

    assert plan["escalation"]["escalated"] is False  # lo valorizado (18 x 5 = 90) queda bajo el umbral
    assert plan["approvable"] is False
    assert "cota inferior" in plan["blocked_reason"] and "1 línea" in plan["blocked_reason"]
    assert plan["totals"]["lines_without_cost"] == 1
    respuesta = _aprobar(client, plan)
    assert respuesta.status_code == 409
    assert "cota inferior" in respuesta.json()["detail"]


def test_sin_ningun_costo_tampoco_se_firma(client):
    plan = _plan(client, [None, None])

    assert plan["totals"]["value"] is None and plan["approvable"] is False
    assert _aprobar(client, plan).status_code == 409


def test_con_todos_los_costos_se_firma_como_hoy(client):
    plan = _plan(client, [5.0, 7.0])

    assert plan["approvable"] is True and plan["blocked_reason"] == ""
    assert _aprobar(client, plan).status_code == 200


def test_excluir_la_linea_sin_costo_deja_firmar_el_resto(client):
    plan = _plan(client, [5.0, None], overrides={"A2": {"qty": 0, "reason": "sin costo en la planilla"}})

    assert plan["approvable"] is True and plan["totals"]["lines_without_cost"] == 0
    assert _aprobar(client, plan).status_code == 200
