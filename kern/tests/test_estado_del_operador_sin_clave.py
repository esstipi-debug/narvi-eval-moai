"""Sin clave de API, un pedido publico no deja estado del operador en el servidor (pendiente P-29).

Plan ``specs/003-frontera-determinista/plan.md``, P-29, decidido por el usuario el 2026-11-14
("Negarlo tambien"). P-16 cerro la aprobacion de un sitio nuevo. Sobre un sitio YA aprobado, una
corrida anonima de ``price_watch`` seguia escribiendo en los almacenes del servidor:

- los pares de homologacion que salen del ``our_catalog`` del llamador (``SkuMap``);
- las observaciones de precio (``PriceLedger``);
- sus eventos.

Todo eso lo lee despues el ciclo programado, asi que era una via para plantarle datos al operador.
Y de paso le devolvia los del operador: el reporte trae todos los pares confirmados del almacen
con su ultimo precio. ``price_intelligence`` escribia igual en el ledger.

Opcion (a), como P-16: la corrida sigue y devuelve su resultado de solo lectura, sobre almacenes
que viven solo para ella (``SkuMap.for_this_run``, ``PriceLedger.for_this_run``, un ``EventLedger``
en memoria), y el resumen lo dice.

La negativa vive en la escritura misma. En una corrida anonima, ``SkuMap.record`` y
``PriceLedger.append`` sobre un almacen del servidor levantan ``AnonymousWriteRefused``, que el
orquestador contesta ``needs_clarification``. Que herramientas llegan a esas escrituras se deriva
con el recorrido de P-15, como tercer sumidero (``server_connection.store_write_sites``).

La suite corre con la app abierta (``tests/conftest.py``), asi que los pedidos sin clave por
``/api/jobs`` de este archivo son los del modo abierto de desarrollo. En produccion, sin clave,
``/api/jobs`` ya contesta 401 ("cerrar por defecto"): esto es la defensa en profundidad.
"""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import re
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import httpx
import pandas as pd
import pytest

from scm_agent import server_connection
from scm_agent.tools import build_default_registry
from src import caller_context
from src.pricing_intel.ledger import PriceLedger
from src.pricing_intel.match.sku_map import AUTO_CONFIRMED_BY, SkuMap
from src.pricing_intel.models import CompetitorOffer, MatchCandidate

RAIZ = Path(__file__).resolve().parents[1]
_REGISTRO = build_default_registry()
_PAQUETES = ("jobs", "src", "scm_agent", "webapp", "nosilo_core", "packs")
NOW = datetime(2026, 7, 14, 12, 0, 0, tzinfo=timezone.utc)
VALID_EAN13 = "4006381333931"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pricing_intel"

#: Las herramientas que llegan a las escrituras del estado del operador, y lo que hacen en una
#: corrida anonima. Una herramienta nueva que llegue tiene que entrar aca con su decision: si no
#: le da a la corrida almacenes propios, la escritura se niega y la herramienta queda negada entera.
_DECLARADAS = {
    "price_watch": "corre sobre almacenes de la corrida: no guarda pares, precios ni eventos",
    "price_intelligence": "corre sobre un ledger de la corrida: no guarda observaciones",
}
_CLASES = {
    ("src.pricing_intel.match.sku_map", "SkuMap"): "record",
    ("src.pricing_intel.ledger", "PriceLedger"): "append",
}
_DONDE = {
    "record": ("src/pricing_intel/match/sku_map.py", "SkuMap"),
    "append": ("src/pricing_intel/ledger.py", "PriceLedger"),
}
_NADA_SE_GUARDO = "Nothing from this run was saved on this server"


def _candidato(**cambios: object) -> MatchCandidate:
    datos: dict[str, object] = dict(
        our_product_id="SKU-OPERADOR", competitor_sku_ref="https://ya.example.test/p/del-operador",
        site="ya.example.test", method="gtin", score=0.99, status="confirmed",
        reason=f"gtin_exact_match:{VALID_EAN13}", confirmed_by=AUTO_CONFIRMED_BY, confirmed_at=NOW,
    )
    datos.update(cambios)
    return MatchCandidate(**datos)  # type: ignore[arg-type]


def _oferta(**cambios: object) -> CompetitorOffer:
    datos: dict[str, object] = dict(
        observed_at=NOW, site="ya.example.test", competitor_sku_ref="https://ya.example.test/p/del-operador",
        matched_product_id="SKU-OPERADOR", match_confidence=0.95, price=Decimal("19.99"), currency="USD",
        price_normalized=Decimal("19.99"), shipping=Decimal("4.50"), availability="InStock",
        promo_flag=False, list_price=Decimal("24.99"), acquisition_tier="L1", extractor="jsonld",
        extractor_version="extruct==0.18.0", extraction_confidence=0.98,
    )
    datos.update(cambios)
    return CompetitorOffer(**datos)  # type: ignore[arg-type]


def _filas(base_de_datos: Path, tabla: str) -> int:
    """Las filas de ``tabla``; 0 si la base nunca se creo."""
    if not base_de_datos.exists():
        return 0
    with contextlib.closing(sqlite3.connect(base_de_datos)) as conexion:
        return conexion.execute(f"SELECT COUNT(*) FROM {tabla}").fetchone()[0]


# -- la escritura se niega a si misma ---------------------------------------------------------


def test_sin_clave_el_sku_map_del_servidor_no_acepta_un_par(tmp_path):
    almacen = SkuMap(tmp_path / "sku_map")
    try:
        with caller_context.anonymous_caller(), pytest.raises(caller_context.AnonymousWriteRefused) as negativa:
            almacen.record(_candidato())
        assert almacen.list_all_confirmed() == []
    finally:
        almacen.close()

    assert "SKU map" in negativa.value.reason
    assert "LINCHPIN_API_KEY" in negativa.value.instead


def test_sin_clave_el_ledger_del_servidor_no_acepta_un_precio(tmp_path):
    ledger = PriceLedger(tmp_path / "ledger")
    try:
        with caller_context.anonymous_caller(), pytest.raises(caller_context.AnonymousWriteRefused) as negativa:
            ledger.append([_oferta()])
        assert ledger.latest_by_sku("ya.example.test", "https://ya.example.test/p/del-operador") is None
    finally:
        ledger.close()

    assert "price ledger" in negativa.value.reason
    assert _filas(tmp_path / "ledger" / "index.sqlite3", "batches") == 0


def test_fuera_de_una_corrida_sin_clave_escriben_como_siempre(tmp_path):
    almacen, ledger = SkuMap(tmp_path / "sku_map"), PriceLedger(tmp_path / "ledger")
    try:
        almacen.record(_candidato())
        ledger.append([_oferta()])

        assert len(almacen.list_all_confirmed()) == 1
        assert ledger.latest_by_sku("ya.example.test", "https://ya.example.test/p/del-operador") is not None
    finally:
        almacen.close()
        ledger.close()


def test_los_almacenes_de_la_corrida_aceptan_sin_clave_y_se_borran_al_cerrar():
    with caller_context.anonymous_caller():
        almacen, ledger = SkuMap.for_this_run(), PriceLedger.for_this_run()
        try:
            almacen.record(_candidato())
            ledger.append([_oferta()])
            assert len(almacen.list_all_confirmed()) == 1
        finally:
            bases = (almacen.base_path, ledger.base_path)
            almacen.close()
            ledger.close()

    assert not any(base.exists() for base in bases)


@pytest.mark.parametrize("clase", [SkuMap, PriceLedger])
def test_si_abrir_el_almacen_de_la_corrida_falla_no_queda_su_carpeta(monkeypatch, clase):
    from src.pricing_intel import run_scoped

    creadas: list[Path] = []
    original = run_scoped.make_dir

    def _anotada(prefix: str) -> Path:
        creadas.append(original(prefix))
        return creadas[-1]

    def _falla(self, base_path):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(run_scoped, "make_dir", _anotada)
    monkeypatch.setattr(clase, "__init__", _falla)

    with pytest.raises(sqlite3.OperationalError):
        clase.for_this_run()

    assert creadas and not creadas[0].exists()


def test_si_no_se_puede_borrar_la_carpeta_de_la_corrida_lo_dice(tmp_path, monkeypatch, caplog):
    from src.pricing_intel import run_scoped

    carpeta = tmp_path / "corrida"
    carpeta.mkdir()
    monkeypatch.setattr(run_scoped.shutil, "rmtree", lambda path, ignore_errors=False: None)

    with caplog.at_level("WARNING", logger="src.pricing_intel.run_scoped"):
        run_scoped.remove_dir(carpeta, "a run's own SKU map")

    assert any("a run's own SKU map" in r.getMessage() for r in caplog.records)


def test_dos_corridas_no_comparten_almacen():
    primero, segundo = SkuMap.for_this_run(), SkuMap.for_this_run()
    try:
        primero.record(_candidato())

        assert segundo.list_all_confirmed() == []
        assert primero.base_path != segundo.base_path
    finally:
        primero.close()
        segundo.close()


# -- de punta a punta: price_watch por el orquestador ----------------------------------------


_PAGINA = (
    '<html><head><title>Acme Widget Pro 3000</title>'
    '<script type="application/ld+json">'
    '{"@context":"https://schema.org","@type":"Product",'
    '"name":"Acme Widget Pro 3000 Deluxe Edition","brand":"Acme",'
    '"offers":{"@type":"Offer","price":"249.00","priceCurrency":"USD",'
    f'"gtin13":"{VALID_EAN13}","availability":"https://schema.org/InStock"}}}}'
    '</script></head><body><h1>Acme Widget Pro 3000</h1></body></html>'
)


class _Robots:
    def __call__(self, robots_url: str, user_agent: str) -> bool:
        return True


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


@pytest.fixture
def servidor(tmp_path, monkeypatch):
    """Los almacenes DEL SERVIDOR van a tmp; el rastreo y la red son dobles.

    Subclases y no ``functools.partial``: una corrida anonima pide ``for_this_run()`` a la misma
    clase, y un parcial no lo tiene.
    """
    from jobs import price_watch as pw
    from scm_agent import events
    from src.pricing_intel import ledger as ledger_module
    from src.pricing_intel.acquire.auto_approve import auto_approve_site
    from src.pricing_intel.match import sku_map as sku_map_module

    raiz = tmp_path / "servidor"
    bases = {"sku_map": raiz / "sku_map", "ledger": raiz / "ledger", "eventos": raiz / "events.sqlite3"}

    class _SkuMapDelServidor(sku_map_module.SkuMap):
        def __init__(self, base_path=bases["sku_map"]):
            super().__init__(base_path)

    class _LedgerDelServidor(ledger_module.PriceLedger):
        def __init__(self, base_path=bases["ledger"]):
            super().__init__(base_path)

    class _EventosDelServidor(events.EventLedger):
        def __init__(self, path=bases["eventos"], **kwargs):
            super().__init__(path, **kwargs)

    monkeypatch.setattr(sku_map_module, "SkuMap", _SkuMapDelServidor)
    monkeypatch.setattr(ledger_module, "PriceLedger", _LedgerDelServidor)
    monkeypatch.setattr(pw, "EventLedger", _EventosDelServidor)
    monkeypatch.setattr(pw, "_crawl_domain", lambda seed, **kwargs: pd.DataFrame([{
        "url": f"{seed}p/aw-3000", "status": 200, "title": "Acme Widget Pro 3000", "page_html": _PAGINA,
    }]))

    sitios = tmp_path / "sitios"
    auto_approve_site("https://ya.example.test/", config_dir=sitios, robots_reader=_Robots())
    cliente = httpx.Client(transport=httpx.MockTransport(lambda pedido: httpx.Response(200, text=_PAGINA)))
    yield {
        **bases, "sitios": sitios, "cliente": cliente, "salida": tmp_path / "salida",
        "SkuMap": _SkuMapDelServidor, "PriceLedger": _LedgerDelServidor,
    }
    cliente.close()


def _vigilar(servidor, *, server_writes: bool):
    from src.pricing_intel.match.fuzzy import ProductAttributes

    return _orquestador().run(
        "watch competitor prices via a price watch cycle", job_type="price_watch", out_dir=servidor["salida"],
        overrides={
            "seed_url": "https://ya.example.test/", "config_dir": servidor["sitios"],
            "robots_reader": _Robots(), "now": NOW, "http_client": servidor["cliente"],
            "our_catalog": [ProductAttributes("our-acme", "Acme Widget Pro 3000 Deluxe Edition", "Acme", {})],
            "our_gtins": {"our-acme": VALID_EAN13},
            "our_prices": {"our-acme": Decimal("260.00")},
        },
        surface="public", server_writes=server_writes,
    )


def _pares_de_la_corrida(res) -> set[str]:
    return {o.matched_product_id for o in res.report.cycle.outcomes}


def test_sin_clave_price_watch_corre_y_no_deja_nada_en_el_servidor(servidor):
    res = _vigilar(servidor, server_writes=False)

    assert res.status == "ok", res.summary
    assert _NADA_SE_GUARDO in res.summary
    assert _pares_de_la_corrida(res) == {"our-acme"}, "la corrida homologo y vigilo de verdad"
    assert {o.status for o in res.report.cycle.outcomes} == {"accepted"}, "y observo un precio"
    assert _filas(servidor["sku_map"] / "sku_map.sqlite3", "sku_map") == 0
    assert _filas(servidor["ledger"] / "index.sqlite3", "batches") == 0
    assert _filas(servidor["ledger"] / "index.sqlite3", "latest") == 0
    assert _filas(servidor["eventos"], "events") == 0


def test_sin_clave_el_rastreo_va_a_un_archivo_propio_que_se_borra(servidor, monkeypatch):
    """El archivo de rastreo por omision es uno solo en el servidor: ahi quedaban las paginas del
    llamador, y dos corridas sin clave a la vez leian las del otro (revision de P-29)."""
    from jobs import price_watch as pw

    archivos: list[Path] = []
    rastreo = pw._crawl_domain

    def _anotado(seed, **kwargs):
        archivos.append(kwargs["output_file"])
        if kwargs["output_file"] != pw.DEFAULT_CRAWL_OUTPUT_FILE:  # el de omision vive en data/
            kwargs["output_file"].write_text("{}", encoding="utf-8")
        return rastreo(seed, **kwargs)

    monkeypatch.setattr(pw, "_crawl_domain", _anotado)

    _vigilar(servidor, server_writes=False)
    _vigilar(servidor, server_writes=False)
    _vigilar(servidor, server_writes=True)

    primero, segundo, con_clave = archivos
    assert primero != segundo and not primero.exists() and not segundo.exists()
    assert pw.DEFAULT_CRAWL_OUTPUT_FILE not in (primero, segundo)
    assert con_clave == pw.DEFAULT_CRAWL_OUTPUT_FILE, "con clave, el rastreo va donde siempre"


def test_con_clave_price_watch_guarda_como_siempre(servidor):
    res = _vigilar(servidor, server_writes=True)

    assert res.status == "ok", res.summary
    assert _NADA_SE_GUARDO not in res.summary
    assert _filas(servidor["sku_map"] / "sku_map.sqlite3", "sku_map") >= 1
    assert _filas(servidor["ledger"] / "index.sqlite3", "batches") >= 1


def _sembrar_al_operador(servidor) -> None:
    """Un par confirmado del operador y su ultimo precio, en los almacenes del servidor."""
    almacen, ledger = servidor["SkuMap"](), servidor["PriceLedger"]()
    try:
        almacen.record(_candidato())
        ledger.append([_oferta()])
    finally:
        almacen.close()
        ledger.close()


def test_sin_clave_el_reporte_no_trae_los_pares_del_operador(servidor):
    _sembrar_al_operador(servidor)

    res = _vigilar(servidor, server_writes=False)

    assert res.status == "ok", res.summary
    assert "SKU-OPERADOR" not in _pares_de_la_corrida(res)
    assert _filas(servidor["sku_map"] / "sku_map.sqlite3", "sku_map") == 1, "lo del operador sigue intacto"


def test_con_clave_el_reporte_trae_los_pares_del_operador(servidor):
    """El control: lo que la corrida anonima no ve, una con clave si lo ve."""
    _sembrar_al_operador(servidor)

    res = _vigilar(servidor, server_writes=True)

    assert res.status == "ok", res.summary
    assert {"SKU-OPERADOR", "our-acme"} <= _pares_de_la_corrida(res)


# -- de punta a punta: price_intelligence por el orquestador y por /api/jobs -----------------


@pytest.fixture
def ledger_del_servidor(tmp_path, monkeypatch):
    from src.pricing_intel import ledger as ledger_module

    base = tmp_path / "servidor" / "ledger"

    class _LedgerDelServidor(ledger_module.PriceLedger):
        def __init__(self, base_path=base):
            super().__init__(base_path)

    monkeypatch.setattr(ledger_module, "PriceLedger", _LedgerDelServidor)
    return base


def _refs(tmp_path) -> Path:
    ruta = tmp_path / "refs.csv"
    pd.DataFrame([{
        "product_id": "SKU-100", "competitor_url": "https://example-retailer.test/p/aw-3000",
        "our_price": 210.00, "html_path": str(FIXTURES / "jsonld_clean.html"),
    }]).to_csv(ruta, index=False)
    return ruta


def _inteligencia(tmp_path, *, server_writes: bool):
    return _orquestador().run(
        "competitor price intelligence for my catalog", job_type="price_intelligence",
        data_path=str(_refs(tmp_path)), out_dir=tmp_path / "salida", overrides={"now": NOW},
        surface="public", server_writes=server_writes,
    )


def test_sin_clave_price_intelligence_no_guarda_observaciones(tmp_path, ledger_del_servidor):
    res = _inteligencia(tmp_path, server_writes=False)

    assert res.status == "ok", res.summary
    assert _NADA_SE_GUARDO in res.summary
    assert {o.matched_product_id for o in res.report.offers} == {"SKU-100"}, "observo el precio"
    assert _filas(ledger_del_servidor / "index.sqlite3", "batches") == 0


def test_con_clave_price_intelligence_guarda_como_siempre(tmp_path, ledger_del_servidor):
    res = _inteligencia(tmp_path, server_writes=True)

    assert res.status == "ok", res.summary
    assert _filas(ledger_del_servidor / "index.sqlite3", "batches") == 1


@pytest.fixture
def web(monkeypatch):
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


def test_api_jobs_sin_clave_no_deja_observaciones_en_el_servidor(web, tmp_path, ledger_del_servidor):
    r = web.post(
        "/api/jobs",
        data={"brief": "competitor price intelligence", "job_type": "price_intelligence"},
        files={"file": ("refs.csv", _refs(tmp_path).read_bytes(), "text/csv")},
    )

    assert r.status_code == 200, r.text
    cuerpo = r.json()
    assert cuerpo["status"] == "ok" and cuerpo["tool"] == "price_intelligence", cuerpo
    assert _NADA_SE_GUARDO in cuerpo["summary"]
    assert _filas(ledger_del_servidor / "index.sqlite3", "batches") == 0


# -- el conjunto se deriva del codigo (tercer sumidero del recorrido de P-15) -----------------


def test_las_herramientas_que_llegan_al_estado_del_operador_son_las_declaradas():
    llegan = {t.key for t in _REGISTRO.list() if server_connection.store_write_sites(t)}

    assert llegan == set(_DECLARADAS)


def test_price_watch_llega_al_sku_map_y_al_ledger_y_price_intelligence_al_ledger():
    sistemas = {
        clave: {s.sistema for s in server_connection.store_write_sites(_REGISTRO.get(clave))}
        for clave in _DECLARADAS
    }

    assert sistemas == {
        "price_watch": {"this server's SKU map", "this server's price ledger"},
        "price_intelligence": {"this server's price ledger"},
    }


def test_los_otros_dos_sumideros_no_cambian():
    assert server_connection.connection_systems(_REGISTRO.get("price_watch")) == ()
    assert {t.key for t in _REGISTRO.list() if server_connection.approval_write_sites(t)} == {"price_watch"}


def _modulos():
    for paquete in _PAQUETES:
        for ruta in sorted((RAIZ / paquete).rglob("*.py")):
            yield ruta, ast.parse(ruta.read_text(encoding="utf-8"))


def _paquete(ruta: Path) -> str:
    return ".".join(ruta.relative_to(RAIZ).with_suffix("").parts[:-1])


def _importados(ruta: Path, arbol: ast.AST) -> dict[str, tuple[str, str]]:
    """Que clase nombra cada nombre importado del modulo: ``(modulo, nombre)``."""
    nombres: dict[str, tuple[str, str]] = {}
    for nodo in ast.walk(arbol):
        if isinstance(nodo, ast.ImportFrom):
            base = "." * nodo.level + (nodo.module or "")
            origen = importlib.util.resolve_name(base, _paquete(ruta)) if nodo.level else base
            for alias in nodo.names:
                nombres[alias.asname or alias.name] = (origen, alias.name)
    return nombres


def _funciones(arbol: ast.AST):
    """Cada ``def`` con los nodos que son suyos y no de un ``def`` de adentro."""
    for funcion in ast.walk(arbol):
        if isinstance(funcion, (ast.FunctionDef, ast.AsyncFunctionDef)):
            adentro = {
                id(n) for hija in ast.walk(funcion) if hija is not funcion
                and isinstance(hija, (ast.FunctionDef, ast.AsyncFunctionDef)) for n in ast.walk(hija)
            }
            yield funcion, [n for n in ast.walk(funcion) if id(n) not in adentro]


def _escrituras_tipadas() -> set[tuple[str, str]]:
    """``(archivo, funcion)`` de toda llamada a ``record``/``append`` sobre un parametro anotado
    con su clase, leida del codigo sin importarlo."""
    hechas: set[tuple[str, str]] = set()
    for ruta, arbol in _modulos():
        importados = _importados(ruta, arbol)
        for funcion, propios in _funciones(arbol):
            tipos: dict[str, str] = {}
            argumentos = funcion.args
            for arg in (*argumentos.posonlyargs, *argumentos.args, *argumentos.kwonlyargs):
                for parte in ast.walk(arg.annotation) if arg.annotation is not None else ():
                    if isinstance(parte, ast.Name) and importados.get(parte.id) in _CLASES:
                        tipos[arg.arg] = _CLASES[importados[parte.id]]
            for nodo in propios:
                if (
                    isinstance(nodo, ast.Call) and isinstance(nodo.func, ast.Attribute)
                    and isinstance(nodo.func.value, ast.Name) and tipos.get(nodo.func.value.id) == nodo.func.attr
                ):
                    hechas.add((ruta.relative_to(RAIZ).as_posix(), funcion.name))
    return hechas


def test_toda_escritura_tipada_del_repo_la_alcanza_una_herramienta():
    """El escaneo lee todo el repo y no solo lo que alcanza una herramienta: una escritura
    tipada nueva fuera de las herramientas aparece aca. Un receptor sin anotacion no lo ve
    ninguno de los dos -- ni este escaneo ni el recorrido --: a ese lo frena la guardia dentro
    de la escritura, que es la que manda."""
    hechas = _escrituras_tipadas()
    alcanzadas = {
        (s.archivo, s.funcion) for t in _REGISTRO.list() for s in server_connection.store_write_sites(t)
    }

    assert hechas, "el escaneo no encontro ninguna escritura: se rompio el escaneo, no el codigo"
    assert hechas <= alcanzadas, sorted(hechas - alcanzadas)


_SQL_QUE_ESCRIBE = re.compile(
    r"\b(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|UPDATE|DELETE\s+FROM|REPLACE\s+INTO)\s+(sku_map|batches|latest)\b",
    re.IGNORECASE,
)


def test_solo_record_y_las_dos_internas_de_append_escriben_esas_tablas():
    """La guardia cubre toda escritura porque no hay otra: si alguien escribe esas tablas desde
    otro lado, este test lo nombra."""
    escritores: set[tuple[str, str]] = set()
    for ruta, arbol in _modulos():
        for funcion, propios in _funciones(arbol):
            if any(isinstance(n, ast.Constant) and isinstance(n.value, str) and _SQL_QUE_ESCRIBE.search(n.value)
                   for n in propios):
                escritores.add((ruta.relative_to(RAIZ).as_posix(), funcion.name))

    assert escritores == {
        ("src/pricing_intel/match/sku_map.py", "record"),
        ("src/pricing_intel/ledger.py", "_write_batch"),
        ("src/pricing_intel/ledger.py", "_upsert_latest"),
    }


def test_las_escrituras_internas_del_ledger_solo_las_llama_append():
    llamadores: set[tuple[str, str]] = set()
    for ruta, arbol in _modulos():
        for funcion, propios in _funciones(arbol):
            if any(isinstance(n, ast.Attribute) and n.attr in {"_write_batch", "_upsert_latest"} for n in propios):
                llamadores.add((ruta.relative_to(RAIZ).as_posix(), funcion.name))

    assert llamadores == {("src/pricing_intel/ledger.py", "append")}


_HILOS = {"ThreadPoolExecutor", "ProcessPoolExecutor", "Thread", "run_in_executor", "to_thread", "submit"}


def _identificadores(arbol: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(arbol) if isinstance(n, ast.Name)} | {
        n.attr for n in ast.walk(arbol) if isinstance(n, ast.Attribute)
    }


def test_el_tramo_de_precios_corre_en_el_hilo_de_la_corrida():
    """Revision de seguridad de P-29: la marca de corrida anonima es una ``ContextVar``, y un hilo
    nuevo no la hereda. Ahi una herramienta que llegara a ``default_ledger()`` o a
    ``default_sku_map()`` escribiria sin guardia. Mientras el tramo sea de llamadas directas, en el
    hilo de la corrida, no puede pasar; si alguien lo mueve a un ejecutor, esto se pone rojo."""
    import inspect
    import textwrap

    from scm_agent import tools

    modulos = (
        "jobs/price_watch.py", "jobs/price_monitor.py", "jobs/price_intelligence.py",
        "src/pricing_intel/ledger.py", "src/pricing_intel/match/sku_map.py",
    )
    for relativa in modulos:
        nombres = _identificadores(ast.parse((RAIZ / relativa).read_text(encoding="utf-8")))
        assert not nombres & _HILOS, (relativa, sorted(nombres & _HILOS))
    for funcion in (
        tools._price_watch_run, tools._price_intelligence_run, tools._almacen_de_precios, tools._eventos_de_la_corrida,
    ):
        nombres = _identificadores(ast.parse(textwrap.dedent(inspect.getsource(funcion))))
        assert not nombres & _HILOS, (funcion.__qualname__, sorted(nombres & _HILOS))


def test_la_negativa_vive_en_la_escritura_misma_antes_de_escribir():
    for metodo, (archivo, clase) in _DONDE.items():
        arbol = ast.parse((RAIZ / archivo).read_text(encoding="utf-8"))
        cuerpo = next(n for n in arbol.body if isinstance(n, ast.ClassDef) and n.name == clase)
        funcion = next(n for n in cuerpo.body if isinstance(n, ast.FunctionDef) and n.name == metodo)
        llamadas = [n for n in ast.walk(funcion) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)]
        guardia = [n.lineno for n in llamadas if n.func.attr == "refuse_write_if_anonymous"]
        escrituras = [n.lineno for n in llamadas if n.func.attr in {"execute", "_write_batch", "_upsert_latest"}]

        assert guardia, f"{clase}.{metodo} perdio la guardia"
        assert escrituras and min(guardia) < min(escrituras), f"{clase}.{metodo} escribe antes de preguntar"
