"""Un valor de `params` que llega de afuera nunca elige que archivo del servidor abre Kern,
ni a donde se conecta con los secretos del servidor, ni de que cliente es la particion que
lee o escribe, ni con que fecha e id queda un registro de evidencia.

Las tres ultimas mitades son de 2026-11-14 (`specs/003-frontera-determinista/plan.md`,
PR-S) y viven en la segunda parte de este archivo, con su propio encabezado.

El alcance es `params`, y no toda entrada externa: `price_intelligence` todavia abre rutas
que vienen en una COLUMNA del archivo subido (`html_path`, `jobs/price_intelligence.py`
-> `src/pricing_intel/acquire/l1.py`), que ningun filtro de `params` ve. Ese hueco sigue
abierto y queda fuera de este archivo: el flujo interno de eventos de precios pasa rutas
absolutas por esa misma columna, asi que cerrarlo pide que el job sepa si el pedido vino
de afuera -- otro cambio.

El defecto que lo abrio (2026-10-30): `jobs/vehicle_routing_job.py::_parse_distance_matrix`
aceptaba un str y, si nombraba un archivo existente, lo leia con `pd.read_csv`. El
parametro llega tal cual desde afuera por las dos entradas que tienen `params` libres:

- **MCP** (`webapp/mcp_server.py`): `strip_filesystem_params` descartaba solo las claves
  que terminan en `_path`, y `distance_matrix` / `matrix` no terminan asi.
- **`POST /api/jobs`** (`webapp/app.py`): el JSON `params` llegaba al orquestador sin
  ningun filtro, y sin `LINCHPIN_API_KEY` esa ruta no pide clave.

Medido antes del arreglo por el puente MCP, con un archivo temporal propio: un archivo con
una celda no numerica salia `needs_data` con esa celda en el texto ("could not convert
string to float: ..."), uno numerico corria y el reporte decia "Distance matrix
supplied", y uno inexistente corria en euclidiana. La respuesta dejaba ver el contenido y
la existencia del archivo.

Dos controles, y por que los dos:
- **el job** es el control primario: la matriz entra como DATOS (dict o DataFrame) y
  cualquier otra cosa se rechaza con UN mensaje fijo, exista o no un archivo con ese
  nombre. Es el unico punto por el que pasan todas las entradas y no depende de como se
  llame la clave.
- **el filtro de entrada** es defensa en profundidad y ahora lo aplican las DOS entradas.
  Filtra por nombre de clave, y por eso solo no alcanza: asi se escapo `distance_matrix`.

"Kern no lo abre" se mide con el audit hook de CPython (evento ``open``), que ve toda
apertura del proceso -- `open`, `io.open`, `os.open`, pandas -- y no con un mock de un
lector en particular: un arreglo que cambiara `read_csv` por `open` no lo engania. El
primer test es el control positivo que hace creibles a los demas.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pandas as pd
import pytest

from jobs import vehicle_routing_job as vrj

#: Las claves que `prepare_records` lee como matriz, derivadas del job: una clave que el job
#: aprenda a leer queda cubierta sin tocar este archivo.
CLAVES_DE_MATRIZ = vrj._MATRIX_KEYS

#: Contenido del archivo ajeno: si alguna respuesta lo trae, el archivo se leyo.
MARCADOR = "contenido_que_no_debe_salir"

FILAS = [
    {"stop_id": "A", "x": 1.0, "y": 2.0, "demand": 5},
    {"stop_id": "B", "x": 3.0, "y": 1.0, "demand": 4},
]
PARADAS_CSV = "stop_id,x,y,demand\nA,1.0,2.0,5\nB,3.0,1.0,4\n"
PUNTOS_DE_CONTROL_CSV = (
    "name,official_value,shadow_value,owner\n"
    "OTIF,97.0,81.5,\n"
    "Stock accuracy,99.0,98.6,Ana\n"
)
MATRIZ_COMO_DATOS = {"depot": {"A": 10.0, "B": 20.0}, "A": {"B": 5.0}}

# -- el registro de aperturas ---------------------------------------------------------

_APERTURAS: list[str] | None = None


def _registrar_apertura(evento: str, args: tuple) -> None:
    # Un audit hook no se desinstala: fuera de un bloque que lo pida, no hace nada.
    if _APERTURAS is None or evento != "open" or not args:
        return
    ruta = args[0]
    if isinstance(ruta, (str, bytes, os.PathLike)):
        _APERTURAS.append(os.fsdecode(ruta))


sys.addaudithook(_registrar_apertura)


@contextmanager
def registrando_aperturas() -> Iterator[list[str]]:
    """Toda ruta que el proceso abre DENTRO del bloque, en cualquier hilo.

    Un bloque y no un fixture: el test crea sus archivos antes, y esas escrituras no cuentan.
    """
    global _APERTURAS
    _APERTURAS = []
    try:
        yield _APERTURAS
    finally:
        _APERTURAS = None


def _abrio(aperturas: list[str], archivo: Path) -> bool:
    objetivo = os.path.normcase(os.path.abspath(archivo))
    return any(os.path.normcase(os.path.abspath(p)) == objetivo for p in aperturas)


@pytest.fixture
def archivo_ajeno(tmp_path) -> Path:
    """Un archivo del servidor que ningun llamador externo tiene que poder hacer abrir."""
    p = tmp_path / "ajeno.csv"
    p.write_text(f"origen,destino\n{MARCADOR},x\n", encoding="utf-8")
    return p


@pytest.fixture
def matriz_en_disco(tmp_path) -> Path:
    """Un archivo que SI parsea como matriz: el caso en que la lectura corria en silencio."""
    p = tmp_path / "matriz.csv"
    p.write_text("o,d,dist\ndepot,A,111\ndepot,B,222\nA,B,333\n", encoding="utf-8")
    return p


def test_el_registro_ve_una_lectura_de_pandas(archivo_ajeno):
    """Control positivo: sin esto, un `not _abrio(...)` podria pasar por un registro ciego."""
    with registrando_aperturas() as abiertos:
        pd.read_csv(archivo_ajeno)

    assert _abrio(abiertos, archivo_ajeno)


# -- el job: control primario ---------------------------------------------------------


def _paradas() -> pd.DataFrame:
    return pd.DataFrame(FILAS)


def _negativa_del_job(valor: object) -> str:
    with pytest.raises(ValueError) as exc:
        vrj.prepare_records(_paradas(), {"capacity": 10, "distance_matrix": valor})
    return str(exc.value)


@pytest.mark.parametrize("como", [str, Path], ids=["str", "Path"])
@pytest.mark.parametrize("clave", CLAVES_DE_MATRIZ)
def test_el_job_no_abre_una_ruta_dada_como_matriz(clave, como, archivo_ajeno):
    with registrando_aperturas() as abiertos, pytest.raises(ValueError) as exc:
        vrj.prepare_records(_paradas(), {"capacity": 10, clave: como(archivo_ajeno)})

    assert not _abrio(abiertos, archivo_ajeno)
    assert MARCADOR not in str(exc.value)


def test_la_negativa_del_job_es_la_misma_exista_o_no_el_archivo(archivo_ajeno, matriz_en_disco, tmp_path):
    """Un mensaje que cambiara con la existencia del archivo seria el mismo defecto, mas chico."""
    assert (
        _negativa_del_job(str(archivo_ajeno))
        == _negativa_del_job(str(matriz_en_disco))
        == _negativa_del_job(str(tmp_path / "no_existe.csv"))
    )


def test_lo_que_no_es_una_matriz_se_rechaza_no_se_ignora():
    """Antes, un tipo no previsto devolvia None en silencio: la corrida seguia en euclidiana
    y el reporte hablaba de distancia en linea recta sobre una matriz que el llamador mando."""
    assert "distance_matrix" in _negativa_del_job([["depot", "A", 1.0]])


def test_la_matriz_como_datos_sigue_entrando_al_job():
    payload = vrj.prepare_records(_paradas(), {"capacity": 10, "distance_matrix": MATRIZ_COMO_DATOS})
    report = vrj.run(payload)

    assert payload["matrix"][("depot", "A")] == 10.0
    assert report.distance_source == "matrix"


def test_un_dataframe_entra_por_params(matriz_en_disco):
    """El llamador de confianza lee el archivo y pasa el DataFrame. Por `params` eso no andaba:
    `a or b` le pedia el valor de verdad al DataFrame y pandas levantaba."""
    payload = vrj.prepare_records(_paradas(), {"capacity": 10, "distance_matrix": pd.read_csv(matriz_en_disco)})

    assert payload["matrix"][("depot", "A")] == 111.0


def test_una_matriz_vacia_no_apaga_la_geodesica():
    """`{}` es "sin matriz": con coordenadas geograficas se sigue calculando la geodesica."""
    geo = pd.DataFrame({"stop_id": ["A", "B"], "lon": [-70.61, -70.58], "lat": [-33.43, -33.41], "demand": [1, 1]})

    payload = vrj.prepare_records(geo, {"capacity": 5, "distance_matrix": {}})

    assert payload["matrix"] is not None
    assert ("depot", "A") in payload["matrix"]


# -- MCP --------------------------------------------------------------------------------


@pytest.fixture
def mcp():
    pytest.importorskip("mcp")
    from scm_agent import Orchestrator
    from webapp.mcp_server import build_mcp_server

    return build_mcp_server(Orchestrator())


async def _ruteo_por_mcp(mcp, params: dict) -> dict:
    content, _ = await mcp.call_tool("linchpin_vehicle_routing", {"params": {"rows": FILAS, "params": params}})
    return json.loads(content[0].text)


def _lo_que_ve_el_llamador_mcp(out: dict) -> tuple:
    reporte = out.get("report_markdown") or ""
    return out["status"], out["summary"], tuple(out["clarifications"]), "Distance matrix supplied" in reporte


@pytest.mark.parametrize("clave", CLAVES_DE_MATRIZ)
async def test_mcp_no_abre_una_ruta_dada_como_matriz(clave, mcp, archivo_ajeno):
    with registrando_aperturas() as abiertos:
        out = await _ruteo_por_mcp(mcp, {"capacity": 10, clave: str(archivo_ajeno)})

    assert out["tool"] == "vehicle_routing"  # llego al tool: el test no pasa por un rechazo anterior
    assert not _abrio(abiertos, archivo_ajeno)
    assert MARCADOR not in json.dumps(out)


@pytest.mark.parametrize("clave", CLAVES_DE_MATRIZ)
async def test_mcp_responde_igual_exista_o_no_el_archivo(clave, mcp, matriz_en_disco, tmp_path):
    existe = await _ruteo_por_mcp(mcp, {"capacity": 10, clave: str(matriz_en_disco)})
    no_existe = await _ruteo_por_mcp(mcp, {"capacity": 10, clave: str(tmp_path / "no_existe.csv")})

    assert _lo_que_ve_el_llamador_mcp(existe) == _lo_que_ve_el_llamador_mcp(no_existe)


async def test_mcp_acepta_la_matriz_como_datos(mcp):
    """La otra mitad de la regla: lo que se cierra es la ruta, no la matriz."""
    out = await _ruteo_por_mcp(mcp, {"capacity": 10, "distance_matrix": MATRIZ_COMO_DATOS})

    assert out["status"] == "ok"
    assert "Distance matrix supplied" in out["report_markdown"]


# -- POST /api/jobs ---------------------------------------------------------------------


@pytest.fixture
def cliente(monkeypatch):
    """La configuracion que trae el repo -- sin API key --, que es justo la que deja la ruta abierta."""
    pytest.importorskip("fastapi")
    try:
        import python_multipart  # noqa: F401
    except ImportError:
        pytest.importorskip("multipart")
    from fastapi.testclient import TestClient

    from webapp import security
    from webapp.app import app

    security.reset_rate_limit()
    monkeypatch.setattr(security, "RATE_LIMIT", 0)
    monkeypatch.setattr(security, "API_KEY", "")
    return TestClient(app)


def _post_jobs(cliente, job_type: str, csv: str, params: dict, headers: dict | None = None) -> dict:
    r = cliente.post(
        "/api/jobs",
        data={"brief": f"run {job_type}", "job_type": job_type, "params": json.dumps(params)},
        files={"file": ("datos.csv", csv.encode("utf-8"), "text/csv")},
        headers=headers or {},
    )
    assert r.status_code == 200, r.text
    return r.json()


#: Con clave: desde P-15 (`scm_agent/server_connection.py`), sin clave las herramientas de
#: conexion no corren por `/api/jobs`, y estas pruebas tienen que verlas CORRER para mostrar
#: que una direccion del llamador no se lleva el secreto del servidor.
_CLAVE = "clave-del-operador"


@pytest.fixture
def cliente_con_clave(cliente, monkeypatch):
    from webapp import security

    monkeypatch.setattr(security, "API_KEY", _CLAVE)
    return cliente


def _lo_que_ve_el_llamador_http(body: dict) -> tuple:
    return body["status"], body["summary"], tuple(body["clarifications"])


@pytest.mark.parametrize("clave", CLAVES_DE_MATRIZ)
def test_api_jobs_no_abre_una_ruta_dada_como_matriz(clave, cliente, archivo_ajeno):
    with registrando_aperturas() as abiertos:
        body = _post_jobs(cliente, "vehicle_routing", PARADAS_CSV, {"capacity": 10, clave: str(archivo_ajeno)})

    assert body["tool"] == "vehicle_routing"
    assert not _abrio(abiertos, archivo_ajeno)
    assert MARCADOR not in json.dumps(body)


@pytest.mark.parametrize("clave", CLAVES_DE_MATRIZ)
def test_api_jobs_responde_igual_exista_o_no_el_archivo(clave, cliente, matriz_en_disco, tmp_path):
    existe = _post_jobs(cliente, "vehicle_routing", PARADAS_CSV, {"capacity": 10, clave: str(matriz_en_disco)})
    no_existe = _post_jobs(
        cliente, "vehicle_routing", PARADAS_CSV, {"capacity": 10, clave: str(tmp_path / "no_existe.csv")},
    )

    assert _lo_que_ve_el_llamador_http(existe) == _lo_que_ve_el_llamador_http(no_existe)


def test_api_jobs_no_abre_el_path_de_otro_tool(cliente, tmp_path):
    """`POST /api/jobs` no tenia filtro: el `history_path` que MCP ya descartaba se leia por HTTP."""
    historia = tmp_path / "historia.csv"
    historia.write_text("name,period,target,actual\nOTIF,2026-01,95,90\n", encoding="utf-8")

    with registrando_aperturas() as abiertos:
        body = _post_jobs(cliente, "org_friction_audit", PUNTOS_DE_CONTROL_CSV, {"history_path": str(historia)})

    assert body["tool"] == "org_friction_audit"
    assert body["status"] == "ok"
    assert not _abrio(abiertos, historia)


# -- el filtro de entrada, compartido -----------------------------------------------------


def test_el_filtro_de_entrada_descarta_toda_ubicacion_en_disco():
    """Las claves que el barrido encontro leyendo o escribiendo disco sin terminar en `_path`:
    `config_dir` y `sites_config_dir` (el registro de sitios aprobados de price_watch) y
    `crawl_output_file` (donde price_watch y seo_audit ESCRIBEN el crawl)."""
    pytest.importorskip("mcp")
    from webapp.mcp_server import strip_filesystem_params

    llegan = strip_filesystem_params({
        "history_path": "x",
        "config_dir": "x",
        "sites_config_dir": "x",
        "crawl_output_file": "x",
        "capacity": 10,
        "odoo_db": "produccion",  # el NOMBRE de una base de Odoo, no un archivo
    })

    assert llegan == {"capacity": 10, "odoo_db": "produccion"}


# =========================================================================================
# Segunda parte (PR-S): la conexion no se redirige y el inquilino no se elige
# =========================================================================================
#
# El defecto (verificado leyendo el codigo el 2026-11-13): cuatro jobs armaban su conexion
# campo por campo con `params.get(k) or os.environ.get(K)`. Un llamador de `/api/jobs` que
# mandaba SOLO `odoo_url` heredaba la base, el usuario y la clave de API del servidor, y
# `OdooClient.__init__` autentica contra esa URL: la clave del servidor viajaba al host del
# llamador. En Shopify, el token salia como cabecera hacia la `shopify_shop_url` recibida.
# Dos controles, como en la primera parte:
#
# - **el job**: una conexion sale ENTERA del llamador o ENTERA del entorno, nunca mezclada
#   (`src/connectors/credentials.py`). Vale en cualquier superficie.
# - **la superficie publica**: `/api/jobs` y MCP llaman al orquestador con
#   `surface="public"`, que descarta y NOMBRA (`JobResult.ignored_params`) las claves de
#   conexion, identidad y evidencia (`scm_agent/surface.py`).
#
# Lo que se mide es lo que veria un servidor falso: el transporte de Odoo y el cliente de
# Shopify se reemplazan por grabadores que anotan a donde se iban a conectar y con que
# secreto. Nunca salen a la red.

#: Los secretos "del servidor" de esta parte.
SECRETO_ODOO = "clave-odoo-del-servidor"
SECRETO_SHOPIFY = "token-shopify-del-servidor"
HOST_ODOO_DEL_SERVIDOR = "https://odoo.del-servidor.example"
HOST_SHOPIFY_DEL_SERVIDOR = "https://tienda-del-servidor.myshopify.com"
HOST_DEL_LLAMADOR = "https://atacante.example"

ENTORNO_DEL_SERVIDOR = {
    "ODOO_URL": HOST_ODOO_DEL_SERVIDOR,
    "ODOO_DB": "produccion",
    "ODOO_USERNAME": "kern@servidor.example",
    "ODOO_API_KEY": SECRETO_ODOO,
    "SHOPIFY_SHOP_URL": HOST_SHOPIFY_DEL_SERVIDOR,
    "SHOPIFY_ACCESS_TOKEN": SECRETO_SHOPIFY,
    "MELI_ACCESS_TOKEN": "token-meli-del-servidor",
    "MELI_USER_ID": "vendedor-del-servidor",
    "UNLEASHED_API_ID": "id-unleashed-del-servidor",
    "UNLEASHED_API_KEY": "clave-unleashed-del-servidor",
    "CIN7_ACCOUNT_ID": "cuenta-cin7-del-servidor",
    "CIN7_APPLICATION_KEY": "clave-cin7-del-servidor",
    "STARSHIPIT_API_KEY": "clave-starshipit-del-servidor",
    "STARSHIPIT_SUBSCRIPTION_KEY": "suscripcion-starshipit-del-servidor",
}


def poner_entorno_del_servidor(monkeypatch) -> dict[str, str]:
    """El servidor con las credenciales de todos los sistemas cargadas en su entorno."""
    for nombre, valor in ENTORNO_DEL_SERVIDOR.items():
        monkeypatch.setenv(nombre, valor)
    return dict(ENTORNO_DEL_SERVIDOR)


def grabar_conexiones(monkeypatch) -> list[dict]:
    """Cada conexion saliente que un job intenta: sistema, destino y secreto.

    Odoo se graba en `server_proxies`, la costura por la que `OdooClient.__init__` arma
    el transporte antes de autenticar; Shopify, en `ShopifyCommerceClient`, que recibe el
    cliente httpx ya apuntado (construirlo no sale a la red). Los dos terminan con el
    error que los jobs ya traducen a `needs_data`.
    """
    from jobs import shopify_job
    from src.connectors import odoo as odoo_mod
    from src.connectors import shopify as shopify_mod

    intentos: list[dict] = []

    class _ProxyGrabador:
        def __init__(self, url: str) -> None:
            self.url = url

        def authenticate(self, db, usuario, clave, contexto):
            intentos.append({"sistema": "odoo", "destino": self.url, "secreto": clave})
            return False  # "clave rechazada": OdooClient levanta OdooError

    def _server_proxies(url, *, timeout=None):
        proxy = _ProxyGrabador(str(url))
        return proxy, proxy

    class _ShopifyGrabador:
        def __init__(self, http, *args, **kwargs) -> None:
            intentos.append({
                "sistema": "shopify",
                "destino": str(http.base_url).rstrip("/"),
                "secreto": http.headers.get("X-Shopify-Access-Token"),
            })
            raise shopify_mod.ShopifyCommerceError("grabado: el test no sale a la red")

    monkeypatch.setattr(odoo_mod, "server_proxies", _server_proxies)
    monkeypatch.setattr(shopify_mod, "ShopifyCommerceClient", _ShopifyGrabador)
    monkeypatch.setattr(shopify_job, "ShopifyCommerceClient", _ShopifyGrabador)
    return intentos


@pytest.fixture
def entorno_del_servidor(monkeypatch) -> dict[str, str]:
    return poner_entorno_del_servidor(monkeypatch)


@pytest.fixture
def conexiones(monkeypatch) -> list[dict]:
    return grabar_conexiones(monkeypatch)


def _hacia(intentos: list[dict], destino: str) -> list[dict]:
    return [i for i in intentos if i["destino"].rstrip("/") == destino.rstrip("/")]


def _secretos_fuera_de_casa(intentos: list[dict]) -> list[dict]:
    """Los intentos que llevan un secreto del servidor a un host que no es el suyo."""
    casa = {SECRETO_ODOO: HOST_ODOO_DEL_SERVIDOR, SECRETO_SHOPIFY: HOST_SHOPIFY_DEL_SERVIDOR}
    return [
        i for i in intentos
        if i["secreto"] in casa and i["destino"].rstrip("/") != casa[i["secreto"]]
    ]


class _SinConocimiento:
    def ground_citations(self, keywords, brief, limit=5):
        return []

    def ground_citations_detailed(self, keywords, brief, limit=5):
        return []

    def warnings(self):
        return []


def _orquestador(registro=None):
    from nosilo_core import llm
    from scm_agent import Orchestrator
    from scm_agent.tools import build_default_registry

    return Orchestrator(
        registry=registro if registro is not None else build_default_registry(),
        provider=llm.RulesFallback(), knowledge=_SinConocimiento(), clients_root=None,
    )


def test_el_grabador_ve_la_conexion_del_servidor(entorno_del_servidor, conexiones):
    """Control positivo: sin params el job se conecta con el entorno, y el grabador lo ve."""
    from jobs import odoo_job
    from src.connectors.odoo import OdooError

    with pytest.raises(OdooError):
        odoo_job._make_rpc({})

    assert conexiones == [{"sistema": "odoo", "destino": HOST_ODOO_DEL_SERVIDOR, "secreto": SECRETO_ODOO}]


# -- la superficie publica: descarta y nombra -------------------------------------------

#: Lo que un llamador publico manda y no puede llegar al tool, una clave por familia.
SENSIBLES = {
    "odoo_url": HOST_DEL_LLAMADOR,
    "shopify_access_token": "token-del-llamador",
    "location_id": "gid://shopify/Location/999",
    "state_client_id": "otro-cliente",
    "produced_at": "1999-01-01T00:00:00Z",
    "run_id": "id-del-llamador",
    "idempotency_key": "clave-del-llamador",
}


def _espia(vistos: list[dict], *, estado: str = "ok"):
    from nosilo_core.registry import Prepared, Produced, Tool

    def prepare(request, provider):
        vistos.append(dict(request.params))
        return Prepared(status=estado, payload=None, messages=[] if estado == "ok" else ["falta algo"])

    def run(payload, params):
        vistos.append(dict(params))
        return Produced(report={}, summary="espia ok")

    return Tool(
        key="espia", title="espia", description="test double", intent_keywords=("espia",),
        requires_data=False, prepare=prepare, run=run, qa=lambda report: [],
        deliver=lambda report, out_dir, client: {},
    )


def _registro_con(*tools):
    from nosilo_core.registry import ToolRegistry

    registro = ToolRegistry()
    for t in tools:
        registro.register(t)
    return registro


def test_la_superficie_publica_descarta_y_nombra_las_claves_sensibles(tmp_path):
    vistos: list[dict] = []

    res = _orquestador(_registro_con(_espia(vistos))).run(
        "espia", job_type="espia", overrides={**SENSIBLES, "service_level": 0.9},
        out_dir=tmp_path, surface="public",
    )

    assert res.status == "ok"
    assert res.ignored_params == sorted(SENSIBLES)
    assert len(vistos) == 2  # prepare y run: los dos vieron los mismos params
    for params in vistos:
        assert not set(SENSIBLES) & set(params)
        assert params["service_level"] == 0.9


def test_en_local_las_mismas_claves_llegan_al_tool(tmp_path):
    """El default sigue siendo local: el operador y los tests en proceso no cambian."""
    vistos: list[dict] = []

    res = _orquestador(_registro_con(_espia(vistos))).run(
        "espia", job_type="espia", overrides=dict(SENSIBLES), out_dir=tmp_path,
    )

    assert res.ignored_params == []
    assert {k: vistos[0][k] for k in SENSIBLES} == SENSIBLES


def test_lo_descartado_se_nombra_aunque_la_corrida_no_salga_ok(tmp_path):
    vistos: list[dict] = []

    res = _orquestador(_registro_con(_espia(vistos, estado="needs_data"))).run(
        "espia", job_type="espia", overrides=dict(SENSIBLES), out_dir=tmp_path, surface="public",
    )

    assert res.status == "needs_data"
    assert res.ignored_params == sorted(SENSIBLES)


def test_una_superficie_desconocida_es_un_error_de_programacion(tmp_path):
    with pytest.raises(ValueError):
        _orquestador(_registro_con(_espia([]))).run(
            "espia", job_type="espia", out_dir=tmp_path, surface="publica",
        )


def test_toda_clave_de_conexion_identidad_y_evidencia_esta_bloqueada_en_publico():
    from scm_agent import surface
    from src.connectors import credentials

    de_conexion = {k for g in credentials.GROUPS for k in g.param_keys} | set(credentials.SETTINGS)
    otras = {"state_client_id", "produced_at", "run_id", "idempotency_key"}

    assert de_conexion | otras <= set(surface.PUBLIC_BLOCKED)
    assert all(str(razon).strip() for razon in surface.PUBLIC_BLOCKED.values())


# -- de punta a punta por las dos entradas ------------------------------------------------


def test_api_jobs_un_odoo_url_del_llamador_no_se_lleva_la_clave_del_servidor(
    cliente_con_clave, entorno_del_servidor, conexiones,
):
    body = _post_jobs(
        cliente_con_clave, "odoo_replenishment", PARADAS_CSV, {"odoo_url": HOST_DEL_LLAMADOR},
        headers={"X-API-Key": _CLAVE},
    )

    assert body["tool"] == "odoo_replenishment"
    assert _hacia(conexiones, HOST_ODOO_DEL_SERVIDOR), "control: la herramienta corrio, con la conexion del servidor"
    assert _hacia(conexiones, HOST_DEL_LLAMADOR) == []
    assert _secretos_fuera_de_casa(conexiones) == []
    assert body["ignored_params"] == ["odoo_url"]


def test_api_jobs_una_shopify_shop_url_del_llamador_no_se_lleva_el_token(
    cliente_con_clave, entorno_del_servidor, conexiones,
):
    body = _post_jobs(
        cliente_con_clave, "shopify_replenishment", PARADAS_CSV, {"shopify_shop_url": HOST_DEL_LLAMADOR},
        headers={"X-API-Key": _CLAVE},
    )

    assert body["tool"] == "shopify_replenishment"
    assert _hacia(conexiones, HOST_SHOPIFY_DEL_SERVIDOR), "control: la herramienta corrio, con la conexion del servidor"
    assert _hacia(conexiones, HOST_DEL_LLAMADOR) == []
    assert _secretos_fuera_de_casa(conexiones) == []
    assert body["ignored_params"] == ["shopify_shop_url"]


def test_api_jobs_el_canal_con_las_dos_direcciones_del_llamador(cliente_con_clave, entorno_del_servidor, conexiones):
    body = _post_jobs(
        cliente_con_clave, "channel_replenishment", PARADAS_CSV,
        {"odoo_url": HOST_DEL_LLAMADOR, "shopify_shop_url": HOST_DEL_LLAMADOR},
        headers={"X-API-Key": _CLAVE},
    )

    assert body["tool"] == "channel_replenishment"
    assert conexiones, "control: la herramienta corrio y se conecto con lo del servidor"
    assert _hacia(conexiones, HOST_DEL_LLAMADOR) == []
    assert _secretos_fuera_de_casa(conexiones) == []
    assert body["ignored_params"] == ["odoo_url", "shopify_shop_url"]


def _demanda_con_estante_csv() -> str:
    import numpy as np

    rng = np.random.default_rng(1)
    fechas = pd.date_range("2025-01-06", periods=30, freq="W-MON")
    filas = [
        {"date": f.date().isoformat(), "product_id": "A", "quantity": max(0, round(rng.normal(20, 4))),
         "unit_cost": 5.0, "lead_time_days": 14, "on_hand": 30}
        for f in fechas
    ]
    return pd.DataFrame(filas).to_csv(index=False)


def test_api_jobs_no_escribe_en_la_particion_que_nombra_el_llamador(cliente, tmp_path, monkeypatch):
    """`state_client_id` elige de que cliente es la memoria del Tower. Por `/api/jobs` lo
    tipea cualquiera: una foto de stock envenenada en la particion de otro cliente
    alimentaria SUS alarmas."""
    from jobs import forecast_cycle
    from src.state.store import store_for
    from src.state.system_state import latest

    base = tmp_path / "estado"
    monkeypatch.setattr(forecast_cycle, "DEFAULT_BASE_PATH", str(base))

    body = _post_jobs(
        cliente, "inventory_optimization", _demanda_con_estante_csv(), {"state_client_id": "otro-cliente"},
    )

    assert body["status"] == "ok", body
    assert latest("stock", store=store_for("otro-cliente", base_path=str(base))) is None
    assert body["ignored_params"] == ["state_client_id"]


_POBLACION_DE_AUDITORIA = Path(__file__).resolve().parent / "fixtures" / "audit" / "population.csv"
SELLO_DEL_LLAMADOR = {"produced_at": "1999-01-01T00:00:00Z", "run_id": "id-del-llamador"}


def _auditoria_params(**extra) -> dict:
    return {"tolerable_misstatement": 20000.0, "selection_seed": 0, **extra}


def test_en_local_el_sello_de_evidencia_si_se_puede_fijar(tmp_path):
    """Control positivo de la prueba MCP de abajo: el sello que manda un llamador LOCAL
    llega al entregable, asi que si por MCP no aparece es porque se descarto."""
    res = _orquestador().run(
        "mus workpaper", job_type="audit_evidence", data_path=str(_POBLACION_DE_AUDITORIA),
        overrides=_auditoria_params(**SELLO_DEL_LLAMADOR), out_dir=tmp_path,
    )

    assert res.status == "ok", res.summary
    escrito = "".join(
        Path(p).read_text(encoding="utf-8") for p in res.deliverables.values() if str(p).endswith((".md", ".json"))
    )
    assert SELLO_DEL_LLAMADOR["run_id"] in escrito


async def test_mcp_no_deja_fijar_el_sello_de_evidencia_ni_la_particion(mcp):
    filas = pd.read_csv(_POBLACION_DE_AUDITORIA).to_dict(orient="records")
    params = _auditoria_params(**SELLO_DEL_LLAMADOR, state_client_id="otro-cliente")

    content, _ = await mcp.call_tool("kern_audit_evidence", {"params": {"rows": filas, "params": params}})
    out = json.loads(content[0].text)

    assert out["tool"] == "audit_evidence"
    assert out["ignored_params"] == ["produced_at", "run_id", "state_client_id"]
    texto = json.dumps(out)
    assert SELLO_DEL_LLAMADOR["run_id"] not in texto
    assert SELLO_DEL_LLAMADOR["produced_at"] not in texto
