"""El informe del Pre-Flight en JSON, Markdown y HTML.

El HTML se abre con doble clic, sin servidor: un solo archivo, tema oscuro, sin fuentes ni
scripts de afuera, y todo texto que viene del archivo del cliente entra escapado.
"""

from __future__ import annotations

import json

from _preflight_ayuda import par

from src.preflight import NOMBRES, ORDEN, ArchivoLeido
from src.preflight.detectores import PlazoDeclarado
from src.preflight.informe import armar_informe
from src.preflight.render import a_html, a_json, a_markdown

_CODIGO_MALO = "<script>alert('x')</script>|=CMD"


def _informe():
    # El codigo malo tiene stock negativo: entra a la tabla de lineas, que es donde una barra rompe.
    pares = [par("A-1", -40.0, costo=3.0), par(_CODIGO_MALO, -10.0, costo=None), par("C-3", 0.0, costo=None)]
    return armar_informe(
        pares, politica="Regla de reposición del cockpit", parametros={"cover_periods": 8.0},
        archivos=[ArchivoLeido("stock", "stock<b>.csv", "ab" * 32, 3, "1 fila TOTAL descartada.")],
        codigos_maestro=["A-1"], plazos=[PlazoDeclarado("A-1", 0.0, "maestro")],
    )


def test_el_json_es_el_informe_y_no_tiene_nan():
    texto = a_json(_informe())

    assert json.loads(texto) == json.loads(json.dumps(_informe().to_dict(), allow_nan=False))
    assert "NaN" not in texto


def test_el_html_es_un_archivo_oscuro_y_autocontenido():
    html = a_html(_informe())

    assert html.lower().startswith("<!doctype html>")
    assert "color-scheme: dark" in html
    assert "http://" not in html and "https://" not in html
    assert "<script" not in html.lower()  # ni propio ni ajeno


def test_el_html_escapa_el_texto_del_cliente():
    html = a_html(_informe())

    assert "&lt;script&gt;" in html
    assert "stock&lt;b&gt;.csv" in html


def test_el_html_y_el_markdown_traen_las_siete_clases_y_el_veredicto():
    informe = _informe()
    html, md = a_html(informe), a_markdown(informe)

    for clase in ORDEN:
        assert NOMBRES[clase] in html and NOMBRES[clase] in md
    assert "no medido" in html and "no medido" in md
    assert "40" in md  # las unidades de mas


def test_el_markdown_no_se_rompe_con_un_codigo_con_barra():
    md = a_markdown(_informe())

    filas_de_tabla = [ln for ln in md.splitlines() if ln.startswith("|") and "script" in ln]
    assert filas_de_tabla and all("\\|" in ln for ln in filas_de_tabla)
    assert "<script" not in md
