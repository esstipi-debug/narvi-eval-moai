"""Sin clave de API, un pedido publico no deja escrita la aprobacion de un sitio en el servidor.

Pendiente P-16 de ``specs/003-frontera-determinista/plan.md``, cerrado por decision del usuario
el 2026-11-14 (textual: "Negarlo sin clave"). ``price_watch`` auto-aprueba un sitio nunca visto
escribiendo ``config/sites/<dominio>.yaml`` (``src/pricing_intel/acquire/auto_approve.py``), y por
``POST /api/jobs`` sin ``LINCHPIN_API_KEY`` ni ``KERN_API_KEY`` eso lo pedia cualquiera: una
aprobacion persistente en el registro de sitios del servidor, que despues lee el ciclo programado.

Opcion (a) del pedido: se niega SOLO la escritura. Sin clave, un sitio ya aprobado sigue
corriendo igual (no hay nada que escribir); uno nuevo no se aprueba -- ni se lee su robots.txt
-- y la corrida contesta ``needs_clarification`` nombrando la herramienta y la clave que falta,
con la forma de P-15. Con clave, nada cambia.

La negativa vive en la escritura misma (``src/caller_context.py``, una variable de contexto que el
orquestador marca durante una corrida sin clave), asi que cualquier camino que llegue a ella
queda cubierto. Que herramientas llegan se DERIVA del codigo con el mismo recorrido de P-15
(``scm_agent/server_connection.py``, segundo sumidero): y un test se pone rojo si aparece otra
llamada a la escritura que ninguna herramienta alcanza, o otra funcion que arme la ruta de una
aprobacion (un escritor nuevo).
"""

from __future__ import annotations

import ast
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from scm_agent import server_connection
from scm_agent.tools import build_default_registry

RAIZ = Path(__file__).resolve().parents[1]
_REGISTRO = build_default_registry()
_PAQUETES = ("jobs", "src", "scm_agent", "webapp", "nosilo_core", "packs")
_ESCRITURA = ("src/pricing_intel/acquire/auto_approve.py", "auto_approve_site")
NOW = datetime(2026, 7, 14, 12, 0, 0, tzinfo=timezone.utc)

_PRODUCT_HTML = """<html><head><title>Widget</title>
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"Product","name":"Widget",
 "offers":{"@type":"Offer","price":"9.99","priceCurrency":"USD"}}
</script></head><body><h1>Widget</h1></body></html>"""


# -- el conjunto se deriva del codigo (segundo sumidero de P-15) ----------------------------


def test_price_watch_llega_a_la_escritura_de_una_aprobacion():
    sitios = server_connection.approval_write_sites(_REGISTRO.get("price_watch"))

    assert {(s.archivo, s.funcion) for s in sitios} >= {_ESCRITURA}


def test_ninguna_otra_herramienta_llega_a_esa_escritura():
    """Control del otro lado, y la mitad de P-15 que no cambia: los sitios de conexion siguen
    siendo solo de conexion."""
    marcadas = {t.key for t in _REGISTRO.list() if server_connection.approval_write_sites(t)}

    assert marcadas == {"price_watch"}
    assert server_connection.connection_systems(_REGISTRO.get("price_watch")) == ()


def _propias(funcion: ast.AST):
    pila = list(ast.iter_child_nodes(funcion))
    while pila:
        nodo = pila.pop()
        if isinstance(nodo, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        yield nodo
        pila.extend(ast.iter_child_nodes(nodo))


def _llamadas(nombre: str) -> set[tuple[str, str]]:
    """(archivo, funcion mas interna) de cada llamada a ``nombre`` / ``x.nombre`` del repo."""
    sitios: set[tuple[str, str]] = set()
    for paquete in _PAQUETES:
        for archivo in sorted((RAIZ / paquete).rglob("*.py")):
            relativo = archivo.relative_to(RAIZ).as_posix()
            arbol = ast.parse(archivo.read_text(encoding="utf-8"))
            for funcion in ast.walk(arbol):
                if not isinstance(funcion, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for nodo in _propias(funcion):
                    if isinstance(nodo, ast.Call) and (
                        (isinstance(nodo.func, ast.Name) and nodo.func.id == nombre)
                        or (isinstance(nodo.func, ast.Attribute) and nodo.func.attr == nombre)
                    ):
                        sitios.add((relativo, funcion.name))
    return sitios


def test_toda_llamada_a_la_escritura_la_alcanza_una_herramienta():
    hechas = _llamadas("_write_config")
    alcanzadas = {
        (s.archivo, s.funcion) for t in _REGISTRO.list() for s in server_connection.approval_write_sites(t)
    }

    assert hechas, "control: el escaneo encuentra la escritura de hoy"
    assert hechas <= alcanzadas, sorted(hechas - alcanzadas)


def test_solo_dos_funciones_arman_la_ruta_de_una_aprobacion():
    """La alarma de un escritor nuevo: la ruta de ``config/sites/<dominio>.yaml`` la arma
    ``base._config_path``, y hoy la usan una lectura y la unica escritura. Una tercera funcion
    que la arme pone esto rojo hasta que alguien decida si escribe y quede cubierta."""
    assert _llamadas("_config_path") == {
        ("src/pricing_intel/acquire/base.py", "load_site_config"),
        _ESCRITURA,
    }


_HILOS = {"ThreadPoolExecutor", "ProcessPoolExecutor", "Thread", "run_in_executor", "to_thread", "submit"}


def test_la_escritura_corre_en_el_hilo_de_la_corrida():
    """Revision de seguridad de P-16: la marca de corrida anonima es una ``ContextVar``, y un
    hilo nuevo (``ThreadPoolExecutor.submit``, ``threading.Thread``) no la hereda. La guardia
    actua mientras el tramo de ``price_watch`` hasta la escritura sea de llamadas directas, en
    el hilo de la corrida: si alguien lo mueve a un ejecutor, esto se pone rojo antes de que la
    guardia deje de actuar en silencio."""
    import inspect
    import textwrap

    from jobs import price_watch
    from scm_agent import tools
    from src.pricing_intel.acquire import auto_approve

    tramo = (
        (tools._price_watch_prepare, "prepare"),
        (price_watch.prepare, "auto_approve_site"),
        (auto_approve.auto_approve_site, "_write_config"),
    )
    for funcion, siguiente in tramo:
        arbol = ast.parse(textwrap.dedent(inspect.getsource(funcion)))
        nombres = {n.id for n in ast.walk(arbol) if isinstance(n, ast.Name)}
        nombres |= {n.attr for n in ast.walk(arbol) if isinstance(n, ast.Attribute)}
        llamadas = {
            n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", None)
            for n in ast.walk(arbol) if isinstance(n, ast.Call)
        }

        assert not nombres & _HILOS, (funcion.__qualname__, sorted(nombres & _HILOS))
        assert siguiente in llamadas, f"{funcion.__qualname__} ya no llama a {siguiente} directo"


def test_la_negativa_vive_en_la_escritura_misma():
    """Si la guardia se mudara a un llamador, un camino nuevo a la escritura no la tendria."""
    fuente = (RAIZ / "src/pricing_intel/acquire/auto_approve.py").read_text(encoding="utf-8")
    arbol = ast.parse(fuente)
    con_guardia = {
        f.name for f in ast.walk(arbol)
        if isinstance(f, ast.FunctionDef) and any(
            isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr == "refuse_write_if_anonymous"
            for n in ast.walk(f)
        )
    }

    assert {"_write_config", "auto_approve_site"} <= con_guardia


# -- la escritura: lo que hace con y sin clave ------------------------------------------------


class _Robots:
    def __init__(self) -> None:
        self.leidos: list[str] = []

    def __call__(self, robots_url: str, user_agent: str) -> bool:
        self.leidos.append(robots_url)
        return True


def test_fuera_de_una_corrida_sin_clave_escribe_como_siempre(tmp_path):
    from src.pricing_intel.acquire.auto_approve import auto_approve_site

    resultado = auto_approve_site("https://nuevo.example.test/", config_dir=tmp_path, robots_reader=_Robots())

    assert resultado.approved and (tmp_path / "nuevo.example.test.yaml").exists()


def test_sin_clave_no_escribe_ni_lee_robots(tmp_path):
    from src import caller_context
    from src.pricing_intel.acquire.auto_approve import auto_approve_site

    robots = _Robots()
    with caller_context.anonymous_caller(), pytest.raises(caller_context.AnonymousWriteRefused) as negativa:
        auto_approve_site("https://nuevo.example.test/", config_dir=tmp_path, robots_reader=robots)

    assert list(tmp_path.iterdir()) == []
    assert robots.leidos == []
    assert "nuevo.example.test" in negativa.value.reason and "LINCHPIN_API_KEY" in negativa.value.instead
    assert caller_context.is_anonymous() is False, "el contexto no se filtra fuera de la corrida"


def test_sin_clave_un_sitio_ya_aprobado_no_necesita_escribir(tmp_path):
    from src import caller_context
    from src.pricing_intel.acquire.auto_approve import auto_approve_site

    auto_approve_site("https://ya.example.test/", config_dir=tmp_path, robots_reader=_Robots())
    antes = (tmp_path / "ya.example.test.yaml").read_text(encoding="utf-8")

    with caller_context.anonymous_caller():
        resultado = auto_approve_site("https://ya.example.test/", config_dir=tmp_path, robots_reader=_Robots())

    assert resultado.approved and resultado.reason == "config_already_exists"
    assert (tmp_path / "ya.example.test.yaml").read_text(encoding="utf-8") == antes


def test_la_escritura_tambien_se_niega_si_alguien_la_llama_directo(tmp_path):
    from datetime import date

    from src import caller_context
    from src.pricing_intel.acquire import auto_approve

    with caller_context.anonymous_caller(), pytest.raises(caller_context.AnonymousWriteRefused):
        auto_approve._write_config("x.example.test", tmp_path, tmp_path / "x.example.test.yaml", 5.0, date(2026, 1, 1))

    assert list(tmp_path.iterdir()) == []


# -- de punta a punta: el orquestador y /api/jobs --------------------------------------------


@pytest.fixture
def aislado(tmp_path, monkeypatch):
    """Sin red ni estado compartido: el rastreo es un doble y los almacenes van a tmp."""
    from jobs import price_watch as pw
    from src.pricing_intel import ledger as ledger_module
    from src.pricing_intel.match import sku_map as sku_map_module

    rastreos: list[str] = []

    def _rastreo(seed, **kwargs):
        rastreos.append(seed)
        return pd.DataFrame([{"url": f"{seed}p/1", "status": 200, "title": "Widget", "page_html": _PRODUCT_HTML}])

    # Subclases y no `functools.partial`: desde P-29 una corrida sin clave le pide
    # `for_this_run()` a la misma clase, y un parcial no lo tiene.
    class _Ledger(ledger_module.PriceLedger):
        def __init__(self, base_path=tmp_path / "ledger"):
            super().__init__(base_path)

    class _SkuMap(sku_map_module.SkuMap):
        def __init__(self, base_path=tmp_path / "sku_map"):
            super().__init__(base_path)

    monkeypatch.setattr(pw, "_crawl_domain", _rastreo)
    monkeypatch.setattr(ledger_module, "PriceLedger", _Ledger)
    monkeypatch.setattr(sku_map_module, "SkuMap", _SkuMap)
    return {"sitios": tmp_path / "sitios", "rastreos": rastreos}


class _SinConocimiento:
    def ground_citations(self, keywords, brief, limit=5):
        return []

    def ground_citations_detailed(self, keywords, brief, limit=5):
        return []

    def warnings(self):
        return []


def _orquestador():
    from nosilo_core import llm
    from scm_agent import Orchestrator

    return Orchestrator(
        registry=_REGISTRO, provider=llm.RulesFallback(), knowledge=_SinConocimiento(), clients_root=None,
    )


def _correr(tmp_path, aislado, dominio: str, *, server_writes: bool, robots=None):
    return _orquestador().run(
        "watch competitor prices via a price watch cycle", job_type="price_watch", out_dir=tmp_path / "out",
        overrides={
            "seed_url": f"https://{dominio}/", "config_dir": aislado["sitios"],
            "robots_reader": robots or _Robots(), "now": NOW,
        },
        surface="public", server_writes=server_writes,
    )


def test_sin_clave_un_sitio_nuevo_no_se_aprueba_y_la_corrida_lo_dice(tmp_path, aislado):
    robots = _Robots()

    res = _correr(tmp_path, aislado, "nuevo.example.test", server_writes=False, robots=robots)

    assert res.status == "needs_clarification", res.summary
    assert res.tool == "price_watch"
    assert "price_watch" in res.summary and "nuevo.example.test" in res.summary
    assert res.clarifications and "LINCHPIN_API_KEY" in res.clarifications[0]
    assert not aislado["sitios"].exists() or list(aislado["sitios"].iterdir()) == []
    assert robots.leidos == [] and aislado["rastreos"] == []


def test_sin_clave_un_sitio_ya_aprobado_corre_igual(tmp_path, aislado):
    from src.pricing_intel.acquire.auto_approve import auto_approve_site

    auto_approve_site("https://ya.example.test/", config_dir=aislado["sitios"], robots_reader=_Robots())
    aprobacion = aislado["sitios"] / "ya.example.test.yaml"
    antes = aprobacion.read_text(encoding="utf-8")

    res = _correr(tmp_path, aislado, "ya.example.test", server_writes=False)

    assert res.status == "ok", res.summary
    assert aislado["rastreos"] == ["https://ya.example.test/"]
    assert aprobacion.read_text(encoding="utf-8") == antes


def test_con_clave_un_sitio_nuevo_se_aprueba_como_siempre(tmp_path, aislado):
    res = _correr(tmp_path, aislado, "nuevo.example.test", server_writes=True)

    assert res.status == "ok", res.summary
    assert (aislado["sitios"] / "nuevo.example.test.yaml").exists()


def test_por_omision_una_corrida_local_escribe_como_siempre(tmp_path, aislado):
    res = _orquestador().run(
        "watch competitor prices via a price watch cycle", job_type="price_watch", out_dir=tmp_path / "out",
        overrides={"seed_url": "https://local.example.test/", "config_dir": aislado["sitios"],
                   "robots_reader": _Robots(), "now": NOW},
    )

    assert res.status == "ok", res.summary
    assert (aislado["sitios"] / "local.example.test.yaml").exists()


def test_el_contexto_sin_clave_no_sobrevive_a_la_corrida(tmp_path, aislado):
    from src import caller_context

    _correr(tmp_path, aislado, "nuevo.example.test", server_writes=False)

    assert caller_context.is_anonymous() is False


@pytest.fixture
def web(monkeypatch, tmp_path):
    pytest.importorskip("fastapi")
    try:
        import python_multipart  # noqa: F401
    except ImportError:
        pytest.importorskip("multipart")
    from fastapi.testclient import TestClient

    from src.pricing_intel.acquire import base
    from webapp import security
    from webapp.app import app

    security.reset_rate_limit()
    monkeypatch.setattr(security, "RATE_LIMIT", 0)
    monkeypatch.setattr(security, "API_KEY", "")
    # `config_dir` no llega por /api/jobs (strip_filesystem_params): el job usa el de omision.
    monkeypatch.setattr(base, "DEFAULT_SITES_CONFIG_DIR", tmp_path / "sitios")
    return TestClient(app), tmp_path / "sitios"


def test_api_jobs_sin_clave_no_deja_una_aprobacion_escrita(web):
    cliente, sitios = web

    r = cliente.post("/api/jobs", data={
        "brief": "watch competitor prices", "job_type": "price_watch",
        "params": '{"seed_url": "https://nuevo-por-http.example.test/"}',
    })

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "needs_clarification" and body["tool"] == "price_watch"
    assert "LINCHPIN_API_KEY" in body["clarifications"][0]
    assert not sitios.exists() or list(sitios.iterdir()) == []


@pytest.mark.parametrize(("clave", "esperado"), [("", False), ("clave-de-prueba", True)])
def test_el_puente_mcp_pasa_la_misma_senal(monkeypatch, clave, esperado):
    import json

    from nosilo_core.types import JobResult
    from webapp import mcp_server, security

    monkeypatch.setattr(security, "API_KEY", clave)
    vistos: list[bool] = []

    class _Espia:
        def run(self, brief, *, server_writes=True, job_type=None, **_):
            vistos.append(server_writes)
            return JobResult(status="ok", tool=job_type, confidence=1.0, deliverables={}, summary="")

    json.loads(mcp_server._run_analysis_tool_sync(_Espia(), "excess_obsolete", mcp_server.KernAnalysisInput(rows=[{"a": 1}])))

    assert vistos == [esperado]
