"""La pagina del cockpit es un solo archivo armado desde fuentes (``scripts/build_cockpit_page.py``).

``webapp/static/cockpit/index.html`` se abre tambien sin servidor. Para ese modo
lleva adentro una corrida real del motor, congelada. Estas pruebas cuidan tres
cosas: que el archivo publicado sea el que sale de las fuentes, que los numeros
congelados sigan siendo los que hoy devuelve el motor, y que la pagina no llame
a nadie de afuera.
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

import webapp.app as host  # noqa: E402
from webapp import cockpit  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
PAGE = REPO / "webapp" / "static" / "cockpit" / "index.html"


def _builder():
    spec = importlib.util.spec_from_file_location("build_cockpit_page", REPO / "scripts" / "build_cockpit_page.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def builder():
    return _builder()


@pytest.fixture(scope="module")
def page():
    return PAGE.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def snapshot(builder, page):
    return builder.read_snapshot(page)


def test_el_archivo_publicado_es_el_que_sale_de_las_fuentes(builder, page, snapshot):
    assert builder.build_page(snapshot) == page


def test_la_corrida_congelada_trae_las_tres_muestras(snapshot):
    assert sorted(snapshot["runs"]) == ["cobertura", "repuestos", "trampas"]
    assert snapshot["meta"]["kern_commit"]


@pytest.mark.parametrize("sample", ["repuestos", "trampas", "cobertura"])
def test_los_numeros_congelados_son_los_que_hoy_devuelve_el_motor(builder, snapshot, sample, tmp_path, monkeypatch):
    (tmp_path / "subidas").mkdir()
    monkeypatch.setattr(host, "JOBS_OUTPUT_DIR", tmp_path / "subidas")
    monkeypatch.setattr(cockpit, "SESSIONS_DIR", tmp_path / "sesiones")
    client = TestClient(host.app)

    fresco = builder.run_sample(client, sample)

    assert builder.stable(fresco) == builder.stable(snapshot["runs"][sample])


def test_la_corrida_congelada_guarda_una_aprobacion_y_un_deshacer_reales(snapshot):
    corrida = snapshot["runs"]["repuestos"]

    assert corrida["approve"]["status"] == "applied"
    assert corrida["rollback"]["status"] == "rolled_back"
    assert corrida["approve"]["key"] == corrida["solve"]["changeset"]["key"]


def test_un_plan_sobre_el_umbral_guarda_el_rechazo_real(snapshot):
    rechazo = snapshot["runs"]["cobertura"]["approve_error"]

    assert rechazo["status"] == 409
    assert "Finanzas" in rechazo["detail"]


def test_la_pagina_no_llama_a_nadie_de_afuera(page):
    urls = set(re.findall(r"https?://[^\s\"'<>)]+", page))

    assert urls <= {"http://www.w3.org/2000/svg"}
    assert "fonts.googleapis" not in page


def test_la_pagina_no_arma_html_con_texto_ajeno(page):
    assert "innerHTML" not in page
    assert "document.write" not in page


def test_la_pagina_no_cuenta_lineas_del_preflight(page):
    # Revision final (2026-11-19): "en N lineas" contaba tambien las lineas con 0 de mas. Los
    # numeros del Pre-Flight los pone el motor; la pagina no los deriva.
    assert "lineas.length" not in page


def test_los_datos_congelados_no_pueden_cerrar_su_etiqueta(page):
    cuerpo = page.split('<script id="narvi-snapshot" type="application/json">', 1)[1].split("</script>", 1)[0]

    assert "</" not in cuerpo
    assert json.loads(cuerpo.replace("<\\/", "</"))["runs"]


def test_la_pagina_declara_tema_oscuro_y_un_solo_titulo_principal(page):
    assert "color-scheme: dark" in page
    assert len(re.findall(r"<h1[\s>]", page)) == 1


def test_las_fuentes_del_cockpit_cumplen_tope_de_800_lineas():
    fuentes = sorted((REPO / "webapp" / "cockpit_page").iterdir())
    assert [p.name for p in fuentes] == [
        "cockpit.core.js",
        "cockpit.css",
        "cockpit.decision.js",
        "cockpit.views.js",
        "template.html",
    ]
    for ruta in [*fuentes, REPO / "scripts" / "build_cockpit_page.py"]:
        lineas = len(ruta.read_text(encoding="utf-8").splitlines())
        assert lineas <= 800, f"{ruta.name} tiene {lineas} líneas (> 800)"


def test_el_cockpit_cumple_norma_ux_mesa_fija_en_html(page):
    assert 'data-apoyo="cerrado"' in page
    assert 'id="apoyo-toggle"' in page
    assert 'aria-expanded="false"' in page
    assert "<aside" in page and 'id="apoyo-drawer"' in page
    assert 'id="intent-text"' not in page
    assert '"$ "' not in page
    assert "pre-sign-diff" in page
    assert "breadcrumbs" in page

