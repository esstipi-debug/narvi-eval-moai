"""La vista por intencion del cockpit: orquestacion flexible arriba, invariantes duros abajo.

``GET /api/cockpit/vista`` arma el paso 3 segun la decision que el comprador quiere tomar, con
bloques del catalogo (``config/decision_intents.yaml``). Cuatro compuertas fijan la frontera:

* la capa de vistas no calcula: cada numero que devuelve sale del motor;
* no escribe: la unica escritura del cockpit sigue siendo ``/api/cockpit/approve-t2``;
* una frase o un id desconocido no eligen una vista por defecto;
* no hace falta un modelo de lenguaje.
"""

from __future__ import annotations

import ast
import hashlib
import json
from dataclasses import asdict
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

import webapp.app as host  # noqa: E402
from jobs import excel_replenishment_job as job  # noqa: E402
from src.decision_inputs import insumos_compra  # noqa: E402
from src.decision_support import aprobar_compra  # noqa: E402
from src.preflight import N1, N3, NO_EVALUADO, VEREDICTOS  # noqa: E402
from webapp import cockpit, security  # noqa: E402
from webapp.preflight import archivo_stock, informe_desde_payload  # noqa: E402

RAIZ = Path(__file__).resolve().parents[1]
VISTAS = RAIZ / "webapp" / "vistas.py"
CAPA_DE_VISTAS = [VISTAS, RAIZ / "src" / "decision_intents.py", RAIZ / "src" / "decision_inputs.py"]
#: Lo que haria cuentas en la capa de vistas. Contar (``len``) tambien es poner un numero propio.
_FUNCIONES_DE_CUENTA = {"sum", "round", "min", "max", "abs", "pow", "divmod", "len", "float", "int"}
_MODULOS_DE_CUENTA = ("math", "statistics", "numpy", "pandas", "decimal", "fractions", "operator")
#: Lo que escribiria: la puerta de aprobacion, el estado de la sesion o un archivo.
_ATRIBUTOS_DE_ESCRITURA = {"approve_t2", "rollback", "_write_state", "_aplicar", "_aplicar_anotado", "_restaurar",
                           "_deshacer_anotado", "_reservar_bitacora", "_open_session", "apply", "record",
                           "forget", "write_text", "write_bytes", "unlink", "mkdir", "rmtree", "replace"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    (tmp_path / "subidas").mkdir()
    monkeypatch.setattr(host, "JOBS_OUTPUT_DIR", tmp_path / "subidas")
    monkeypatch.setattr(cockpit, "SESSIONS_DIR", tmp_path / "sesiones")
    return TestClient(host.app)


def _sesion(client, sample: str) -> tuple[dict, dict]:
    ingesta = client.post("/api/cockpit/intake", data={"sample": sample})
    assert ingesta.status_code == 200, ingesta.text
    datos = ingesta.json()
    plan = client.post("/api/cockpit/solve", json={"session": datos["session"]})
    assert plan.status_code == 200, plan.text
    return datos, plan.json()


def _vista(client, session: str, **consulta):
    return client.get("/api/cockpit/vista", params={"session": session, **consulta})


def _bloque(vista: dict, tipo: str) -> dict:
    return next(b for b in vista["bloques"] if b["tipo"] == tipo)


def _imports(ruta: Path) -> set[str]:
    nombres: set[str] = set()
    for nodo in ast.walk(ast.parse(ruta.read_text(encoding="utf-8"))):
        if isinstance(nodo, ast.Import):
            nombres |= {alias.name for alias in nodo.names}
        elif isinstance(nodo, ast.ImportFrom) and nodo.module:
            nombres.add(nodo.module)
            nombres |= {f"{nodo.module}.{alias.name}" for alias in nodo.names}
    return nombres


def _anotaciones(arbol: ast.AST) -> set[int]:
    """Los nodos que viven en una anotacion de tipo: ``float | None`` no es una cuenta."""
    raices: list[ast.AST] = []
    for nodo in ast.walk(arbol):
        if isinstance(nodo, (ast.FunctionDef, ast.AsyncFunctionDef)):
            argumentos = nodo.args
            todos = [*argumentos.posonlyargs, *argumentos.args, *argumentos.kwonlyargs,
                     argumentos.vararg, argumentos.kwarg]
            raices += [a.annotation for a in todos if a is not None and a.annotation is not None]
            raices += [nodo.returns] if nodo.returns is not None else []
        elif isinstance(nodo, ast.AnnAssign):
            raices.append(nodo.annotation)
    return {id(n) for raiz in raices for n in ast.walk(raiz)}


def _cuentas(arbol: ast.AST) -> list[ast.AST]:
    fuera = _anotaciones(arbol)
    signos = (ast.USub, ast.UAdd)
    return [n for n in ast.walk(arbol) if id(n) not in fuera and (
        isinstance(n, (ast.BinOp, ast.AugAssign)) or (isinstance(n, ast.UnaryOp) and isinstance(n.op, signos)))]


# -- la ingesta trae el Pre-Flight -----------------------------------------------------------


def test_la_ingesta_trae_el_preflight_de_la_planilla(client):
    datos, _plan = _sesion(client, "cobertura")

    informe = datos["preflight"]
    assert informe["veredicto"] in VEREDICTOS
    clases = {h["clase"]: h for h in informe["hallazgos"]}
    assert clases[N1]["evaluado"] and clases[N3]["estado"] == NO_EVALUADO  # solo la planilla: sin maestro
    assert informe["archivos"][0]["rol"] == "stock"


# -- la vista --------------------------------------------------------------------------------


def test_sin_intencion_devuelve_el_catalogo_y_no_elige(client):
    datos, _plan = _sesion(client, "repuestos")

    vista = _vista(client, datos["session"]).json()

    assert vista["elegida"] is None and vista["bloques"] == []
    assert {"reponer_planilla", "aprobar_compra"} <= {i["id"] for i in vista["intenciones"]}


def test_la_vista_de_compra_prellena_la_tarjeta_y_pide_dos_campos(client):
    datos, _plan = _sesion(client, "cobertura")

    vista = _vista(client, datos["session"], intencion="aprobar_compra").json()

    assert vista["elegida"] == "aprobar_compra"
    assert [b["tipo"] for b in vista["bloques"]] == ["preflight", "tarjeta_compra", "bandeja_t2"]
    tarjeta = _bloque(vista, "tarjeta_compra")
    assert tarjeta["a_tipear"] == ["ventas_anual", "periodos_por_anio"]
    assert tarjeta["tarjeta"] is None


def test_con_lo_tipeado_la_vista_trae_la_tarjeta_del_motor(client):
    datos, _plan = _sesion(client, "cobertura")

    vista = _vista(client, datos["session"], intencion="aprobar_compra", ventas_anual=900000, periodos_por_anio=52)

    assert vista.status_code == 200, vista.text
    tarjeta = _bloque(vista.json(), "tarjeta_compra")["tarjeta"]
    assert tarjeta["titulo"] and any(o["recommended"] for o in tarjeta["opciones"])


def test_una_intencion_de_enlace_manda_a_su_calculadora(client):
    datos, _plan = _sesion(client, "repuestos")

    vista = _vista(client, datos["session"], intencion="liquidar_stock").json()

    assert vista["bloques"] == [{"tipo": "enlace", "enlace": "/decisiones", "calculadora": "Liquidar stock"}]


def test_un_valor_tipeado_invalido_es_422(client):
    datos, _plan = _sesion(client, "cobertura")

    respuesta = _vista(client, datos["session"], intencion="aprobar_compra", ventas_anual=-5, periodos_por_anio=52)

    assert respuesta.status_code == 422
    assert "ventas_anual" in respuesta.text


def test_una_sesion_desconocida_es_404(client):
    assert _vista(client, "0" * 32, intencion="aprobar_compra").status_code == 404
    assert _vista(client, "0" * 32).status_code == 404  # tambien sin intencion: la vista es de una sesion


def test_la_vista_contesta_401_sin_clave(client, monkeypatch):
    datos, _plan = _sesion(client, "repuestos")
    monkeypatch.delenv("LINCHPIN_ALLOW_OPEN_API", raising=False)
    monkeypatch.setattr(security, "API_KEY", "s3cret")

    assert _vista(client, datos["session"], intencion="reponer_planilla").status_code == 401
    assert client.get("/api/cockpit/vista", params={"session": datos["session"]},
                      headers={"X-API-Key": "nope"}).status_code == 401
    assert client.get("/api/cockpit/vista", params={"session": datos["session"]},
                      headers={"X-API-Key": "s3cret"}).status_code == 200


def test_el_bloque_preflight_usa_los_parametros_del_plan_vigente(client):
    ingesta = client.post("/api/cockpit/intake", data={"sample": "repuestos"}).json()
    plan = client.post("/api/cockpit/solve", json={"session": ingesta["session"], "order_up_to_factor": 3.0})
    assert plan.status_code == 200, plan.text

    informe = _bloque(_vista(client, ingesta["session"], intencion="reponer_planilla").json(), "preflight")["informe"]

    assert informe["parametros"]["order_up_to_factor"] == 3.0
    assert ingesta["preflight"]["parametros"]["order_up_to_factor"] == 2.0  # la ingesta mide con los de omision


# -- las cuatro compuertas -------------------------------------------------------------------


def test_manifiesto_sin_numeros_propios(client, tmp_path):
    arbol = ast.parse(VISTAS.read_text(encoding="utf-8"))
    funciones = {n.func.id for n in ast.walk(arbol) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    assert not _cuentas(arbol), "webapp/vistas.py no hace cuentas: las hace el motor"
    assert not funciones & _FUNCIONES_DE_CUENTA
    assert not {i for i in _imports(VISTAS) if i.split(".")[0] in _MODULOS_DE_CUENTA}

    datos, _plan = _sesion(client, "cobertura")
    vista = _vista(client, datos["session"], intencion="aprobar_compra", ventas_anual=900000, periodos_por_anio=52).json()

    original = tmp_path / "sesiones" / f"cockpit-{datos['session']}" / "original" / datos["filename"]
    payload = job.prepare(str(original), {})
    esperado = insumos_compra(payload["rows"], job.run(payload).lines, modo=payload["mode"],
                              ventas_anual=900000.0, periodos_por_anio=52.0)
    bloque = _bloque(vista, "tarjeta_compra")
    assert bloque["insumos"] == [asdict(c) for c in esperado.campos]
    assert bloque["tarjeta"] == aprobar_compra(**esperado.valores()).to_dict()
    informe = informe_desde_payload(payload, archivo=archivo_stock(original, payload)).to_dict()
    assert _bloque(vista, "preflight")["informe"] == json.loads(json.dumps(informe))  # JSON: tuplas como listas


def test_vistas_no_escriben(client, tmp_path):
    prohibidos = ("nosilo_core.writeback", "src.connectors", "nosilo_core.writeback_store")
    for ruta in CAPA_DE_VISTAS:
        importados = _imports(ruta)
        assert not {i for i in importados if i.startswith(prohibidos)}, ruta.name
        assert not importados & {"webapp.cockpit.approve_t2", "webapp.cockpit.rollback"}, ruta.name
    arbol = ast.parse(VISTAS.read_text(encoding="utf-8"))
    atributos = {n.attr for n in ast.walk(arbol) if isinstance(n, ast.Attribute)}
    llamadas = {n.func.id for n in ast.walk(arbol) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    assert not atributos & _ATRIBUTOS_DE_ESCRITURA and "open" not in llamadas

    datos, plan = _sesion(client, "repuestos")
    sesion = tmp_path / "sesiones" / f"cockpit-{datos['session']}"
    antes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sesion.rglob("*") if p.is_file()}
    for intencion in ("reponer_planilla", "aprobar_compra", "liquidar_stock"):
        assert _vista(client, datos["session"], intencion=intencion, ventas_anual=1e6, cogs_anual=5e5).status_code == 200
    despues = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sesion.rglob("*") if p.is_file()}
    assert despues == antes
    assert plan["changeset"] is not None  # habia algo que escribir, y la vista no lo escribio


def test_intencion_desconocida_no_adivina(client):
    datos, _plan = _sesion(client, "repuestos")

    desconocida = _vista(client, datos["session"], intencion="mostrar_todo")
    sin_coincidencia = _vista(client, datos["session"], texto="hola, buen dia").json()
    empate = _vista(client, datos["session"], texto="comprar o liquidar").json()

    assert desconocida.status_code == 422 and "aprobar_compra" in desconocida.text
    assert sin_coincidencia["elegida"] is None and sin_coincidencia["bloques"] == []
    assert empate["elegida"] is None and len(empate["candidatas"]) == 2
    assert _vista(client, datos["session"], texto="quiero aprobar la compra").json()["elegida"] == "aprobar_compra"


def test_vistas_sin_modelo(client, monkeypatch):
    for ruta in CAPA_DE_VISTAS:
        importados = _imports(ruta)
        assert not {i for i in importados if i.startswith(("nosilo_core.llm", "anthropic", "scm_agent"))}, ruta.name

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    datos, _plan = _sesion(client, "cobertura")
    assert _vista(client, datos["session"], texto="aprobar compra", ventas_anual=900000,
                  periodos_por_anio=52).json()["elegida"] == "aprobar_compra"
