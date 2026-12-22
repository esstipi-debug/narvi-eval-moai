"""El cockpit deja en una bitacora durable cada aprobacion y cada deshacer.

La sesion del cockpit se borra a los 60 minutos y su registro con ella. Lo que queda, en
``STATE_PATHS["cockpit_bitacora"]`` (``src/data_paths.py``), son solo claves, huellas, quien y
cuando: ningun valor de la planilla, para que la sesion siga siendo efimera.
"""

from __future__ import annotations

import sqlite3

import pytest

pytest.importorskip("fastapi")
from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from openpyxl import load_workbook  # noqa: E402

import webapp.app as host  # noqa: E402
from nosilo_core.writeback_store import (  # noqa: E402
    TIPO_APLICADO,
    TIPO_DESHECHO,
    AppendOnlyJournal,
    SqliteAuditLedger,
)
from src.data_paths import STATE_PATHS, resolve_state_path  # noqa: E402
from webapp import cockpit  # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch):
    (tmp_path / "subidas").mkdir()
    monkeypatch.setattr(host, "JOBS_OUTPUT_DIR", tmp_path / "subidas")
    monkeypatch.setattr(cockpit, "SESSIONS_DIR", tmp_path / "sesiones")
    monkeypatch.setenv(STATE_PATHS["cockpit_bitacora"].env, str(tmp_path / "bitacora.sqlite3"))
    return TestClient(host.app)


def _aprobar_y_deshacer(client):
    session = client.post("/api/cockpit/intake", data={"sample": "repuestos"}).json()["session"]
    plan = client.post("/api/cockpit/solve", json={"session": session}).json()
    aprobado = client.post("/api/cockpit/approve-t2", json={
        "session": session, "changeset_key": plan["changeset"]["key"],
        "content_hash": plan["changeset"]["content_hash"], "approved_by": "Ana"})
    assert aprobado.status_code == 200, aprobado.text
    deshecho = client.post("/api/cockpit/rollback", json={"session": session})
    assert deshecho.status_code == 200, deshecho.text
    return session, plan["changeset"]


def test_aprobar_y_deshacer_dejan_dos_renglones_sin_valores_de_la_planilla(client, tmp_path):
    _session, cambio = _aprobar_y_deshacer(client)

    eventos = AppendOnlyJournal(resolve_state_path("cockpit_bitacora")).events()

    assert [e.tipo for e in eventos] == [TIPO_APLICADO, TIPO_DESHECHO]
    for evento in eventos:
        assert (evento.idempotency_key, evento.content_hash, evento.target) == (
            cambio["key"], cambio["content_hash"], "cockpit")
    assert eventos[0].actor == "sin autenticar: Ana"
    assert eventos[1].actor == "sin autenticar"
    valores = {str(w["after"]) for w in cambio["writes"]} | {str(g["value"]) for g in cambio["guards"]}
    for evento in eventos:
        assert not {evento.idempotency_key, evento.actor, evento.target} & valores


def test_el_registro_de_la_sesion_tambien_guarda_los_dos_renglones(client, tmp_path):
    session, _cambio = _aprobar_y_deshacer(client)

    ledger = SqliteAuditLedger(tmp_path / "sesiones" / f"cockpit-{session}" / "ledger.sqlite3")

    assert [e.tipo for e in ledger.events()] == [TIPO_APLICADO, TIPO_DESHECHO]
    assert ledger.verify_chain() == []


# -- si la bitacora no se puede escribir, la sesion no queda rota ----------------------------
#
# Revision final de la rama (2026-11-19): el renglon se escribia despues de la escritura
# irreversible y antes de guardar el estado. Con la bitacora caida, aprobar devolvia 500 con la
# copia escrita y la sesion en "propuesto" (un segundo approve aplicaba otra vez), y deshacer
# dejaba la sesion trabada.


def _sesion_con_plan(client):
    session = client.post("/api/cockpit/intake", data={"sample": "repuestos"}).json()["session"]
    plan = client.post("/api/cockpit/solve", json={"session": session}).json()
    return session, plan


def _aprobar(client, session, plan):
    return client.post("/api/cockpit/approve-t2", json={
        "session": session, "changeset_key": plan["changeset"]["key"],
        "content_hash": plan["changeset"]["content_hash"], "approved_by": "Ana"})


def _celdas_de_pedido(tmp_path, session, plan):
    hoja = load_workbook(tmp_path / "sesiones" / f"cockpit-{session}" / "work" / "repuestos_muestra.xlsx").active
    return [hoja[w["cell"]].value for w in plan["changeset"]["writes"]]


def _estado(tmp_path, session):
    return cockpit._read_state(tmp_path / "sesiones" / f"cockpit-{session}")["decision"]["state"]


def _renglones():
    return [e.tipo for e in AppendOnlyJournal(resolve_state_path("cockpit_bitacora")).events()]


def _disco_lleno(self):
    raise sqlite3.OperationalError("database or disk is full")


def test_sin_bitacora_aprobar_contesta_503_y_no_toca_nada(client, tmp_path, monkeypatch):
    session, plan = _sesion_con_plan(client)
    antes = _celdas_de_pedido(tmp_path, session, plan)
    monkeypatch.setenv(STATE_PATHS["cockpit_bitacora"].env, str(tmp_path))  # una carpeta: no abre

    respuesta = _aprobar(client, session, plan)

    assert respuesta.status_code == 503 and "bitácora" in respuesta.json()["detail"]
    assert _celdas_de_pedido(tmp_path, session, plan) == antes
    assert _estado(tmp_path, session) == cockpit.STATE_PROPOSED
    monkeypatch.setenv(STATE_PATHS["cockpit_bitacora"].env, str(tmp_path / "bitacora.sqlite3"))
    assert _aprobar(client, session, plan).status_code == 200  # con la bitacora de vuelta, se firma una vez
    assert _renglones() == [TIPO_APLICADO]


def test_sin_bitacora_deshacer_contesta_503_y_no_toca_nada(client, tmp_path, monkeypatch):
    session, plan = _sesion_con_plan(client)
    assert _aprobar(client, session, plan).status_code == 200
    aplicadas = _celdas_de_pedido(tmp_path, session, plan)
    monkeypatch.setenv(STATE_PATHS["cockpit_bitacora"].env, str(tmp_path))

    respuesta = client.post("/api/cockpit/rollback", json={"session": session})

    assert respuesta.status_code == 503 and "bitácora" in respuesta.json()["detail"]
    assert _celdas_de_pedido(tmp_path, session, plan) == aplicadas
    assert _estado(tmp_path, session) == cockpit.STATE_APPROVED
    monkeypatch.setenv(STATE_PATHS["cockpit_bitacora"].env, str(tmp_path / "bitacora.sqlite3"))
    assert client.post("/api/cockpit/rollback", json={"session": session}).status_code == 200
    assert _renglones() == [TIPO_APLICADO, TIPO_DESHECHO]


def test_si_la_bitacora_no_confirma_la_aprobacion_se_deshace(client, tmp_path, monkeypatch):
    session, plan = _sesion_con_plan(client)
    antes = _celdas_de_pedido(tmp_path, session, plan)

    with monkeypatch.context() as parche:
        parche.setattr(AppendOnlyJournal, "confirmar", _disco_lleno, raising=False)
        respuesta = _aprobar(client, session, plan)

    assert respuesta.status_code == 503 and "se deshizo" in respuesta.json()["detail"]
    assert _celdas_de_pedido(tmp_path, session, plan) == antes
    assert _estado(tmp_path, session) == cockpit.STATE_PROPOSED
    assert _renglones() == []
    assert _aprobar(client, session, plan).status_code == 200
    assert client.post("/api/cockpit/rollback", json={"session": session}).status_code == 200
    assert _renglones() == [TIPO_APLICADO, TIPO_DESHECHO]


def test_si_tampoco_se_puede_deshacer_la_sesion_queda_aplicada(client, tmp_path, monkeypatch):
    session, plan = _sesion_con_plan(client)

    def no_restaura(*_args, **_kwargs):
        raise HTTPException(status_code=409, detail="la copia de trabajo esta tomada")

    with monkeypatch.context() as parche:
        parche.setattr(AppendOnlyJournal, "confirmar", _disco_lleno, raising=False)
        parche.setattr(cockpit, "_restaurar", no_restaura, raising=False)
        respuesta = _aprobar(client, session, plan)

    assert respuesta.status_code == 503 and "no se pudo deshacer" in respuesta.json()["detail"]
    assert _estado(tmp_path, session) == cockpit.STATE_APPROVED  # la sesion dice lo que tiene la copia
    assert client.post("/api/cockpit/rollback", json={"session": session}).status_code == 200


def test_si_la_bitacora_no_confirma_el_deshacer_la_sesion_queda_deshecha(client, tmp_path, monkeypatch):
    session, plan = _sesion_con_plan(client)
    antes = _celdas_de_pedido(tmp_path, session, plan)
    assert _aprobar(client, session, plan).status_code == 200

    with monkeypatch.context() as parche:
        parche.setattr(AppendOnlyJournal, "confirmar", _disco_lleno, raising=False)
        respuesta = client.post("/api/cockpit/rollback", json={"session": session})

    assert respuesta.status_code == 503 and "se deshizo" in respuesta.json()["detail"]
    assert _celdas_de_pedido(tmp_path, session, plan) == antes
    assert _estado(tmp_path, session) == cockpit.STATE_UNDONE  # la sesion dice lo que tiene la copia
    assert client.post("/api/cockpit/solve", json={"session": session}).status_code == 200
    assert _renglones() == [TIPO_APLICADO]  # el renglon que falto lo dice la respuesta


def test_la_bitacora_del_cockpit_esta_en_el_registro_de_rutas():
    spec = STATE_PATHS["cockpit_bitacora"]

    assert (spec.env, spec.module) == ("LINCHPIN_COCKPIT_BITACORA_PATH", "webapp/cockpit.py")
