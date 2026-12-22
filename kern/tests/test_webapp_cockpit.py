"""Las direcciones del Decision Cockpit (``webapp/cockpit.py``).

Flujo de una planilla en cuatro pasos: ingesta -> plan -> aprobacion T2 (y
deshacer) -> libro gemelo. Cada sesion vive en su carpeta, con una copia intacta
de la planilla (``original/``) y una copia de trabajo (``work/``) que es lo unico
que una aprobacion puede escribir.
"""

from __future__ import annotations

import hashlib
import inspect
import io
import os
import threading
import time

import pytest

pytest.importorskip("fastapi")
try:
    import python_multipart  # noqa: F401
except ImportError:
    pytest.importorskip("multipart")
from fastapi.testclient import TestClient  # noqa: E402
from openpyxl import Workbook, load_workbook  # noqa: E402

import webapp.app as host  # noqa: E402
from jobs import excel_replenishment_job as job  # noqa: E402
from src.connectors.excel import ExcelWritebackError  # noqa: E402
from webapp import cockpit  # noqa: E402
from webapp import cockpit_samples as samples  # noqa: E402

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@pytest.fixture
def client(tmp_path, monkeypatch):
    """Subidas y sesiones en carpetas de la prueba: las sesiones NO viven bajo lo que el servidor publica."""
    (tmp_path / "subidas").mkdir()
    monkeypatch.setattr(host, "JOBS_OUTPUT_DIR", tmp_path / "subidas")
    monkeypatch.setattr(cockpit, "SESSIONS_DIR", tmp_path / "sesiones")
    return TestClient(host.app)


def _intake(client, sample="repuestos"):
    r = client.post("/api/cockpit/intake", data={"sample": sample})
    assert r.status_code == 200, r.text
    return r.json()


def _solve(client, session, **extra):
    r = client.post("/api/cockpit/solve", json={"session": session, **extra})
    assert r.status_code == 200, r.text
    return r.json()


def _plan(client, sample="repuestos", **extra):
    return _solve(client, _intake(client, sample)["session"], **extra)


def _approve(client, plan, **extra):
    body = {"session": plan["session"], "changeset_key": plan["changeset"]["key"],
            "content_hash": plan["changeset"]["content_hash"], **extra}
    return client.post("/api/cockpit/approve-t2", json=body)


def _session(tmp_path, session):
    return tmp_path / "sesiones" / f"cockpit-{session}"


def _work(tmp_path, session, name="repuestos_muestra.xlsx"):
    return _session(tmp_path, session) / "work" / name


def _original(tmp_path, session, name="repuestos_muestra.xlsx"):
    return _session(tmp_path, session) / "original" / name


def _envejecer(carpeta, segundos):
    viejo = time.time() - segundos
    os.utime(carpeta, (viejo, viejo))


def _line(plan, sku):
    return next(ln for ln in plan["lines"] if ln["sku"] == sku)


def _xlsx_bytes(filas, encabezado=("Codigo", "Descripcion", "Stock", "Punto Reorden")):
    wb = Workbook()
    ws = wb.active
    ws.append(list(encabezado))
    for fila in filas:
        ws.append(list(fila))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _upload(client, name, data, mime=XLSX):
    return client.post("/api/cockpit/intake", files={"file": (name, data, mime)})


# ---- pagina y muestras ---------------------------------------------------------------


def test_la_pagina_del_cockpit_se_sirve(client):
    r = client.get("/cockpit")

    assert r.status_code == 200
    assert "Decision Cockpit" in r.text


def test_lista_las_muestras_y_el_estado_de_la_firma(client):
    datos = client.get("/api/cockpit/samples").json()

    assert [s["id"] for s in datos["samples"]] == ["repuestos", "trampas", "cobertura"]
    assert set(datos["signing"]) == {"configured", "unsigned_allowed"}
    assert datos["limits"]["financial_threshold"] == 50000.0


# ---- ingesta ---------------------------------------------------------------------------


def test_la_ingesta_de_una_muestra_abre_una_sesion_con_su_espejo(client):
    datos = _intake(client, "trampas")

    assert len(datos["session"]) == 32 and int(datos["session"], 16) >= 0
    assert (datos["source"], datos["mirror"]["sheet"]) == ("sample", "Inventario Bodega")
    controles = {c["key"]: c["count"] for c in datos["mirror"]["checks"]}
    assert (controles["filas_total"], controles["celdas_combinadas"]) == (1, 9)


def test_la_vista_previa_conserva_los_ceros_del_codigo(client):
    primera = _intake(client, "trampas")["preview"][0]

    assert (primera["sku"], primera["name"], primera["on_hand"]) == ("00412", "Motor trifásico 1/2 HP", 4.0)


def test_la_ingesta_de_un_archivo_subido_guarda_original_y_copia_de_trabajo(client, tmp_path):
    r = _upload(client, "mi planilla.xlsx", _xlsx_bytes([("A1", "Uno", 3, 10)]))

    assert r.status_code == 200, r.text
    sesion = r.json()["session"]
    assert r.json()["source"] == "upload"
    assert _original(tmp_path, sesion, "mi planilla.xlsx").read_bytes() == _work(
        tmp_path, sesion, "mi planilla.xlsx").read_bytes()


def test_un_nombre_de_archivo_con_ruta_se_reduce_a_su_nombre(client, tmp_path):
    r = _upload(client, "../../fuera.xlsx", _xlsx_bytes([("A1", "Uno", 3, 10)]))

    assert r.status_code == 200, r.text
    assert _original(tmp_path, r.json()["session"], "fuera.xlsx").exists()
    assert not (tmp_path.parent / "fuera.xlsx").exists()
    assert not (tmp_path / "fuera.xlsx").exists()


@pytest.mark.parametrize("cuerpo", [{}, {"sample": ""}])
def test_la_ingesta_sin_archivo_ni_muestra_es_un_error(client, cuerpo):
    assert client.post("/api/cockpit/intake", data=cuerpo).status_code == 400


def test_la_ingesta_con_archivo_y_muestra_a_la_vez_es_un_error(client):
    r = client.post("/api/cockpit/intake", data={"sample": "repuestos"},
                    files={"file": ("p.xlsx", _xlsx_bytes([("A1", "Uno", 3, 10)]), XLSX)})

    assert r.status_code == 400


def test_una_muestra_desconocida_no_existe(client):
    assert client.post("/api/cockpit/intake", data={"sample": "no-existe"}).status_code == 404


def test_un_csv_se_rechaza_con_el_mensaje_del_motor(client):
    r = _upload(client, "ventas.csv", b"sku,stock\nA1,3\n", "text/csv")

    assert r.status_code == 422
    assert ".csv" in r.json()["detail"]


def test_una_planilla_sin_columna_de_codigo_se_rechaza(client):
    r = _upload(client, "p.xlsx", _xlsx_bytes([(1, 2)], encabezado=("Algo", "Otra cosa")))

    assert r.status_code == 422


def test_una_ingesta_fallida_no_deja_una_sesion_en_disco(client, tmp_path):
    _upload(client, "ventas.csv", b"sku,stock\nA1,3\n", "text/csv")

    assert not list((tmp_path / "sesiones").glob("*"))
    assert list((tmp_path / "subidas").iterdir()) == []


def test_un_archivo_mas_grande_que_el_tope_se_rechaza(client, monkeypatch):
    monkeypatch.setattr(host, "MAX_UPLOAD_BYTES", 100)

    assert _upload(client, "p.xlsx", _xlsx_bytes([("A1", "Uno", 3, 10)])).status_code == 413


def test_una_planilla_con_demasiadas_filas_se_rechaza_sin_planificarla(client, tmp_path):
    wb = Workbook()
    ws = wb.active
    ws.append(["Codigo", "Stock", "Punto Reorden"])
    ws.append(["A1", 1, 10])
    ws["A150000"] = "una celda perdida muy abajo"
    buf = io.BytesIO()
    wb.save(buf)

    r = _upload(client, "larga.xlsx", buf.getvalue())

    assert r.status_code == 413
    assert "filas" in r.json()["detail"]
    assert not list((tmp_path / "sesiones").glob("*"))


def test_una_planilla_con_una_celda_perdida_muy_a_la_derecha_se_rechaza(client):
    wb = Workbook()
    ws = wb.active
    ws.append(["Codigo", "Stock", "Punto Reorden"])
    for i in range(200):
        ws.append([f"A{i}", 1, 10])
    ws["XFD2"] = "lejos"
    buf = io.BytesIO()
    wb.save(buf)

    r = _upload(client, "ancha.xlsx", buf.getvalue())

    assert r.status_code == 413
    assert "celdas" in r.json()["detail"]


def test_una_planilla_que_se_infla_demasiado_se_rechaza(client, monkeypatch):
    monkeypatch.setattr(cockpit, "MAX_UNCOMPRESSED_BYTES", 1000)

    assert _upload(client, "p.xlsx", _xlsx_bytes([("A1", "Uno", 3, 10)])).status_code == 413


def test_una_hoja_vacia_de_mas_no_impide_leer_la_planilla(client):
    wb = Workbook()
    ws = wb.active
    ws.append(["Codigo", "Stock", "Punto Reorden"])
    ws.append(["A1", 1, 10])
    wb.create_sheet("Hoja2")
    buf = io.BytesIO()
    wb.save(buf)

    assert _upload(client, "con_hoja_vacia.xlsx", buf.getvalue()).status_code == 200


def test_la_sesion_no_queda_bajo_la_carpeta_que_el_servidor_publica(client, tmp_path):
    sesion = _intake(client)["session"]

    assert _session(tmp_path, sesion).is_dir()
    assert list((tmp_path / "subidas").iterdir()) == []


def test_usar_una_sesion_la_mantiene_viva(client, tmp_path):
    sesion = _intake(client)["session"]
    _envejecer(_session(tmp_path, sesion), 2 * host.JOBS_TTL_SECONDS)

    _solve(client, sesion)  # usarla la refresca
    _intake(client, "trampas")  # la limpieza corre en cada ingesta

    assert _session(tmp_path, sesion).is_dir()


def test_una_sesion_ociosa_se_borra_en_la_siguiente_ingesta(client, tmp_path):
    sesion = _intake(client)["session"]
    _envejecer(_session(tmp_path, sesion), 2 * host.JOBS_TTL_SECONDS)

    _intake(client, "trampas")

    assert not _session(tmp_path, sesion).exists()
    assert client.post("/api/cockpit/solve", json={"session": sesion}).status_code == 404


def test_pasado_el_tope_de_sesiones_se_van_las_mas_viejas(client, tmp_path, monkeypatch):
    monkeypatch.setattr(cockpit, "MAX_SESSIONS", 2)
    primera = _intake(client)["session"]
    _envejecer(_session(tmp_path, primera), 60)
    segunda = _intake(client)["session"]
    _envejecer(_session(tmp_path, segunda), 30)

    _intake(client)  # la tercera: con tope de dos, sale la mas vieja

    assert not _session(tmp_path, primera).exists()
    assert _session(tmp_path, segunda).is_dir()
    assert len(list((tmp_path / "sesiones").iterdir())) == 2


# ---- plan ------------------------------------------------------------------------------


def test_el_plan_trae_una_linea_por_codigo_planificado(client):
    plan = _plan(client)

    assert len(plan["lines"]) == 12
    assert plan["mode"] == "reorder-point"


def test_la_bandeja_se_ordena_por_valor_del_pedido(client):
    plan = _plan(client)

    assert plan["exceptions"] == ["01004", "00319", "00122", "00777", "00412", "01250", "00455", "00560"]
    assert plan["ranking"]["basis"] == "valor"


def test_los_totales_del_plan_salen_de_las_lineas(client):
    totales = _plan(client)["totals"]

    assert (totales["n_restock"], totales["units"], totales["value"]) == (8, 717.0, 16108.0)


def test_cada_linea_trae_la_regla_con_sus_numeros(client):
    linea = _line(_plan(client), "00412")

    assert linea["evidence"]["conclusion"] == "Pedir 8"
    assert (linea["restock_qty"], linea["unit_cost"], linea["order_value"]) == (8.0, 185.0, 1480.0)
    assert linea["status"] == "pedir"


def test_una_linea_cubierta_por_el_transito_queda_en_banda(client):
    linea = _line(_plan(client), "01011")

    assert (linea["status"], linea["position"], linea["restock_qty"]) == ("en_banda", 295.0, 0.0)


def test_una_linea_sin_stock_se_marca(client):
    assert _line(_plan(client), "00777")["status"] == "sin_stock"


def test_el_cambio_preparado_separa_escrituras_y_celdas_guarda(client):
    cambio = _plan(client)["changeset"]

    assert cambio["key"].startswith("excel-replenish-") and len(cambio["content_hash"]) == 64
    assert cambio["risk_tier"] == "reversible"
    assert {"cell": "G1", "before": None, "after": "Pedir (Kern)"} in cambio["writes"]
    assert {"cell": "G2", "before": None, "after": 8.0} in cambio["writes"]
    assert {"cell": "C2", "value": 4} in cambio["guards"]


def test_los_codigos_sin_senal_se_listan_aparte(client):
    plan = _plan(client, "trampas")

    assert [(u["sku"], u["row"]) for u in plan["unplanned"]] == [("00130", 13)]
    assert "punto de reorden" in plan["unplanned"][0]["why"]
    assert (plan["totals"]["n_total_rows"], plan["totals"]["n_skipped_rows"]) == (1, 1)


def test_un_plan_sobre_el_umbral_no_se_puede_aprobar(client):
    plan = _plan(client, "cobertura")

    assert plan["escalation"]["escalated"] is True
    assert (plan["escalation"]["value"], plan["escalation"]["threshold"]) == (52396.0, 50000.0)
    assert plan["approvable"] is False and "umbral" in plan["blocked_reason"]


def test_los_parametros_cambian_el_plan(client):
    linea = _line(_plan(client, "cobertura", cover_periods=4), "EL-1001")

    assert (linea["target"], linea["restock_qty"]) == (12.0, 2.0)


@pytest.mark.parametrize("malo", [{"cover_periods": 0}, {"order_up_to_factor": -1}])
def test_un_parametro_fuera_de_rango_se_rechaza(client, malo):
    sesion = _intake(client)["session"]

    assert client.post("/api/cockpit/solve", json={"session": sesion, **malo}).status_code == 422


def test_el_umbral_financiero_lo_fija_el_servidor(client, monkeypatch):
    monkeypatch.setenv("KERN_COCKPIT_FINANCIAL_THRESHOLD", "10000")

    plan = _plan(client)

    assert (plan["escalation"]["escalated"], plan["escalation"]["threshold"]) == (True, 10000.0)
    assert plan["approvable"] is False


def test_quien_llama_no_puede_mandar_su_propio_umbral(client):
    sesion = _intake(client, "cobertura")["session"]

    r = client.post("/api/cockpit/solve", json={"session": sesion, "financial_threshold": 1e12})

    assert r.status_code == 422


def test_un_umbral_del_servidor_mal_escrito_no_deja_planificar(client, monkeypatch):
    monkeypatch.setenv("KERN_COCKPIT_FINANCIAL_THRESHOLD", "mucho")
    sesion = _intake(client)["session"]

    r = client.post("/api/cockpit/solve", json={"session": sesion})

    assert r.status_code == 503
    assert "KERN_COCKPIT_FINANCIAL_THRESHOLD" in r.json()["detail"]


def test_el_umbral_por_omision_es_el_del_motor():
    del_motor = inspect.signature(job.run).parameters["financial_threshold"].default

    assert cockpit.ENGINE_FINANCIAL_THRESHOLD == del_motor


def test_demasiados_ajustes_se_rechazan(client):
    sesion = _intake(client)["session"]
    muchos = {f"SKU-{i}": {"qty": 1} for i in range(cockpit.MAX_OVERRIDES + 1)}

    assert client.post("/api/cockpit/solve", json={"session": sesion, "overrides": muchos}).status_code == 422


def test_un_codigo_de_ajuste_demasiado_largo_se_rechaza(client):
    sesion = _intake(client)["session"]

    r = client.post("/api/cockpit/solve", json={"session": sesion, "overrides": {"X" * 300: {"qty": 1}}})

    assert r.status_code == 422


def test_si_la_copia_de_trabajo_desaparece_la_sesion_se_da_por_vencida(client, tmp_path):
    sesion = _intake(client)["session"]
    _work(tmp_path, sesion).unlink()

    r = client.post("/api/cockpit/solve", json={"session": sesion})

    assert r.status_code == 404
    assert str(tmp_path) not in r.text


def test_un_ajuste_humano_muestra_los_dos_numeros_y_el_motivo(client):
    sesion = _intake(client)["session"]
    base = _solve(client, sesion)

    plan = _solve(client, sesion, overrides={"00412": {"qty": 3, "reason": "proveedor cerrado"}})

    linea = _line(plan, "00412")
    assert (linea["restock_qty"], linea["engine_qty"], linea["overridden"]) == (3.0, 8.0, True)
    assert linea["reason"] == "proveedor cerrado"
    assert plan["changeset"]["key"] != base["changeset"]["key"]


def test_una_linea_excluida_sale_del_cambio_y_queda_en_la_bandeja(client):
    plan = _plan(client, overrides={"00412": {"qty": 0, "reason": "sin presupuesto"}})

    assert _line(plan, "00412")["status"] == "excluida"
    assert "00412" in plan["exceptions"]
    assert "G2" not in [w["cell"] for w in plan["changeset"]["writes"]]


def test_un_ajuste_sobre_un_codigo_que_no_esta_en_el_plan_se_rechaza(client):
    sesion = _intake(client)["session"]

    r = client.post("/api/cockpit/solve", json={"session": sesion, "overrides": {"NO-EXISTE": {"qty": 1}}})

    assert r.status_code == 422


@pytest.mark.parametrize("sesion", ["0" * 32, "no-es-una-sesion", "../../etc"])
def test_una_sesion_desconocida_no_existe(client, sesion):
    assert client.post("/api/cockpit/solve", json={"session": sesion}).status_code == 404


def test_sin_columna_de_costo_la_bandeja_se_ordena_por_unidades(client):
    sesion = _upload(client, "p.xlsx", _xlsx_bytes([("A1", "Uno", 3, 10), ("A2", "Dos", 1, 40)])).json()["session"]

    plan = _solve(client, sesion)

    assert plan["exceptions"] == ["A2", "A1"]
    assert plan["ranking"]["basis"] == "unidades"
    assert plan["totals"]["value"] is None


# ---- aprobacion T2 ---------------------------------------------------------------------


def test_aprobar_escribe_la_copia_de_trabajo_y_no_el_original(client, tmp_path):
    plan = _plan(client)

    r = _approve(client, plan)

    assert r.status_code == 200, r.text
    assert r.json()["status"] == "applied"
    hoja = load_workbook(_work(tmp_path, plan["session"])).active
    assert (hoja["G1"].value, hoja["G2"].value) == ("Pedir (Kern)", 8)
    assert load_workbook(_original(tmp_path, plan["session"])).active["G1"].value is None


def test_la_aprobacion_devuelve_la_clave_la_huella_y_la_ventana_para_deshacer(client):
    plan = _plan(client)

    datos = _approve(client, plan).json()

    assert (datos["key"], datos["content_hash"]) == (plan["changeset"]["key"], plan["changeset"]["content_hash"])
    assert (datos["writes"], datos["undo_window_seconds"]) == (9, 15)


def test_quien_aprueba_sin_autenticarse_queda_marcado_asi(client):
    datos = _approve(client, _plan(client), approved_by="Marta").json()

    assert (datos["approved_by"], datos["authenticated"]) == ("sin autenticar: Marta", False)


def test_sin_clave_de_firma_la_aprobacion_se_declara_de_prueba(client):
    assert _approve(client, _plan(client)).json()["signed"] is False


def test_con_clave_de_firma_la_aprobacion_va_firmada(client, monkeypatch):
    monkeypatch.delenv("LINCHPIN_ALLOW_UNSIGNED_APPROVALS")
    monkeypatch.setenv("LINCHPIN_APPROVAL_SECRET", "clave-local-de-prueba")

    datos = _approve(client, _plan(client)).json()

    assert datos["signed"] is True
    assert len(datos["signature"]) == 16 and int(datos["signature"], 16) >= 0


def test_sin_clave_y_sin_permiso_de_prueba_no_se_escribe_nada(client, tmp_path, monkeypatch):
    monkeypatch.delenv("LINCHPIN_ALLOW_UNSIGNED_APPROVALS")
    plan = _plan(client)

    r = _approve(client, plan)

    assert r.status_code == 503
    assert "LINCHPIN_APPROVAL_SECRET" in r.json()["detail"]
    assert load_workbook(_work(tmp_path, plan["session"])).active["G1"].value is None


def test_aprobar_un_plan_distinto_del_que_se_vio_se_rechaza(client, tmp_path):
    plan = _plan(client)
    plan["changeset"]["content_hash"] = "0" * 64

    r = _approve(client, plan)

    assert r.status_code == 409
    assert load_workbook(_work(tmp_path, plan["session"])).active["G1"].value is None


def test_si_la_planilla_cambio_despues_de_calcular_la_aprobacion_se_rechaza(client, tmp_path):
    plan = _plan(client)
    ruta = _work(tmp_path, plan["session"])
    wb = load_workbook(ruta)
    wb.active["C2"] = 1  # alguien cambio el stock entre el calculo y la firma
    wb.save(ruta)

    assert _approve(client, plan).status_code == 409


def test_un_plan_sobre_el_umbral_no_se_firma_en_el_cockpit(client, tmp_path):
    plan = _plan(client, "cobertura")

    r = _approve(client, plan)

    assert r.status_code == 409
    assert "Finanzas" in r.json()["detail"]
    assert load_workbook(_work(tmp_path, plan["session"], "plan_electrico.xlsx")).active["G2"].value is None


def test_aprobar_dos_veces_se_rechaza(client):
    plan = _plan(client)
    _approve(client, plan)

    assert _approve(client, plan).status_code == 409


def test_recalcular_con_un_plan_aplicado_se_rechaza(client):
    plan = _plan(client)
    _approve(client, plan)

    assert client.post("/api/cockpit/solve", json={"session": plan["session"]}).status_code == 409


def test_un_pedido_desde_otro_sitio_no_puede_aprobar(client):
    plan = _plan(client)
    body = {"session": plan["session"], "changeset_key": plan["changeset"]["key"],
            "content_hash": plan["changeset"]["content_hash"]}

    r = client.post("/api/cockpit/approve-t2", json=body, headers={"sec-fetch-site": "cross-site"})

    assert r.status_code == 403


def test_si_el_archivo_esta_abierto_la_aprobacion_falla_limpia(client, tmp_path, monkeypatch):
    import src.connectors.excel as conector

    plan = _plan(client)
    antes = _work(tmp_path, plan["session"]).read_bytes()

    def bloqueado(*_args, **_kwargs):
        raise PermissionError("archivo en uso")

    monkeypatch.setattr(conector.os, "replace", bloqueado)
    r = _approve(client, plan)
    monkeypatch.undo()

    assert r.status_code == 409
    assert "nothing was changed" in r.json()["detail"]
    assert _work(tmp_path, plan["session"]).read_bytes() == antes


def test_dos_pedidos_sobre_la_misma_sesion_no_se_pisan(client):
    plan = _plan(client)
    candado = cockpit._session_lock(plan["session"])
    resultado = {}

    candado.acquire()
    try:
        hilo = threading.Thread(target=lambda: resultado.update(respuesta=_approve(client, plan)))
        hilo.start()
        hilo.join(0.5)
        esperaba = hilo.is_alive()
    finally:
        candado.release()
    hilo.join(30)

    assert esperaba, "la aprobacion no espero el candado de la sesion"
    assert resultado["respuesta"].status_code == 200


def test_un_error_del_conector_no_muestra_rutas_del_servidor(tmp_path):
    error = ExcelWritebackError(f"workbook not found: {tmp_path / 'work' / 'p.xlsx'}")

    assert str(tmp_path) not in cockpit._public(error, tmp_path)


# ---- deshacer --------------------------------------------------------------------------


def test_deshacer_restaura_la_copia_de_trabajo(client, tmp_path):
    plan = _plan(client)
    _approve(client, plan)

    r = client.post("/api/cockpit/rollback", json={"session": plan["session"]})

    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["key"]) == ("rolled_back", plan["changeset"]["key"])
    hoja = load_workbook(_work(tmp_path, plan["session"])).active
    assert (hoja["G1"].value, hoja["G2"].value) == (None, None)


def test_despues_de_deshacer_se_puede_recalcular_y_aprobar_de_nuevo(client):
    plan = _plan(client)
    _approve(client, plan)
    client.post("/api/cockpit/rollback", json={"session": plan["session"]})

    otra_vez = _solve(client, plan["session"])

    assert otra_vez["changeset"]["key"] == plan["changeset"]["key"]
    assert _approve(client, otra_vez).status_code == 200


def test_deshacer_sin_nada_aplicado_se_rechaza(client):
    sesion = _intake(client)["session"]

    assert client.post("/api/cockpit/rollback", json={"session": sesion}).status_code == 409


def test_un_pedido_desde_otro_sitio_no_puede_deshacer(client):
    plan = _plan(client)
    _approve(client, plan)

    r = client.post("/api/cockpit/rollback", json={"session": plan["session"]},
                    headers={"sec-fetch-site": "cross-site"})

    assert r.status_code == 403


# ---- libro gemelo ----------------------------------------------------------------------


def _gemelo(client, sesion, **params):
    return client.get("/api/cockpit/export-twin", params={"session": sesion, **params})


def test_el_gemelo_se_descarga_con_su_nombre_y_su_huella(client):
    plan = _plan(client)

    r = _gemelo(client, plan["session"])

    assert r.status_code == 200
    assert r.headers["content-type"] == XLSX
    assert 'filename="repuestos_muestra.narvi.xlsx"' in r.headers["content-disposition"]
    assert r.headers["x-narvi-sha256"] == hashlib.sha256(r.content).hexdigest()


def test_el_gemelo_trae_la_hoja_original_mas_las_cuatro_narvi(client):
    wb = load_workbook(io.BytesIO(_gemelo(client, _plan(client)["session"]).content))

    assert wb.sheetnames == ["Stock", "Narvi_Datos", "Narvi_Propuesta", "Narvi_Calidad", "Narvi_Mapa"]


def test_el_gemelo_se_puede_pedir_antes_de_calcular_el_plan(client):
    assert _gemelo(client, _intake(client)["session"]).status_code == 200


def test_el_gemelo_lleva_los_parametros_y_ajustes_del_ultimo_plan(client):
    plan = _plan(client, order_up_to_factor=3, overrides={"00412": {"qty": 3, "reason": "proveedor cerrado"}})

    wb = load_workbook(io.BytesIO(_gemelo(client, plan["session"]).content))

    assert wb["Narvi_Mapa"]["B5"].value == 3.0
    propuesta = wb["Narvi_Propuesta"]
    fila = next(r for r in range(2, propuesta.max_row + 1) if propuesta[f"A{r}"].value == "00412")
    assert propuesta[f"J{fila}"].value == 3.0
    assert "proveedor cerrado" in propuesta[f"P{fila}"].value


def test_despues_de_aprobar_el_gemelo_dice_aprobado_y_la_hoja_original_sigue_intacta(client):
    plan = _plan(client)
    _approve(client, plan, approved_by="Marta")

    wb = load_workbook(io.BytesIO(_gemelo(client, plan["session"]).content))

    assert wb["Narvi_Propuesta"]["Q2"].value == "aprobado"
    assert wb["Stock"]["G1"].value is None
    valores = {fila[0].value: fila[1].value for fila in wb["Narvi_Mapa"].iter_rows() if fila[0].value}
    assert valores["aprobado_por"] == "sin autenticar: Marta"


def test_la_planilla_aplicada_solo_existe_despues_de_aprobar(client):
    plan = _plan(client)

    assert _gemelo(client, plan["session"], variant="aplicada").status_code == 409

    _approve(client, plan)
    r = _gemelo(client, plan["session"], variant="aplicada")

    assert r.status_code == 200
    assert 'filename="repuestos_muestra.aplicada.xlsx"' in r.headers["content-disposition"]
    assert load_workbook(io.BytesIO(r.content)).active["G2"].value == 8


def test_una_variante_desconocida_se_rechaza(client):
    assert _gemelo(client, _intake(client)["session"], variant="otra").status_code == 422


def test_si_el_gemelo_no_se_puede_escribir_falla_limpio(client, monkeypatch):
    import src.excel_twin as gemelo

    sesion = _plan(client)["session"]

    def bloqueado(*_args, **_kwargs):
        raise PermissionError("archivo en uso")

    monkeypatch.setattr(gemelo.os, "replace", bloqueado)
    r = _gemelo(client, sesion)
    monkeypatch.undo()

    assert r.status_code == 409
    assert "nothing was changed" in r.json()["detail"]


def test_el_gemelo_de_una_sesion_desconocida_no_existe(client):
    assert _gemelo(client, "0" * 32).status_code == 404


def test_un_nombre_con_acentos_viaja_codificado_en_la_cabecera(client):
    sesion = _upload(client, "inventário.xlsx", _xlsx_bytes([("A1", "Uno", 3, 10)])).json()["session"]

    cabecera = _gemelo(client, sesion).headers["content-disposition"]

    assert "filename*=utf-8''invent%C3%A1rio.narvi.xlsx" in cabecera


@pytest.mark.parametrize(
    ("nombre", "seguro"),
    [('pla"ni.xlsx', "pla_ni.xlsx"), ("a\r\nb.xlsx", "a__b.xlsx"), ("normal.xlsx", "normal.xlsx")],
)
def test_el_nombre_de_descarga_no_puede_romper_la_cabecera(nombre, seguro):
    assert cockpit._header_safe(nombre) == seguro


def test_las_muestras_del_cockpit_son_las_del_modulo(client):
    assert [s["title"] for s in client.get("/api/cockpit/samples").json()["samples"]] == [
        s.title for s in samples.SAMPLES]
