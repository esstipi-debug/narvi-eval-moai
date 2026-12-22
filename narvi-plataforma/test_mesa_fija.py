"""Pruebas TDD y de contrato visual para la Mesa fija por capas (Capa 2)."""

from __future__ import annotations

import re
from pathlib import Path

import armar

AQUI = Path(__file__).resolve().parent
FUENTES = AQUI / "fuentes"
MONEDA = r"USD|CLP|US\$|€|\$\s?\d|\d\s*(?:pesos|dólares)\b"


def _fuente(nombre: str) -> str:
    return (FUENTES / nombre).read_text(encoding="utf-8")


def test_portada_abre_en_centro_y_demo_publicada_en_ensayo() -> None:
    vistas = _fuente("vistas.js")

    assert 'vista: N.publicada ? "ensayo" : "centro"' in vistas
    assert 'pestanas: ["centro", "ensayo", "evidencia", "registro", "plataforma", "procedencia"]' in vistas
    assert "Alertas de stock por semana" in vistas


def test_apoyo_secundario_inicia_cerrado_con_un_unico_disparador() -> None:
    plantilla = _fuente("plantilla.html")
    mesa_css = _fuente("mesa.css")

    assert 'id="gd" data-apoyo="cerrado"' in plantilla
    assert 'id="ask" aria-controls="chat" aria-expanded="false"' in plantilla
    assert "Consulta y simulación" in plantilla
    assert 'id="btn-nueva-rama"' in plantilla
    assert 'id="btn-volver-base"' in plantilla
    assert 'id="btn-cerrar-apoyo"' in plantilla
    assert '.gd[data-apoyo="cerrado"] .gd-gov { display: none; }' in mesa_css


def test_mesa_y_estilos_estan_registrados_y_en_tema_oscuro() -> None:
    assert "perspectivas.js" in armar.ORDEN_JS
    assert "mesa.js" in armar.ORDEN_JS
    assert "repercusiones.js" in armar.ORDEN_JS
    assert (
        armar.ORDEN_JS.index("ventanas.js")
        < armar.ORDEN_JS.index("repercusiones.js")
        < armar.ORDEN_JS.index("perspectivas.js")
        < armar.ORDEN_JS.index("mesa.js")
        < armar.ORDEN_JS.index("vistas.js")
    )
    assert "mesa.css" in armar.ORDEN_CSS

    mesa_css = _fuente("mesa.css")
    assert not re.search(r"#fff\b|#ffffff\b|color-scheme:\s*light|:\s*white\b", mesa_css, re.IGNORECASE)
    assert '.gd[data-apoyo="abierto"] .gd-ask--fab' in mesa_css


def test_mesa_js_implementa_proactivas_tres_caminos_y_ramas_sin_cascada() -> None:
    mesa_js = _fuente("mesa.js")
    datos_js = _fuente("datos.js")
    chat_js = _fuente("chat.js")

    assert "sobres: EV.sobres || []" in datos_js
    assert "function preguntasProactivas()" in mesa_js
    assert "function caminosDe(v)" in mesa_js
    assert "function simularRama(etiqueta, preguntaOpcional)" in mesa_js
    assert "Firmar en el Cockpit" in mesa_js
    assert "Este prototipo no firma." in mesa_js
    assert "VENTANAS.decision" not in mesa_js

    assert "function nuevaRama(foco)" in chat_js
    assert "function volverBase()" in chat_js

    for f in ("repercusiones.js", "perspectivas.js", "mesa.js", "mesa.css", "plantilla.html", "vistas.js", "chat.js", "app.js"):
        txt = _fuente(f)
        assert re.findall(MONEDA, txt) == [], f"fuga de moneda en {f}"
        assert not re.search(r"esstipi-debug|propietaria", txt), f"marca del dueño en {f}"


def test_repercusiones_y_ramificacion_en_tres_niveles() -> None:
    rep_js = _fuente("repercusiones.js")
    plantilla = _fuente("plantilla.html")

    assert "var MAX_NIVELES = 3;" in rep_js
    assert "function construirRepercusiones()" in rep_js
    assert "function barraRuta(" in rep_js
    assert "function ramasKern(v)" in rep_js
    assert "Ayer y sus repercusiones" in rep_js
    assert "Corrida simulada · cambio semanal" in rep_js
    assert "Sobres verificados · event-envelope/1" in rep_js
    assert "https://" not in rep_js and "http://" not in rep_js

    header = plantilla[plantilla.index("<header class=\"gd-top"):plantilla.index("</header>")]
    assert 'id="ask"' not in header
    assert 'class="gd-ask gd-ask--fab vidrio"' in plantilla


def test_html_armado_incluye_mesa_fija_sin_nan() -> None:
    html = (AQUI / "index.html").read_text(encoding="utf-8")

    assert "Ayer y sus repercusiones" in html
    assert "Ruta de análisis" in html
    assert "Preguntas ya respondidas en esta corrida" in html
    assert "Consulta y simulación" in html
    assert "Tres caminos acotados" in html
    assert not re.search(r"\bNaN\b", html)
    assert re.findall(MONEDA, re.sub(r'<script type="application/json" id="datos">.*?</script>', "", html, flags=re.S)) == []


def test_barra_de_perspectivas_y_botones_de_giro() -> None:
    persp_js = _fuente("perspectivas.js")
    mesa_js = _fuente("mesa.js")
    html = (AQUI / "index.html").read_text(encoding="utf-8")

    for clave in ('"firmas"', '"ayer"', '"preguntas"', '"tendencia"'):
        assert clave in persp_js, clave
    assert "function sugerenciasPara(" in persp_js
    assert "function renderBarraPerspectivas(" in persp_js
    assert "function renderSugerenciasPerspectiva(" in persp_js
    assert "https://" not in persp_js and "http://" not in persp_js
    assert "https://" not in mesa_js and "http://" not in mesa_js
    assert "renderBarraPerspectivas" in mesa_js and "renderSugerenciasPerspectiva" in mesa_js
    assert "renderFranjaRepercusiones" not in mesa_js
    assert "Para firmar hoy" in html and "Cambiar perspectiva" in html
