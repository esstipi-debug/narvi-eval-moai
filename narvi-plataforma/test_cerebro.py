"""El cerebro de Gobernanza con un Claude falso: no gasta crédito ni necesita el SDK.

Fija lo que se le prometió al dueño: la llave sale de su propia variable, Claude no hace cuentas (una
cifra que no está en los datos no llega a la pantalla), fuera de límites dice el texto acordado, las
acciones son de una lista cerrada y sobre cosas que existen, y hay un tope de gasto por día.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import cerebro
import egress_guard

AQUI = Path(__file__).resolve().parent
CORRIDA = AQUI / "corrida.json"
DINERO = {"costo", "costo_unitario", "valor_pedido", "precio", "unit_cost", "price", "investment"}
LLAVE = "sk-ant-de-mentira-que-nunca-debe-salir"


def claves(x) -> set:
    if isinstance(x, dict):
        return set(x) | set().union(*(claves(v) for v in x.values()))
    if isinstance(x, list):
        return set().union(*(claves(v) for v in x)) if x else set()
    return set()


def respuesta(cuerpo, stop="end_turn", uso=(1000, 200, 0, 8000), modelo="claude-opus-5-5"):
    texto = cuerpo if isinstance(cuerpo, str) else json.dumps(cuerpo, ensure_ascii=False)
    entrada, salida, escrita, leida = uso
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=texto)], stop_reason=stop, model=modelo,
                           usage=SimpleNamespace(input_tokens=entrada, output_tokens=salida,
                                                 cache_creation_input_tokens=escrita, cache_read_input_tokens=leida))


class ClienteFalso:
    def __init__(self, *respuestas):
        self.pedidos, self._respuestas = [], list(respuestas)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._crear))

    def _crear(self, **pedido):
        self.pedidos.append(pedido)
        return self._respuestas.pop(0)


def nuevo(tmp_path, *respuestas, tope=2.0):
    cliente = ClienteFalso(*respuestas)
    return cerebro.Cerebro(llave=LLAVE, cliente=cliente, carpeta=tmp_path, tope_usd=tope, entorno={}, registro=False,
                           archivo=None), cliente


def bien(texto, accion=("ninguna", "")):
    return {"dentro_de_limites": True, "respuesta": texto, "accion": {"tipo": accion[0], "argumento": accion[1]}}


# ---------- la llave ----------
def test_la_llave_sale_de_su_propia_variable_y_no_de_la_de_kern():
    assert cerebro.leer_llave({"ANTHROPIC_API_KEY": "la-de-kern"}, registro=False, archivo=None) is None
    assert cerebro.leer_llave({cerebro.VARIABLE_LLAVE: " la-mia "}, registro=False, archivo=None) == "la-mia"


def test_la_llave_pegada_en_el_archivo_vale_con_comillas_o_sin_ellas(tmp_path):
    archivo = tmp_path / "local.env"
    casos = {
        "NARVI_ANTHROPIC_API_KEY=sk-ant-uno": "sk-ant-uno",
        'NARVI_ANTHROPIC_API_KEY="sk-ant-dos"': "sk-ant-dos",
        "NARVI_ANTHROPIC_API_KEY = 'sk-ant-tres' ": "sk-ant-tres",
        "﻿# comentario\nsk-ant-cuatro": "sk-ant-cuatro",           # pegada sola, guardada por el Bloc de notas
        "NARVI_ANTHROPIC_API_KEY=": None,                              # la plantilla tal cual
        "NARVI_ANTHROPIC_API_KEY=<tu llave>": None,                    # el ejemplo sin reemplazar
        "#   NARVI_ANTHROPIC_API_KEY=sk-ant-del-ejemplo": None,         # el ejemplo comentado
    }
    for contenido, esperado in casos.items():
        archivo.write_text(contenido, encoding="utf-8")
        assert cerebro.leer_llave({}, registro=False, archivo=archivo) == esperado, contenido


def test_la_plantilla_de_la_llave_esta_vacia_y_git_la_ignora():
    assert cerebro.ARCHIVO_LLAVE is None
    ignorados = (AQUI / ".gitignore").read_text(encoding="utf-8").splitlines()

    assert ".env*" in ignorados


def test_el_cliente_va_a_la_api_de_anthropic_aunque_el_entorno_traiga_otra_direccion(tmp_path):
    # La app de Claude Code le pasa ANTHROPIC_BASE_URL a lo que lanza; el SDK la usaría en vez de la API.
    c = cerebro.Cerebro(llave=LLAVE, carpeta=tmp_path, entorno={"ANTHROPIC_BASE_URL": "http://127.0.0.1:9/interna"}, registro=False,
                        archivo=None)

    assert c.opciones_cliente()["base_url"] == "https://api.anthropic.com"
    assert c.opciones_cliente()["api_key"] == LLAVE


def test_sin_llave_no_esta_disponible_y_dice_que_falta(tmp_path):
    c = cerebro.Cerebro(cliente=ClienteFalso(), carpeta=tmp_path, entorno={}, registro=False, archivo=None)

    est = c.estado()

    assert est["disponible"] is False and cerebro.VARIABLE_LLAVE in est["motivo"]
    assert c.preguntar("hola", [], CORRIDA)["fuente"] == "error"


# ---------- los datos que lee ----------
def test_los_datos_no_traen_dinero_ni_sellos_ni_rutas_internas():
    datos = cerebro.datos_desde_archivos(CORRIDA)
    texto = json.dumps(datos, ensure_ascii=False)

    assert claves(datos) & DINERO == set()
    assert "firma" not in claves(datos["eventos_de_muestra"])
    assert (chr(67) + ":\\") not in texto and ".md" not in texto
    assert datos["resumen"]["alertas"] == len(datos["alertas"])
    assert {m["nombre"] for m in datos["modulos"]} >= {"Kern", "Costura de compras"}


def test_claude_lee_el_ensayo_y_puede_abrirlo_pero_solo_con_la_lista_cerrada():
    datos = cerebro.datos_desde_archivos(CORRIDA)

    assert datos["escenas"]["promo"]["sku"] and datos["escenas"]["compra"]["sku"]
    assert cerebro.accion_valida({"tipo": "escena", "argumento": "Promo"}, datos) == {"tipo": "escena", "argumento": "promo"}
    assert cerebro.accion_valida({"tipo": "escena", "argumento": "atraso"}, datos)["argumento"] == "atraso"
    assert cerebro.accion_valida({"tipo": "escena", "argumento": "liquidar"}, datos) is None
    assert cerebro.accion_valida({"tipo": "escena", "argumento": "promo"}, {**datos, "escenas": None}) is None
    assert cerebro.accion_valida({"tipo": "pestana", "argumento": "Ensayo"}, datos)["argumento"] == "ensayo"


def test_las_cifras_del_ensayo_pasan_la_revision(tmp_path):
    e = cerebro.datos_desde_archivos(CORRIDA)["escenas"]["promo"]
    x = e["con_atraso"]
    texto = (f"Con el atraso del proveedor, la promo de {e['sku']} {x['respuesta']}: faltan "
             f"{str(x['faltan_u']).replace('.', ',')} u y una compra nueva tarda {x['compra_nueva_dias']} días.")
    c, _ = nuevo(tmp_path, respuesta(bien(texto, ("escena", "atraso"))))

    r = c.preguntar("¿y si el proveedor se atrasa?", [], CORRIDA)

    assert r["bloqueada"] is False and r["respuesta"] == texto
    assert r["accion"] == {"tipo": "escena", "argumento": "atraso"}


def test_el_pedido_va_a_sonnet_con_esfuerzo_medio_cache_y_forma_fija(tmp_path):
    c, cliente = nuevo(tmp_path, respuesta(bien("Hola.")))

    c.preguntar("¿qué tal?", [], CORRIDA)
    pedido = cliente.pedidos[0]

    assert pedido["model"] == "claude-sonnet-5-5"   # lo eligió el dueño el 2026-11-22
    assert pedido["output_config"]["effort"] == "medium"
    assert "thinking" not in pedido, "en Sonnet 5.5 no se apaga el razonamiento: se deja el adaptativo"
    assert pedido["output_config"]["format"]["schema"] == cerebro.ESQUEMA
    assert pedido["system"][1]["cache_control"] == {"type": "ephemeral"}
    assert [m["role"] for m in pedido["messages"]] == ["user"], "una sola pregunta por llamada: no es un agente"
    assert pedido["fallbacks"] == "default" and pedido["betas"] == cerebro.BETAS


def test_los_datos_son_iguales_byte_a_byte_entre_preguntas(tmp_path):
    # Si cambiaran, el caché no serviría y cada pregunta pagaría los datos enteros.
    c, cliente = nuevo(tmp_path, respuesta(bien("Uno.")), respuesta(bien("Dos.")))

    c.preguntar("primera", [], CORRIDA)
    c.preguntar("segunda", [], CORRIDA)

    assert cliente.pedidos[0]["system"] == cliente.pedidos[1]["system"]


# ---------- no calcula ----------
def test_una_respuesta_con_cifras_de_los_datos_pasa_con_su_accion(tmp_path):
    datos = cerebro.datos_desde_archivos(CORRIDA)
    a = datos["alertas"][0]
    texto = f"{a['sku']} tiene {a['stock']} u de stock y su punto de reorden es {a['punto_de_reorden']} u."
    c, _ = nuevo(tmp_path, respuesta(bien(texto, ("decision", a["sku"]))))

    r = c.preguntar("contame de la primera", [], CORRIDA)

    assert r["fuente"] == "claude" and r["bloqueada"] is False and r["respuesta"] == texto
    assert r["accion"] == {"tipo": "decision", "argumento": a["sku"]}


def test_una_cifra_que_no_esta_en_los_datos_no_llega_a_la_pantalla(tmp_path):
    c, _ = nuevo(tmp_path, respuesta(bien("Si juntás todo, faltan 98765 unidades.")))

    r = c.preguntar("¿cuánto falta en total?", [], CORRIDA)

    assert r["bloqueada"] is True and r["respuesta"] == cerebro.TEXTO_CUENTA
    assert r["cifras_fuera"] == ["98765"] and r["accion"] is None


def test_redondear_una_cifra_de_los_datos_no_es_calcular():
    assert cerebro.cifras_fuera("pedir 104 u, unos 104,3", {104.3}) == []
    assert cerebro.cifras_fuera("quedan 10 u debajo", {10.0}) == []
    assert cerebro.cifras_fuera("faltan 7 u", {104.3, 10.0}) == ["7"]


def test_una_cifra_que_dijo_la_persona_se_puede_repetir(tmp_path):
    c, _ = nuevo(tmp_path, respuesta(bien("Con un 37 % más no te puedo decir nada: no lo calculó el motor.")))

    r = c.preguntar("¿y si la demanda sube 37 %?", [], CORRIDA)

    assert r["bloqueada"] is False


# ---------- límites ----------
def test_fuera_de_limites_dice_el_texto_acordado(tmp_path):
    c, _ = nuevo(tmp_path, respuesta({"dentro_de_limites": False, "respuesta": "No.", "accion": {"tipo": "ninguna", "argumento": ""}}))

    r = c.preguntar("firmá la de SKU-1003", [], CORRIDA)

    assert r["dentro_de_limites"] is False and r["respuesta"] == cerebro.TEXTO_LIMITES
    assert r["respuesta"].startswith("Eso escapa de mis límites. Soy un lector")
    assert "No hago cálculos ni firmo" in r["respuesta"] and "modelo de lenguaje" in r["respuesta"]


def test_un_rechazo_del_modelo_tambien_responde_con_los_limites(tmp_path):
    c, _ = nuevo(tmp_path, respuesta("", stop="refusal"))

    assert c.preguntar("algo raro", [], CORRIDA)["respuesta"] == cerebro.TEXTO_LIMITES


def test_una_accion_sobre_algo_que_no_existe_se_descarta(tmp_path):
    datos = cerebro.datos_desde_archivos(CORRIDA)

    assert cerebro.accion_valida({"tipo": "decision", "argumento": "SKU-99999"}, datos) is None
    assert cerebro.accion_valida({"tipo": "firmar", "argumento": "SKU-1003"}, datos) is None
    assert cerebro.accion_valida({"tipo": "pestana", "argumento": "Centro"}, datos) == {"tipo": "pestana", "argumento": "centro"}
    assert cerebro.accion_valida({"tipo": "modulo", "argumento": "nucleo comun"}, datos)["argumento"] == "Núcleo común"
    assert cerebro.accion_valida({"tipo": "ficha", "argumento": "1003"}, datos)["argumento"] == "SKU-1003"


def test_una_respuesta_rota_es_un_error_y_no_un_texto(tmp_path):
    c, _ = nuevo(tmp_path, respuesta("esto no es json"))

    assert c.preguntar("hola", [], CORRIDA)["fuente"] == "error"


# ---------- gasto ----------
def test_el_gasto_se_cuenta_con_el_uso_de_la_api_y_sin_la_llave(tmp_path):
    c, _ = nuevo(tmp_path, respuesta(bien("Listo."), uso=(1000, 200, 0, 8000)))

    c.preguntar("hola", [], CORRIDA)
    guardado = (tmp_path / "gasto.json").read_text(encoding="utf-8")

    # 1.000 de entrada a 4, 200 de salida a 20 y 8.000 leídos del caché a 0,20, por millón
    assert abs(json.loads(guardado)["usd"] - 0.0096) < 1e-9
    assert LLAVE not in guardado


def test_el_tope_diario_corta_antes_de_llamar(tmp_path):
    c, cliente = nuevo(tmp_path, respuesta(bien("Primera.")), tope=0.001)

    c.preguntar("primera", [], CORRIDA)
    r = c.preguntar("segunda", [], CORRIDA)

    assert r["fuente"] == "tope" and r["respuesta"] == cerebro.TEXTO_TOPE
    assert len(cliente.pedidos) == 1


def test_la_conversacion_previa_va_como_contexto_en_una_sola_pregunta(tmp_path):
    c, cliente = nuevo(tmp_path, respuesta(bien("Sí.")))

    c.preguntar("¿y esa?", [{"quien": "persona", "texto": "hablame de SKU-1003"}, {"quien": "gobernanza", "texto": "Es un quiebre."}], CORRIDA)
    mensaje = cliente.pedidos[0]["messages"][0]["content"]

    assert "Persona: hablame de SKU-1003" in mensaje and "Gobernanza: Es un quiebre." in mensaje
    assert mensaje.endswith("Pregunta: ¿y esa?")


def test_la_llave_no_aparece_en_ninguna_respuesta(tmp_path):
    c, cliente = nuevo(tmp_path, respuesta(bien("Hola.")))

    r = c.preguntar("hola", [], CORRIDA)

    assert LLAVE not in json.dumps(r) and LLAVE not in json.dumps(c.estado())
    assert LLAVE not in json.dumps(cliente.pedidos, default=str)


# ---------- ruteo determinista de esfuerzo sin romper caché ----------
def test_esfuerzo_para_rutea_pedidos_de_pantalla_a_low_y_analisis_a_medium():
    assert cerebro.esfuerzo_para("Abrime el Ensayo") == cerebro.ESFUERZO_BAJO
    assert cerebro.esfuerzo_para("Cambiá a estilo grafito") == cerebro.ESFUERZO_BAJO
    assert cerebro.esfuerzo_para("Mostrame la pestaña Procedencia") == cerebro.ESFUERZO_BAJO
    assert cerebro.esfuerzo_para("¿Por qué conviene frenar la promo si hay atraso?") == cerebro.ESFUERZO
    assert cerebro.esfuerzo_para("¿qué tal?") == cerebro.ESFUERZO


def test_el_ruteo_de_esfuerzo_mantiene_el_mismo_modelo_y_cache_identica(tmp_path):
    c, cliente = nuevo(tmp_path, respuesta(bien("Abro Ensayo.", ("pestana", "ensayo"))), respuesta(bien("Te explico.")))

    r1 = c.preguntar("Abrime la pestaña Ensayo", [], CORRIDA)
    r2 = c.preguntar("¿Por qué está bloqueada?", [], CORRIDA)

    assert r1["esfuerzo"] == "low" and r2["esfuerzo"] == "medium"
    assert cliente.pedidos[0]["model"] == cliente.pedidos[1]["model"] == "claude-sonnet-5-5"
    assert cliente.pedidos[0]["output_config"]["effort"] == "low"
    assert cliente.pedidos[1]["output_config"]["effort"] == "medium"
    assert cliente.pedidos[0]["system"] == cliente.pedidos[1]["system"]


def test_simulador_cpvt_muestra_ahorro_sin_quiebre_de_cache():
    sim = cerebro.simular_cpvt_mil_llamadas()
    assert sim["llamadas"] == 1000
    assert sim["effort_tiered_cached"]["cache_writes"] == sim["static_medium"]["cache_writes"] == 200
    assert sim["cross_model_pingpong"]["cache_writes"] > sim["effort_tiered_cached"]["cache_writes"]
    assert sim["effort_tiered_cached"]["usd"] < sim["static_medium"]["usd"] < sim["cross_model_pingpong"]["usd"]


# ---------- compuerta de salida (egress) antes de Anthropic ----------
def test_cerebro_bloquea_dinero_pii_secreto_y_base64_antes_de_llamar(tmp_path):
    token_oculto = "sk-ant-api03-secreto-oculto-999"
    b64_token = base64.b64encode(json.dumps({"token": token_oculto}).encode("utf-8")).decode("ascii")
    casos = [
        ("El proveedor cotizo USD 450 por pallet", [], ["USD 450", "450"]),
        ("Mi correo es contacto@ejemplo.cl", [], ["contacto@ejemplo.cl"]),
        ("Consulta de RUT 12.345.678-5", [], ["12.345.678-5"]),
        ("Revisar SKU-1003", [{"quien": "persona", "texto": f"Usa llave {token_oculto}"}], [token_oculto]),
        (f"Adjunto: {b64_token}", [], [token_oculto, b64_token]),
    ]

    for pregunta, previo, prohibidos in casos:
        c, cliente = nuevo(tmp_path, respuesta(bien("No deberia llegar.")))
        r = c.preguntar(pregunta, previo, CORRIDA)
        assert r["fuente"] == "bloqueo_egreso", pregunta
        assert r["bloqueada"] is True
        assert r["dentro_de_limites"] is False
        assert r["respuesta"] == cerebro.TEXTO_LIMITES
        assert r["accion"] is None
        assert len(cliente.pedidos) == 0, f"Anthropic no debio ser llamado para {pregunta!r}"
        serializado = json.dumps(r, ensure_ascii=False)
        for secreto in prohibidos:
            assert secreto not in serializado

    log = tmp_path / "egress_eventos.jsonl"
    assert log.is_file()
    texto_log = log.read_text(encoding="utf-8")
    for secreto in ("USD 450", "contacto@ejemplo.cl", "12.345.678-5", token_oculto, b64_token):
        assert secreto not in texto_log

    mellon_ruta = Path(
        os.environ.get("NARVI_MELLON_CONTRACT_PATH")
        or str(AQUI.parent / "contracts" / "event-envelope" / "envelope.py")
    )
    if mellon_ruta.is_file():
        spec = importlib.util.spec_from_file_location("mellon_env_cerebro_test", mellon_ruta)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        sobres = mod.read_jsonl(log)
        assert len(sobres) == len(casos)
        assert mod.verify_stream(sobres) == []


def test_egress_guard_paridad_con_vectores_compartidos():
    vectores_locales = AQUI / "egress_vectors_v1.json"
    vectores_kern = (
        Path(os.environ.get("NARVI_KERN_PATH") or str(AQUI.parent / "kern"))
        / "tests"
        / "fixtures"
        / "llm_egress_vectors_v1.json"
    )
    data = json.loads(vectores_locales.read_text(encoding="utf-8"))
    if vectores_kern.is_file():
        assert data == json.loads(vectores_kern.read_text(encoding="utf-8"))
    for vec in data["vectors"]:
        veredicto = egress_guard.evaluar_egreso(
            vec["payload"],
            politica=vec["policy"],
            marcadores_prohibidos=vec["forbidden_markers"],
            rutas_esquema=frozenset(vec["schema_paths"]),
        )
        assert veredicto.accion == vec["expected_action"], vec["id"]
        clases = {h.clase for h in veredicto.hallazgos}
        assert set(vec["expected_classes"]) <= clases, vec["id"]
        if veredicto.accion != "BLOCK":
            dumped = json.dumps(veredicto.payload_sanitizado, ensure_ascii=False)
            for secreto in vec["must_not_leak"]:
                assert secreto not in dumped, f"{vec['id']} filtro {secreto}"
            for mantener in vec["must_preserve"]:
                assert mantener in dumped, f"{vec['id']} perdio {mantener}"
