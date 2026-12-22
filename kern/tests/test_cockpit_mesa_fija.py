"""Norma UX Mesa fija por capas en Kern /cockpit:
- 3 caminos acotados por excepción + comparativo previo a firma
- Compuerta de acción con TTL = 120 s (nosilo_core.writeback.APPROVAL_TTL_SECONDS)
- Simulación en rama aislada (/api/cockpit/simulate) sin mutar la sesión base
- Tope de <= 800 líneas en fuentes y tests del cockpit
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

import webapp.app as host  # noqa: E402
from nosilo_core import writeback  # noqa: E402
from src.data_paths import STATE_PATHS  # noqa: E402
from webapp import cockpit, security  # noqa: E402

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def client(tmp_path, monkeypatch):
    (tmp_path / "subidas").mkdir()
    monkeypatch.setattr(host, "JOBS_OUTPUT_DIR", tmp_path / "subidas")
    monkeypatch.setattr(cockpit, "SESSIONS_DIR", tmp_path / "sesiones")
    monkeypatch.setenv(STATE_PATHS["cockpit_bitacora"].env, str(tmp_path / "bitacora.sqlite3"))
    return TestClient(host.app)


def _solve(client, sample="repuestos", **extra):
    ingesta = client.post("/api/cockpit/intake", data={"sample": sample})
    assert ingesta.status_code == 200, ingesta.text
    plan = client.post("/api/cockpit/solve", json={"session": ingesta.json()["session"], **extra})
    assert plan.status_code == 200, plan.text
    return plan.json()


def test_archivos_del_cockpit_no_superan_800_lineas():
    rutas = [
        REPO / "webapp" / "cockpit.py",
        REPO / "webapp" / "cockpit_plan.py",
        REPO / "webapp" / "cockpit_sim.py",
        REPO / "scripts" / "build_cockpit_page.py",
        REPO / "tests" / "test_cockpit_page.py",
        REPO / "tests" / "test_cockpit_mesa_fija.py",
        *(REPO / "webapp" / "cockpit_page").iterdir(),
    ]
    for ruta in rutas:
        lineas = len(ruta.read_text(encoding="utf-8").splitlines())
        assert lineas <= 800, f"{ruta.relative_to(REPO)} tiene {lineas} líneas (> 800)"


def test_cada_linea_del_plan_trae_tres_caminos_acotados(client):
    plan = _solve(client, "repuestos")

    assert plan["approval_ttl_seconds"] == writeback.APPROVAL_TTL_SECONDS == 120.0
    for linea in plan["lines"]:
        caminos = linea["paths"]
        assert len(caminos) == 3, linea["sku"]
        assert sum(1 for c in caminos if c["recommended"]) == 1, linea["sku"]
        if linea["engine_qty"] > 0:
            assert [c["id"] for c in caminos] == ["aplicar_motor", "cobertura_minima", "no_ahora"]
            assert caminos[0]["qty"] == linea["engine_qty"]
            assert 0 < caminos[1]["qty"] < linea["engine_qty"]
            assert caminos[2]["qty"] == 0.0
        else:
            assert [c["id"] for c in caminos] == ["mantener_banda", "reposicion_preventiva", "simular_rama"]


def test_comparativo_previo_a_firma_refleja_base_motor_y_ajustes(client):
    base = _solve(client, "repuestos")
    diff_base = base["comparative_diff"]

    assert [r["sku"] for r in diff_base["rows"]] == base["exceptions"]
    assert all(r["delta_qty"] == 0 for r in diff_base["rows"])
    assert diff_base["totals"]["n_writes"] == len(base["changeset"]["writes"])
    assert diff_base["totals"]["n_guards"] == len(base["changeset"]["guards"])

    ajustado = client.post(
        "/api/cockpit/solve",
        json={"session": base["session"], "overrides": {"00412": {"qty": 2, "reason": "Tope caja"}}},
    ).json()
    fila = next(r for r in ajustado["comparative_diff"]["rows"] if r["sku"] == "00412")
    assert (fila["engine_qty"], fila["proposed_qty"], fila["delta_qty"], fila["overridden"]) == (8.0, 2.0, -6.0, True)
    assert ajustado["comparative_diff"]["totals"]["delta_units"] == -6.0


def test_aprobacion_t2_respeta_ttl_de_120_segundos(client):
    plan = _solve(client, "repuestos")
    aprob = client.post(
        "/api/cockpit/approve-t2",
        json={
            "session": plan["session"],
            "changeset_key": plan["changeset"]["key"],
            "content_hash": plan["changeset"]["content_hash"],
            "approved_by": "Lucia",
        },
    )
    assert aprob.status_code == 200, aprob.text
    datos = aprob.json()
    ttl = (datetime.fromisoformat(datos["expires_at"]) - datetime.fromisoformat(datos["approved_at"])).total_seconds()
    assert ttl == pytest.approx(writeback.APPROVAL_TTL_SECONDS, abs=2.0)


def test_simulacion_en_rama_aislada_no_muta_sesion_ni_permite_firma(client, tmp_path):
    plan = _solve(client, "repuestos")
    sid = plan["session"]
    sesion_dir = tmp_path / "sesiones" / f"cockpit-{sid}"
    antes_json = (sesion_dir / "session.json").read_bytes()
    antes_work = hashlib.sha256((sesion_dir / "work" / "repuestos_muestra.xlsx").read_bytes()).hexdigest()

    sim = client.post(
        "/api/cockpit/simulate",
        json={"session": sid, "order_up_to_factor": 3.0, "overrides": {"00412": {"qty": 1, "reason": "Rama"}}},
    )
    assert sim.status_code == 200, sim.text
    rama = sim.json()
    assert rama["simulated"] is True
    assert rama["changeset"] is None
    assert rama["approvable"] is False
    assert "Rama aislada" in rama["blocked_reason"]
    assert rama["totals"]["units"] != plan["totals"]["units"]

    assert (sesion_dir / "session.json").read_bytes() == antes_json
    despues_work = hashlib.sha256((sesion_dir / "work" / "repuestos_muestra.xlsx").read_bytes()).hexdigest()
    assert despues_work == antes_work

    estado = client.get("/api/cockpit/session", params={"session": sid}).json()
    assert estado["plan"]["order_up_to_factor"] == 2.0
    assert estado["plan"]["overrides"] == {}


def test_simulacion_en_rama_funciona_aun_con_plan_base_aprobado_y_pide_clave(client, monkeypatch):
    plan = _solve(client, "repuestos")
    aprob = client.post(
        "/api/cockpit/approve-t2",
        json={
            "session": plan["session"],
            "changeset_key": plan["changeset"]["key"],
            "content_hash": plan["changeset"]["content_hash"],
        },
    )
    assert aprob.status_code == 200

    rama = client.post("/api/cockpit/simulate", json={"session": plan["session"], "order_up_to_factor": 3.5})
    assert rama.status_code == 200
    assert rama.json()["approvable"] is False
    assert client.get("/api/cockpit/session", params={"session": plan["session"]}).json()["decision"]["state"] == "aprobado"

    assert client.post("/api/cockpit/simulate", json={"session": "0" * 32}).status_code == 404

    monkeypatch.delenv("LINCHPIN_ALLOW_OPEN_API", raising=False)
    monkeypatch.setattr(security, "API_KEY", "s3cret")
    assert client.post("/api/cockpit/simulate", json={"session": plan["session"]}).status_code == 401
