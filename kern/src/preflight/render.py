"""El informe del Pre-Flight en tres formatos: JSON (para otra maquina), Markdown y HTML.

El HTML es un solo archivo que se abre con doble clic: tema oscuro, sin fuentes, scripts ni
imagenes de afuera. Todo texto que viene del archivo del cliente (codigos, nombres) entra
escapado; en Markdown tambien la barra vertical, que si no partiria la tabla. Ningun formato
lleva la hora de la corrida: dos corridas del mismo archivo dan el mismo informe.
"""

from __future__ import annotations

import html
import json

from src.diag_institucional.monto_en_juego import NO_MEDIDO, Dato
from src.excel_twin import fmt_number
from src.planilla_mirror import STATE_ALERT, STATE_NOTE, STATE_OK
from src.preflight.hallazgos import (
    DIAS,
    DINERO,
    ERROR_MEDIDO,
    FRACCION,
    NO_EVALUADO,
    NO_SE_PUEDE_AFIRMAR,
    SIN_HALLAZGOS,
    Hallazgo,
    InformePreflight,
)

#: Cuantas lineas del contrafactual se dibujan. El JSON las lleva todas.
MAX_LINEAS = 200

_ESTADO = {STATE_OK: "sin hallazgos", STATE_NOTE: "aviso", STATE_ALERT: "alerta", NO_EVALUADO: "no evaluado"}
_VEREDICTO = {
    ERROR_MEDIDO: "Error medido: la política pide de más por estos datos",
    SIN_HALLAZGOS: "Sin hallazgos: todo se evaluó y nada se encontró",
    NO_SE_PUEDE_AFIRMAR: "No se puede afirmar: falta evaluar algo o hay hallazgos sin efecto medido",
}
_CHIP = {"medido": "medido", "declarado": "declarado", NO_MEDIDO: "no medido"}


def a_json(informe: InformePreflight) -> str:
    """El informe completo. ``allow_nan=False``: un ``nan`` que llegara aca es un defecto, y revienta."""
    return json.dumps(informe.to_dict(), ensure_ascii=False, sort_keys=True, indent=1, allow_nan=False) + "\n"


def valor(dato: Dato, unidad: str) -> str:
    """El numero como se lee, o ``no medido``. Plata con dos decimales a lo sumo; fraccion en %."""
    if dato.valor is None:
        return "no medido"
    if unidad == FRACCION:
        return f"{dato.valor * 100:.0f} %"
    if unidad == DIAS:
        return f"{fmt_number(dato.valor)} días"
    if unidad == DINERO:
        return fmt_number(round(dato.valor, 2))
    return fmt_number(dato.valor)


def _casos(h: Hallazgo) -> str:
    return "—" if not h.evaluado else f"{h.conteo} de {h.total}"


# -- Markdown --------------------------------------------------------------------------------


def _md(texto: object) -> str:
    return html.escape(str(texto), quote=False).replace("|", "\\|").replace("\n", " ")


def _md_hallazgo(h: Hallazgo) -> list[str]:
    partes = [f"### {h.clase} · {_md(h.nombre)} — {_ESTADO[h.estado]}", "", _md(h.detalle), ""]
    if h.metricas:
        partes += ["| Métrica | Valor | Chip |", "|---|---|---|"]
        partes += [f"| {_md(m.etiqueta)} | {valor(m.dato, m.unidad)} | {_CHIP[m.dato.chip]} |" for m in h.metricas]
        partes.append("")
    if h.muestras:
        partes += ["Ejemplos: " + ", ".join(f"`{_md(m)}`" for m in h.muestras), ""]
    return partes


def a_markdown(informe: InformePreflight) -> str:
    m = informe.medida
    lineas = [
        "# Pre-Flight · costo de la suciedad", "",
        f"**Veredicto:** {_VEREDICTO[informe.veredicto]}.", "",
        *[f"- {_md(motivo)}" for motivo in informe.motivos], "",
        f"**Política medida:** {_md(informe.politica)}", "",
        f"**Lo que pide de más por leer stock negativo:** {valor(m.unidades, 'unidades')} unidades; "
        f"capital {valor(m.capital_parcial, DINERO)} valorizado, {valor(m.capital_completo, DINERO)} completo.", "",
        "## Las siete clases", "", "| Clase | Defecto | Estado | Casos |", "|---|---|---|---|",
        *[f"| {h.clase} | {_md(h.nombre)} | {_ESTADO[h.estado]} | {_casos(h)} |" for h in informe.hallazgos], "",
    ]
    for h in informe.hallazgos:
        lineas += _md_hallazgo(h)
    if m.lineas:
        lineas += ["## Líneas con stock negativo", "",
                   "| Código | Stock | Pide tal cual | Pide con stock en 0 | De más | Capital |", "|---|---|---|---|---|---|"]
        lineas += [f"| {_md(ln.sku)} | {fmt_number(ln.stock)} | {fmt_number(ln.pedido_tal_cual)} | "
                   f"{fmt_number(ln.pedido_reparado)} | {fmt_number(ln.de_mas)} | {valor(ln.capital, DINERO)} |"
                   for ln in m.lineas[:MAX_LINEAS]]
        if len(m.lineas) > MAX_LINEAS:
            lineas.append(f"\n{len(m.lineas) - MAX_LINEAS} líneas más en el JSON.")
        lineas.append("")
    lineas += ["## Archivos leídos", "", "| Papel | Archivo | Filas | Huella SHA-256 | Nota |", "|---|---|---|---|---|"]
    lineas += [f"| {a.rol} | {_md(a.nombre)} | {a.filas} | `{a.sha256}` | {_md(a.nota)} |" for a in informe.archivos]
    lineas += ["", "## Parámetros", "", *[f"- `{k}` = {fmt_number(v)}" for k, v in informe.parametros], "",
               "## Lo que este informe no ve", "", *[f"- {_md(p)}" for p in informe.puntos_ciegos], ""]
    return "\n".join(lineas)


# -- HTML ------------------------------------------------------------------------------------

_CSS = """
:root { color-scheme: dark; --fondo: #0d1117; --panel: #161b22; --borde: #30363d; --texto: #e6edf3;
  --tenue: #9aa4b2; --ok: #3fb950; --aviso: #d29922; --alerta: #f85149; --gris: #8b949e; }
* { box-sizing: border-box; }
body { margin: 0; background: var(--fondo); color: var(--texto); line-height: 1.5;
  font: 15px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
main { max-width: 1080px; margin: 0 auto; padding: 24px 16px 48px; }
h1 { font-size: 22px; margin: 0 0 4px; } h2 { font-size: 17px; margin: 32px 0 8px; }
h3 { font-size: 15px; margin: 0 0 6px; }
p, li { color: var(--texto); } .tenue { color: var(--tenue); }
.panel { background: var(--panel); border: 1px solid var(--borde); border-radius: 8px; padding: 14px 16px;
  margin: 10px 0; }
.veredicto { border-left: 4px solid var(--gris); } .veredicto.error_medido { border-left-color: var(--alerta); }
.veredicto.sin_hallazgos { border-left-color: var(--ok); } .veredicto.no_se_puede_afirmar { border-left-color: var(--aviso); }
.estado { display: inline-block; font-size: 12px; padding: 1px 8px; border-radius: 10px; border: 1px solid; }
.ok { color: var(--ok); } .aviso { color: var(--aviso); } .alerta { color: var(--alerta); } .no_evaluado { color: var(--gris); }
table { width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; }
th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--borde); vertical-align: top; }
th { color: var(--tenue); font-weight: 600; font-size: 13px; }
td.num { text-align: right; white-space: nowrap; }
code { font-family: ui-monospace, "Cascadia Mono", Consolas, monospace; font-size: 13px; overflow-wrap: anywhere; }
.chip { font-size: 12px; color: var(--tenue); }
.tabla { overflow-x: auto; }
"""


def _h(texto: object) -> str:
    return html.escape(str(texto))


def _h_estado(estado: str) -> str:
    return f'<span class="estado {estado}">{_ESTADO[estado]}</span>'


def _h_hallazgo(h: Hallazgo) -> str:
    filas = "".join(f"<tr><td>{_h(m.etiqueta)}</td><td class=\"num\">{_h(valor(m.dato, m.unidad))}</td>"
                    f"<td class=\"chip\">{_CHIP[m.dato.chip]}</td></tr>" for m in h.metricas)
    tabla = f'<div class="tabla"><table><tbody>{filas}</tbody></table></div>' if filas else ""
    muestras = ("<p class=\"tenue\">Ejemplos: " + ", ".join(f"<code>{_h(m)}</code>" for m in h.muestras) + "</p>"
                if h.muestras else "")
    return (f'<section class="panel"><h3>{_h(h.clase)} · {_h(h.nombre)} {_h_estado(h.estado)}</h3>'
            f"<p>{_h(h.detalle)}</p>{tabla}{muestras}</section>")


def _h_lineas(informe: InformePreflight) -> str:
    lineas = informe.medida.lineas
    if not lineas:
        return ""
    filas = "".join(
        f"<tr><td><code>{_h(ln.sku)}</code></td><td class=\"num\">{fmt_number(ln.stock)}</td>"
        f"<td class=\"num\">{fmt_number(ln.pedido_tal_cual)}</td><td class=\"num\">{fmt_number(ln.pedido_reparado)}</td>"
        f"<td class=\"num\">{fmt_number(ln.de_mas)}</td><td class=\"num\">{_h(valor(ln.capital, DINERO))}</td></tr>"
        for ln in lineas[:MAX_LINEAS])
    resto = (f'<p class="tenue">{len(lineas) - MAX_LINEAS} líneas más en el JSON.</p>'
             if len(lineas) > MAX_LINEAS else "")
    return ("<h2>Líneas con stock negativo</h2><div class=\"tabla\"><table><thead><tr><th>Código</th><th>Stock</th>"
            "<th>Pide tal cual</th><th>Pide con stock en 0</th><th>De más</th><th>Capital</th></tr></thead>"
            f"<tbody>{filas}</tbody></table></div>{resto}")


def a_html(informe: InformePreflight) -> str:
    m = informe.medida
    motivos = "".join(f"<li>{_h(x)}</li>" for x in informe.motivos)
    clases = "".join(f"<tr><td>{_h(h.clase)}</td><td>{_h(h.nombre)}</td><td>{_h_estado(h.estado)}</td>"
                     f"<td class=\"num\">{_h(_casos(h))}</td></tr>" for h in informe.hallazgos)
    archivos = "".join(f"<tr><td>{_h(a.rol)}</td><td>{_h(a.nombre)}</td><td class=\"num\">{a.filas}</td>"
                       f"<td><code>{_h(a.sha256)}</code></td><td>{_h(a.nota)}</td></tr>" for a in informe.archivos)
    parametros = "".join(f"<li><code>{_h(k)}</code> = {_h(fmt_number(v))}</li>" for k, v in informe.parametros)
    ciegos = "".join(f"<li>{_h(p)}</li>" for p in informe.puntos_ciegos)
    cuerpo = (
        "<main><h1>Pre-Flight · costo de la suciedad</h1>"
        f'<p class="tenue">{_h(informe.politica)}</p>'
        f'<section class="panel veredicto {informe.veredicto}"><h2 style="margin-top:0">{_h(_VEREDICTO[informe.veredicto])}</h2>'
        f"<ul>{motivos}</ul>"
        f"<p>Lo que pide de más por leer stock negativo: <strong>{_h(valor(m.unidades, 'unidades'))}</strong> unidades; "
        f"capital <strong>{_h(valor(m.capital_parcial, DINERO))}</strong> valorizado, "
        f"<strong>{_h(valor(m.capital_completo, DINERO))}</strong> completo.</p></section>"
        "<h2>Las siete clases</h2><div class=\"tabla\"><table><thead><tr><th>Clase</th><th>Defecto</th><th>Estado</th>"
        f"<th>Casos</th></tr></thead><tbody>{clases}</tbody></table></div>"
        + "".join(_h_hallazgo(h) for h in informe.hallazgos)
        + _h_lineas(informe)
        + "<h2>Archivos leídos</h2><div class=\"tabla\"><table><thead><tr><th>Papel</th><th>Archivo</th><th>Filas</th>"
        f"<th>Huella SHA-256</th><th>Nota</th></tr></thead><tbody>{archivos}</tbody></table></div>"
        f"<h2>Parámetros</h2><ul>{parametros}</ul><h2>Lo que este informe no ve</h2><ul>{ciegos}</ul></main>"
    )
    return ("<!doctype html>\n<html lang=\"es\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            f"<title>Pre-Flight</title><style>{_CSS}</style></head><body>{cuerpo}</body></html>\n")
