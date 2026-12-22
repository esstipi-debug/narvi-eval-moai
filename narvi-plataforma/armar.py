#!/usr/bin/env python
"""Arma ``index.html`` a partir de ``fuentes/``, ``corrida.json`` y ``modulos.json``.

La página es un solo archivo que abre con doble clic, pero no se edita a mano: los estilos, los
guiones, la corrida congelada del módulo de inventario y los módulos del catálogo de Narvi viven
separados y este guion los junta.

Uso:
    python armar.py              # escribe index.html
    python armar.py --verificar  # no escribe: avisa si index.html quedó viejo
    python armar.py --publicar   # escribe publicada.html: la demo para claude.ai, sin repos ni licencias
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

AQUI = Path(__file__).resolve().parent
FUENTES = AQUI / "fuentes"
CORRIDA = AQUI / "corrida.json"
MODULOS = AQUI / "modulos.json"
#: Lo que cada ventana de módulo le dice a quien opera (lo leen también el cerebro y las pruebas).
TEXTOS_MODULOS = AQUI / "modulos_textos.json"
#: Muestras verificadas de los flujos de eventos de los módulos (``python leer_eventos.py``).
EVENTOS = AQUI / "eventos.json"
SALIDA = AQUI / "index.html"
#: La demo que va como página privada en claude.ai (``--publicar``). Se arma de las mismas fuentes y no se versiona.
SALIDA_PUBLICADA = AQUI / "publicada.html"
#: Lo del dueño que la demo no lleva: repos, visibilidad, licencias, modalidad y el texto del catálogo.
CAMPOS_DEL_DUENO = ("repo", "visibilidad", "licencia", "modalidad", "que_hace")
TITULO_PUBLICADA = "Narvi · Demo"

#: El orden importa: cada guion usa lo que dejaron los anteriores.
ORDEN_JS = ("base.js", "pildora.js", "esfera.js", "pico.js", "datos.js", "estilo.js", "ventanas.js",
            "repercusiones.js", "perspectivas.js", "mesa.js", "vistas.js", "escenas.js", "plataforma.js", "acciones.js",
            "chat.js", "vivo.js", "app.js")
#: Las hojas de estilo, en orden: la base, la del Ensayo y la de la mesa fija (estilos.css va cerca del tope de 800 líneas).
ORDEN_CSS = ("estilos.css", "escenas.css", "mesa.css")
MARCAS = ("/*@@ESTILOS@@*/", "/*@@DATOS@@*/", "/*@@GUIONES@@*/")


def incrustar(datos: dict) -> str:
    """Los datos como JSON apto para ir dentro de un ``<script>``.

    ``</`` se escapa para que ningún texto de Kern pueda cerrar la etiqueta desde adentro.
    """
    return json.dumps(datos, ensure_ascii=False, separators=(",", ":"), sort_keys=True).replace("</", "<\\/")


def para_publicar(modulos: dict) -> dict:
    """El catálogo sin lo del dueño: quien recibe el link ve cada módulo y su estado, no sus repos ni licencias."""
    salida = {
        "catalogo": {k: v for k, v in modulos["catalogo"].items() if k != "repo"},
        "modulos": [{k: v for k, v in m.items() if k not in CAMPOS_DEL_DUENO} for m in modulos["modulos"]],
    }
    if "portada" in modulos:
        salida["portada"] = modulos["portada"]
    return salida


def sin_esqueleto(html: str) -> str:
    """La demo para claude.ai: el visor pone su propio <html>, <head> y <body>, así que se sacan los de acá."""
    for patron in (r"<!doctype html>\s*", r"<html[^>]*>\s*", r"\s*</html>", r"<head>\s*", r"\s*</head>",
                   r"<body>\s*", r"\s*</body>", r'<meta charset="utf-8">\s*', r'<meta name="viewport"[^>]*>\s*'):
        html = re.sub(patron, "", html, count=1, flags=re.I)
    html = re.sub(r"<title>[^<]*</title>", f"<title>{TITULO_PUBLICADA}</title>", html, count=1)
    return re.sub(
        r'(<div\b[^>]*\bid="gd"[^>]*?)>',
        lambda m: m.group(1) if re.search(r'\blang\s*=', m.group(1)) else m.group(1) + ' lang="es">',
        html,
        count=1,
    )


def armar(fuentes: Path = FUENTES, corrida: Path = CORRIDA, modulos: Path = MODULOS, vivo: dict | None = None,
          publicar: bool = False, eventos: Path = EVENTOS) -> str:
    """La página entera. ``vivo`` lo pasa ``servir.py``: con él, la página sabe que puede pedir
    corridas nuevas; sin él (``index.html``, doble clic) es una foto y no llama a nadie. ``publicar``
    arma la demo para claude.ai: sin lo del dueño, abre en el Ensayo y sin esqueleto propio."""
    plantilla = (fuentes / "plantilla.html").read_text(encoding="utf-8")
    for marca in MARCAS:
        if plantilla.count(marca) != 1:
            raise ValueError(f"la plantilla debe traer {marca} exactamente una vez")
    estilos = "\n".join((fuentes / nombre).read_text(encoding="utf-8").rstrip() for nombre in ORDEN_CSS)
    datos = {"corrida": json.loads(corrida.read_text(encoding="utf-8")),
             "modulos": json.loads(modulos.read_text(encoding="utf-8"))}
    for clave, ruta in (("textos_modulos", TEXTOS_MODULOS), ("eventos", eventos)):
        if ruta.exists():
            datos[clave] = json.loads(ruta.read_text(encoding="utf-8"))
    if vivo is not None:
        datos["vivo"] = vivo
    if publicar:
        datos["modulos"] = para_publicar(datos["modulos"])
        datos["publicada"] = True
    guiones = "\n".join(
        f"<script>\n/* fuentes/{nombre} */\n{(fuentes / nombre).read_text(encoding='utf-8').rstrip()}\n</script>"
        for nombre in ORDEN_JS
    )
    html = (
        plantilla.replace(MARCAS[0], estilos)
        .replace(MARCAS[1], incrustar(datos))
        .replace(MARCAS[2], guiones)
    )
    return sin_esqueleto(html) if publicar else html


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--verificar", action="store_true", help="no escribe; falla si index.html no coincide con las fuentes")
    ap.add_argument("--publicar", action="store_true",
                    help="escribe publicada.html: la demo para claude.ai, sin repos ni licencias y abierta en el Ensayo")
    a = ap.parse_args()
    if a.publicar:
        demo = armar(publicar=True)
        SALIDA_PUBLICADA.write_text(demo, encoding="utf-8", newline="\n")
        print(f"{SALIDA_PUBLICADA.name}: {len(demo.splitlines())} líneas, {len(demo.encode('utf-8')) // 1024} KB")
        return 0
    html = armar()
    if a.verificar:
        actual = SALIDA.read_text(encoding="utf-8") if SALIDA.exists() else ""
        if actual != html:
            print("index.html no coincide con las fuentes: correr `python armar.py`", file=sys.stderr)
            return 1
        print("index.html coincide con las fuentes")
        return 0
    SALIDA.write_text(html, encoding="utf-8", newline="\n")
    print(f"{SALIDA.name}: {len(html.splitlines())} líneas, {len(html.encode('utf-8')) // 1024} KB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
