"""Compuerta del prototipo: la página es la que sale de las fuentes, de la corrida congelada y
del catálogo de Narvi.

No corre ningún módulo: mira lo que quedó escrito. Para volver a congelar la corrida,
``python congelar_corrida.py``; para volver a leer el catálogo, ``python leer_catalogo.py``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import armar

AQUI = Path(__file__).resolve().parent
FUENTES = AQUI / "fuentes"
HTML = (AQUI / "index.html").read_text(encoding="utf-8")
CORRIDA = json.loads((AQUI / "corrida.json").read_text(encoding="utf-8"))
MODULOS = json.loads((AQUI / "modulos.json").read_text(encoding="utf-8"))
TEXTOS = json.loads((AQUI / "modulos_textos.json").read_text(encoding="utf-8"))
BLOQUE = r'<script type="application/json" id="datos">(.*?)</script>'
NIVELES = {"T1", "T2", "T3"}
ESTADOS = {"IMPL", "IMPL_PARCIAL", "SPEC", "EN_CURSO"}
ESTILOS = ("noche", "grafito", "bosque")
#: Lo único que un pedido en camino puede decir: lo prometido, nunca la llegada real del simulador.
CAMPOS_PEDIDO = {"sku", "unidades", "proveedor", "pedido_en", "prometido_en", "semanas_para_lo_prometido", "vencido_semanas"}
#: Lo que se copia del informe del motor para cada pendiente. Igualdad estricta: un campo de dinero no entra.
CAMPOS_PROPUESTA = {
    "inventario": {"tipo", "politica", "estado_motor", "metodo", "pedir_ahora", "cantidad_ahora", "cantidad_lote", "hasta",
                   "punto_de_reorden", "stock_de_seguridad", "nivel_de_servicio", "lead_periodos", "posicion",
                   "en_camino_visto", "media_observada", "periodos_cubiertos", "periodos_de_historia"},
    "pronostico": {"tipo", "metodo", "cuadrante", "pronostico", "mase", "le_gana_al_ingenuo", "sesgo",
                   "periodos_de_historia", "politica_recomendada"},
    "exceso": {"tipo", "clasificacion", "accion", "en_mano", "cobertura_dias", "unidades_de_mas",
               "cobertura_objetivo_dias", "dias_para_muerto"},
}
CATEGORIAS_M5 = {"FOODS", "HOUSEHOLD", "HOBBIES"}
POLITICAS_DE_PRONOSTICO = {"auto_per_segment", "global_ses", "review_lumpy"}
CLAVES_DE_DINERO = {"costo", "costo_unitario", "valor_pedido", "precio", "unit_cost", "price", "investment",
                    "cycle_investment", "ss_investment", "provisional_investment", "lot_penalty_usd"}
MONEDA = r"USD|CLP|US\$|€|\$\s?\d|\d\s*(?:pesos|dólares)\b"
RESPUESTAS_DEL_ENSAYO = {"da", "da una parte", "no da"}


def claves(x) -> set:
    """Todas las claves de un JSON, a cualquier profundidad."""
    if isinstance(x, dict):
        return set(x) | set().union(*(claves(v) for v in x.values()))
    if isinstance(x, list):
        return set().union(*(claves(v) for v in x)) if x else set()
    return set()


def incrustados() -> dict:
    bloque = re.search(BLOQUE, HTML, flags=re.S)
    assert bloque, "la página no trae el bloque de datos"
    return json.loads(bloque.group(1).replace("<\\/", "</"))


def fuente(nombre: str) -> str:
    return (FUENTES / nombre).read_text(encoding="utf-8")


def test_la_pagina_es_la_que_sale_de_las_fuentes():
    # Arrange / Act
    esperado = armar.armar()

    # Assert
    assert HTML == esperado, "index.html se editó a mano o quedó viejo: correr `python armar.py`"


def test_los_datos_incrustados_son_la_corrida_y_el_catalogo():
    # Act
    datos = incrustados()

    # Assert: con doble clic la página no sabe de ningún servidor («vivo» lo pone solo servir.py)
    assert set(datos) == {"corrida", "modulos", "textos_modulos", "eventos"}
    assert datos["corrida"] == CORRIDA
    assert datos["modulos"] == MODULOS
    assert datos["textos_modulos"] == TEXTOS
    assert datos["eventos"] == json.loads((AQUI / "eventos.json").read_text(encoding="utf-8"))


def test_la_pagina_no_llama_a_otros_sitios():
    # Arrange: se sacan los datos, que pueden citar rutas en sus textos
    sin_datos = re.sub(BLOQUE, "", HTML, flags=re.S)

    # Act
    ajenas = re.findall(r"""(?:src|href)\s*=\s*["']https?:|url\(\s*["']?https?:|@import|XMLHttpRequest|WebSocket\(|sendBeacon""", sin_datos)
    llamadas = re.findall(r"fetch\((.{0,8})", sin_datos)

    # Assert: la única llamada es a su propio servidor, bajo /api/, y solo cuando la sirve servir.py
    assert ajenas == []
    assert llamadas and all(x.startswith('"/api/"') for x in llamadas), llamadas
    assert "if (!VIVO) return;" in fuente("vivo.js")


def test_la_corrida_dice_de_donde_sale():
    procedencia = CORRIDA["procedencia"]

    assert re.fullmatch(r"(?:[0-9a-f]{7,40}|eval-export)", procedencia["kern_commit"])
    assert procedencia["kern_intacto"] is True, "la corrida escribió dentro del repo del módulo"
    assert procedencia["modelo_de_lenguaje"].startswith("ninguno")
    assert procedencia["mundo"]["semilla"] is not None


def test_cada_alerta_tiene_su_registro_o_dice_por_que_no():
    registros = {r["evento"]: r for r in CORRIDA["registros"]}
    ruteo = {r["evento"]: r for r in CORRIDA["ruteo"]}

    for alerta in CORRIDA["alertas"]:
        fila = ruteo[alerta["id"]]
        if fila["estado"] == "ok":
            assert registros[alerta["id"]]["nivel"] in NIVELES
        else:
            assert fila.get("error"), f"{alerta['sku']}: sin registro y sin motivo"


def test_las_series_cubren_todas_las_semanas():
    semanas = len(CORRIDA["semanas"])

    assert len(CORRIDA["alertas_por_semana"]) == semanas
    assert len(CORRIDA["retraso"]["edad_plan_por_semana"]) == semanas
    for sku, serie in CORRIDA["series"].items():
        for clave, valores in serie.items():
            assert len(valores) == semanas, f"{sku}.{clave}"


def test_la_capa_de_retraso_no_inventa_edades():
    # Una fuente sin fecha en el estado dice «sin dato» (None); las demás, semanas enteras.
    for f in CORRIDA["retraso"]["fuentes"]:
        assert f["clave"] and f["nombre"] and f["nota"]
        edad = f["retraso_semanas"]
        assert edad is None or (isinstance(edad, int) and edad >= 0), f["clave"]
        assert (edad is None) == (f["semana"] is None), f["clave"]


def test_los_pedidos_en_camino_solo_dicen_lo_prometido():
    # La llegada real existe en el simulador y nadie la sabe en una operación: no se exporta.
    assert CORRIDA["en_camino"], "la corrida no trae pedidos en camino"
    for pedido in CORRIDA["en_camino"]:
        assert set(pedido) == CAMPOS_PEDIDO, pedido["sku"]


def test_los_modulos_salen_del_catalogo():
    nombres = [m["nombre"] for m in MODULOS["modulos"]]

    assert re.fullmatch(r"(?:[0-9a-f]{7,40}|eval-export)", MODULOS["catalogo"]["commit"])
    assert len(nombres) == len(set(nombres)) and "Kern" in nombres
    for m in MODULOS["modulos"]:
        assert m["estado"] in ESTADOS, m["nombre"]
        assert m["que_hace"], m["nombre"]


def test_cada_modulo_tiene_su_texto_de_operacion_sin_referencias_internas():
    # Hasta el 2026-11-22 la ventana copiaba el catálogo tal cual y la de FDS 2.0 mostraba rutas de archivos.
    textos = TEXTOS["modulos"]

    assert {m["nombre"] for m in MODULOS["modulos"]} <= set(textos)
    for nombre, t in textos.items():
        assert t["funcion"] and t["para_que"], nombre
        crudo = json.dumps(t, ensure_ascii=False)
        assert not re.search(r"[A-Z]:\\\\|\.md\b|src/|blueprint|IMPL|SPEC", crudo), nombre
    flujos = {f'{f["productor"]}/{f["flujo"]}' for f in json.loads((AQUI / "eventos.json").read_text(encoding="utf-8"))["flujos"]}
    assert {t["flujo"] for t in textos.values() if t.get("flujo")} <= flujos


def test_la_ventana_de_modulo_es_para_quien_opera_y_lo_del_dueno_va_a_procedencia():
    ventanas, vistas = fuente("ventanas.js"), fuente("vistas.js")
    cuerpo = ventanas[ventanas.index("function modulo(m)"):ventanas.index("// ---------- cruce")]

    for interno in ("m.repo", "m.licencia", "m.modalidad", "m.queHace"):
        assert interno not in cuerpo, interno
    assert "m.paraQue" in cuerpo and "Completaría acá" in cuerpo and "No es la operación de esta corrida" in cuerpo
    assert "Módulos del catálogo" in vistas and "x.licencia" in vistas


def test_pedir_un_modulo_lleva_a_procedencia_y_abre_su_ficha():
    """Elección del dueño del 2026-11-23 (opción A): pedir un módulo, por el guion o por Claude, lleva a
    Procedencia con la fila del módulo marcada y a la vista, y abre su ficha encima."""
    acciones, vistas, estilos = fuente("acciones.js"), fuente("vistas.js"), fuente("estilos.css")
    guion = acciones[acciones.index("var mod = moduloDe(n);"):acciones.index("if ((k = primera(n, PESTANAS)))")]
    claude = acciones[acciones.index('case "modulo":'):acciones.index('case "cruce":')]

    for tramo in (guion, claude):
        assert tramo.index("V.irAModulo(") < tramo.index("W.modulo(")
        assert "Te llevé a Procedencia" in tramo
    assert "function irAModulo(nombre)" in vistas and "irAModulo: irAModulo" in vistas
    assert 'tr.id = "proc-modulo"' in vistas and "scrollIntoView" in vistas
    assert 'if (vista !== "procedencia") estado.modulo = null;' in vistas
    assert "tr.fila-foco" in estilos
    assert "lleva a Procedencia, a la fila del módulo, y abre su ficha" in (AQUI / "cerebro.py").read_text(encoding="utf-8")


def test_el_pie_y_la_procedencia_dicen_cuando_responde_claude():
    chat, vistas = fuente("chat.js"), fuente("vistas.js")

    assert "Guion primero; si no entiende, Claude lee la corrida" in chat
    assert "Gobernanza: guion y Claude." in vistas and "nunca la llave" in vistas
    assert 'r.quien' in chat and '"Claude · lector"' in chat


def test_solo_dice_conectado_el_modulo_que_trae_datos():
    # Hoy trae datos un solo módulo; los demás se muestran con su estado del catálogo.
    assert len(re.findall(r"conectado:\s*true", fuente("datos.js"))) == 1


def test_estan_los_tres_estilos_oscuros_y_arranca_en_noche():
    # Arrange
    estilo, css = fuente("estilo.js"), fuente("estilos.css")
    cerebro_src = (AQUI / "cerebro.py").read_text(encoding="utf-8")

    # Assert: los tres estilos oscuros se pueden elegir; dos pisan los tokens de «noche», que es la base
    for k in ESTILOS:
        assert f'k: "{k}"' in estilo, k
    for k in ESTILOS[1:]:
        assert f'.gd[data-estilo="{k}"] {{' in css, k
    assert 'var actual = "noche"' in estilo
    # El cálido oscuro (2026-11-21) y el tema claro (Norma UX §4.5) quedan fuera.
    assert 'data-estilo="claro"' not in css
    assert "color-scheme: light" not in css
    assert "claro" not in estilo and "claro" not in fuente("acciones.js") and "claro" not in fuente("chat.js")
    assert "claro" not in cerebro_src
    for resto in ("data-tono", "btn-tono", "calido", "cálido oscuro\"", 'data-estilo="claro"'):
        assert resto not in HTML, resto


def test_no_hay_montos_con_moneda():
    # Los costos del mundo simulado no tienen moneda: ni la página ni el texto del motor que muestra.
    # Hasta el 2026-11-22 esta prueba miraba solo la página y el Detalle del Registro mostraba «($104)».
    sin_datos = re.sub(BLOQUE, "", HTML, flags=re.S)
    datos = json.dumps(CORRIDA, ensure_ascii=False)

    assert re.findall(MONEDA, sin_datos) == []
    assert re.findall(MONEDA, datos) == []


def test_la_corrida_no_trae_campos_de_dinero():
    assert claves(CORRIDA) & CLAVES_DE_DINERO == set()


def test_cada_pendiente_dice_que_propone_el_motor():
    pendientes = [r for r in CORRIDA["registros"] if r["estado"] == "pending"]

    assert pendientes, "la corrida no trae pendientes"
    for r in pendientes:
        p = r["propuesta"]
        assert p, f"{r['sku']}: el pendiente no dice qué propone"
        assert set(p) == CAMPOS_PROPUESTA[p["tipo"]], f"{r['sku']}: {sorted(set(p) ^ CAMPOS_PROPUESTA[p['tipo']])}"
        if p["tipo"] == "inventario":
            assert p["pedir_ahora"] in (True, False, None) and p["hasta"] is not None, r["sku"]
        elif p["tipo"] == "pronostico":
            assert p["politica_recomendada"] in POLITICAS_DE_PRONOSTICO, r["sku"]
        else:
            assert p["accion"] and p["clasificacion"] in {"excess", "dead", "healthy"}, r["sku"]


def test_la_demanda_dice_de_donde_sale():
    mundo, m5 = CORRIDA["procedencia"]["mundo"], CORRIDA["procedencia"]["m5"]

    assert mundo["demanda"] in {"m5", "sorteo"}
    if mundo["demanda"] == "sorteo":
        assert m5 is None
        return
    for clave in ("archivo", "tienda", "criterio", "desde", "hasta", "descripcion", "licencia"):
        assert m5[clave], clave
    assert "no comercial" in m5["licencia"], "M5 es solo para uso no comercial: la corrida tiene que decirlo"
    for s in CORRIDA["skus"]:
        assert s["m5"] and s["categoria"] in CATEGORIAS_M5, s["sku"]
    for sku, serie in CORRIDA["series"].items():
        assert all(x is not None and x >= 0 and float(x).is_integer() for x in serie["demanda"]), f"{sku}: la venta real es entera"


def test_el_ensayo_trae_las_dos_escenas_contestadas_por_el_motor():
    e, skus = CORRIDA["escenas"], {s["sku"] for s in CORRIDA["skus"]}
    atraso = {p["nombre"]: p["atraso_cuando_se_atrasa_semanas"] for p in CORRIDA["proveedores"]}

    assert set(e) == {"parametros", "promo", "compra", "campana"}
    assert e["promo"]["sku"] in skus and e["compra"]["sku"] in skus
    assert e["promo"]["con_atraso"]["atraso_semanas"] == atraso[e["promo"]["proveedor"]]
    for variante in ("sin_atraso", "con_atraso"):
        promo, compra = e["promo"][variante], e["compra"][variante]
        assert promo["respuesta"] in RESPUESTAS_DEL_ENSAYO
        assert promo["caminos"][0]["clave"] == "como_la_pidio"
        assert {"approve", "none"} <= {c["clave"] for c in compra["caminos"]}
        assert sum(c["recomendado"] for c in compra["caminos"]) == 1
        assert compra["freno"] == (compra["recomendado"] != "approve")


def test_la_pestana_ensayo_esta_en_la_pagina_y_dice_que_el_freno_no_bloquea():
    vistas, escenas_js, acciones = fuente("vistas.js"), fuente("escenas.js"), fuente("acciones.js")

    assert '"ensayo"' in vistas and "window.ENSAYO.vista()" in vistas
    assert "escenas.js" in armar.ORDEN_JS and "escenas.css" in armar.ORDEN_CSS
    assert "el freno no bloquea" in escenas_js and "Mundo simulado" in escenas_js
    # «compras» abre la Costura y «atraso» la capa de retraso: las escenas se miran antes
    cuerpo = acciones[acciones.index("function interpretar"):]
    assert cuerpo.index("escenaDe(n)") < cuerpo.index("// cómo cumplen los proveedores") < cuerpo.index("// capa de retraso")


def test_la_demo_publicada_no_trae_lo_del_dueno_y_abre_en_el_ensayo():
    # Arrange / Act
    html = armar.armar(publicar=True)
    datos = json.loads(re.search(BLOQUE, html, flags=re.S).group(1).replace("<\\/", "</"))

    # Assert: quien recibe el link ve cada módulo y su estado, no sus repos ni licencias
    assert datos["publicada"] is True and "vivo" not in datos
    assert claves(datos["modulos"]) & set(armar.CAMPOS_DEL_DUENO) == set()
    assert "repo" not in datos["modulos"]["catalogo"]
    assert "esstipi-debug" not in html and "propietaria" not in html
    # claude.ai pone su propio esqueleto y lee el título en los primeros 8 KB; preserva lang="es" en #gd
    assert not re.search(r"<!doctype|<html|</html>|<head>|<body", html, flags=re.I)
    assert re.search(r'<div\b[^>]*\bid="gd"[^>]*\blang="es"', html)
    assert f"<title>{armar.TITULO_PUBLICADA}</title>" in html[:8192]
    assert re.findall(MONEDA, re.sub(BLOQUE, "", html, flags=re.S)) == []
    assert 'N.publicada ? "ensayo"' in fuente("vistas.js") and "if (N.publicada)" in fuente("chat.js")


def test_la_evidencia_del_punto_de_reorden_es_stock_contra_punto():
    # La regla compara stock con punto de reorden (con la cobertura sobre el umbral): esa resta es
    # su evidencia. Hasta el 2026-11-22 se dibujaba la cobertura contra 7 días, que ya superaba.
    reorden = [a for a in CORRIDA["alertas"] if a["tipo"] == "rop_breach"]

    assert reorden, "la corrida no trae alertas de punto de reorden"
    for a in reorden:
        s = CORRIDA["series"][a["sku"]]
        assert s["stock"][-1] is not None and s["reorden"][-1] is not None, a["sku"]
        assert s["stock"][-1] <= s["reorden"][-1], f"{a['sku']}: la alerta no cumple su propia regla"
    assert re.search(r'a\.tipo === "rop_breach"\) margenReorden\(v, a\)', fuente("datos.js"))


def test_la_firma_se_ofrece_y_se_dice_que_el_prototipo_no_firma():
    for nombre in ("ventanas.js", "chat.js"):
        texto = fuente(nombre)
        assert "Firmar en el Cockpit" in texto and "Este prototipo no firma." in texto, nombre


def test_no_quedan_los_datos_de_muestra_de_la_primera_version():
    for resto in ("SKU-0412", "Proveedor P-07", "Datos de muestra", "Simular una alerta"):
        assert resto not in HTML


def test_ninguna_fuente_pasa_de_800_lineas():
    largos = {f.name: len(f.read_text(encoding="utf-8").splitlines()) for f in FUENTES.glob("*.*") if f.suffix in {".js", ".css", ".html"}}

    assert {n: c for n, c in largos.items() if c > 800} == {}


def test_portada_opcion_a_en_catalogo_y_demo_publicada():
    portada = MODULOS.get("portada")
    assert portada is not None
    assert portada["puerta_unica"] == {"marca": "Narvi", "modulo": "Plataforma"}
    assert len(portada["capacidades"]) == 4
    assert len(portada["roadmap_spec"]) == 2
    assert len(portada["vertical_aparte"]) == 0
    assert all(m.get("empaquetado") for m in MODULOS["modulos"])

    html = armar.armar(publicar=True)
    datos = json.loads(re.search(BLOQUE, html, flags=re.S).group(1).replace("<\\/", "</"))
    assert datos["modulos"]["portada"] == portada
    assert claves(datos["modulos"]) & set(armar.CAMPOS_DEL_DUENO) == set()


def test_accesibilidad_skip_link_registro_teclado_y_tokens():
    plantilla, vistas = fuente("plantilla.html"), fuente("vistas.js")
    estilos, escenas_css, mesa_css = fuente("estilos.css"), fuente("escenas.css"), fuente("mesa.css")

    # El skip link apunta al contenido principal visible (#stage), nunca al chat oculto (#q)
    assert 'class="skip" href="#stage"' in plantilla
    assert 'id="stage" tabindex="-1"' in plantilla
    assert 'href="#q"' not in plantilla and 'href="#q"' not in HTML

    # Las filas clicables de Registro soportan foco y Enter/Espacio; el filtro select mide >= 24 px
    reg_fn = vistas[vistas.index("function tabla("):vistas.index("function vRegistro(")]
    assert "tr.tabIndex = 0;" in reg_fn
    assert 'e.key === "Enter" || e.key === " "' in reg_fn
    assert re.search(r"\.filtro select\s*\{[^}]*min-height:\s*(?:2[4-9]|[3-9]\d)px", estilos)

    # Sin token indefinido --fg en escenas.css y con separación #dock/#ask en 1100-1260 px
    assert "var(--fg)" not in escenas_css
    assert "@media (min-width: 1100px) and (max-width: 1260px)" in mesa_css
