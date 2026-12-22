"""Una URL que llega de afuera no hace que Kern le hable a una direccion privada.

`src/net_guard.py` (plan `specs/003-frontera-determinista`, PR-S). El defecto que lo
abrio: `price_watch` rastreaba el `seed_url` del llamador y la unica compuerta era
`robots.txt`, asi que `http://169.254.169.254/latest/meta-data/` -- el servicio de
metadatos de una nube -- recibia la visita del servidor. Lo mismo para toda direccion que
un llamador publico escribe: el Odoo de `POST /api/odoo-lead-time`, la tienda de
`POST /api/shopify-scan`, y el enlace de descarga masiva que esa tienda devuelve.

Dos mitades:

1. **la regla**, sobre `check_outbound_url` con un resolvedor doble: que entra y que no.
2. **los cuatro sitios que la usan**, cada uno con su costura de red reemplazada por un
   grabador: que la costura NO se llamo es la prueba de que la guardia corrio antes.

La suite corre con un resolvedor doble (`tests/conftest.py`); los tests que necesitan
otra respuesta la piden con `monkeypatch`, y uno pide el resolvedor real para
`localhost`, que resuelve en cualquier maquina sin salir a la red.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

from src import net_guard
from src.net_guard import OutboundURLRefused, check_outbound_url

PUBLICA = "93.184.216.34"


def _resolvedor(respuestas: dict[str, tuple[str, ...]]):
    def resolver(host: str) -> tuple[str, ...]:
        if host in respuestas:
            return respuestas[host]
        raise OSError(f"sin respuesta para {host}")
    return resolver


# -- 1. la regla --------------------------------------------------------------------------


@pytest.mark.parametrize("url", [
    "ftp://tienda.example/x",
    "file:///etc/passwd",
    "gopher://tienda.example/",
    "javascript:alert(1)",
    "//tienda.example/x",
    "tienda.example/x",
    "",
    None,
])
def test_solo_http_y_https(url):
    with pytest.raises(OutboundURLRefused):
        check_outbound_url(url)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/",
    "http://127.0.0.1:8069/web",
    "http://10.0.0.5/",
    "http://172.16.0.1/",
    "http://192.168.1.1/",
    "http://169.254.169.254/latest/meta-data/",
    "http://0.0.0.0/",
    "http://100.64.0.1/",
    "http://224.0.0.1/",
    "http://[::1]/",
    "http://[fe80::1]/",
    "http://[fc00::1]/",
    "http://[::ffff:127.0.0.1]/",
    "http://[64:ff9b::a00:5]/",
    "http://usuario:clave@127.0.0.1/",
    "http://[::10.0.0.5]/",
    "http://[fec0::1]/",
    "http://192.88.99.1/",
    "https://tienda.example@10.0.0.5/",
])
def test_una_ip_no_publica_se_rechaza_sin_consultar_el_dns(url, monkeypatch):
    def no_resolver(host):
        raise AssertionError(f"una IP literal no pasa por el DNS ({host})")

    monkeypatch.setattr(net_guard, "resolve_host", no_resolver)

    with pytest.raises(OutboundURLRefused):
        check_outbound_url(url)


def test_un_nombre_que_resuelve_a_una_red_propia_se_rechaza(monkeypatch):
    monkeypatch.setattr(net_guard, "resolve_host", _resolvedor({"intranet.example": ("10.0.0.5",)}))

    with pytest.raises(OutboundURLRefused) as exc:
        check_outbound_url("https://intranet.example/catalogo")

    assert "10.0.0.5" not in str(exc.value), "el rechazo no dice a donde apunta un nombre interno"


def test_basta_una_direccion_privada_entre_varias(monkeypatch):
    """Un nombre con varias direcciones: la conexion puede caer en cualquiera."""
    monkeypatch.setattr(net_guard, "resolve_host", _resolvedor({"mixto.example": (PUBLICA, "10.0.0.5")}))

    with pytest.raises(OutboundURLRefused):
        check_outbound_url("https://mixto.example/")


def test_un_nombre_que_no_resuelve_se_rechaza(monkeypatch):
    """Falla CERRADA: sin saber a donde apunta, no se sale."""
    monkeypatch.setattr(net_guard, "resolve_host", _resolvedor({}))

    with pytest.raises(OutboundURLRefused):
        check_outbound_url("https://no-existe.example/")


def test_privada_y_sin_resolver_se_rechazan_con_el_mismo_mensaje(monkeypatch):
    """Dos mensajes distintos serian un oraculo: dirian que nombres existen adentro."""
    monkeypatch.setattr(net_guard, "resolve_host", _resolvedor({"adentro.example": ("10.0.0.5",)}))
    mensajes = []
    for host in ("adentro.example", "no-existe.example"):
        with pytest.raises(OutboundURLRefused) as exc:
            check_outbound_url(f"https://{host}/")
        mensajes.append(str(exc.value).replace(host, "HOST"))

    assert mensajes[0] == mensajes[1]


def test_localhost_se_rechaza_con_el_resolvedor_real(monkeypatch):
    """El camino real, sin red: `localhost` resuelve desde el archivo de hosts."""
    monkeypatch.setattr(net_guard, "resolve_host", net_guard.system_resolve)

    with pytest.raises(OutboundURLRefused):
        check_outbound_url("http://localhost:8080/")


def test_lo_publico_pasa_sin_tocar_la_url(monkeypatch):
    monkeypatch.setattr(net_guard, "resolve_host", _resolvedor({"tienda.example": (PUBLICA,)}))

    assert check_outbound_url("HTTPS://tienda.example/p?id=1") == "HTTPS://tienda.example/p?id=1"
    assert check_outbound_url(f"http://{PUBLICA}:8080/") == f"http://{PUBLICA}:8080/"


def test_el_rechazo_no_repite_la_clave_que_trae_la_url():
    with pytest.raises(OutboundURLRefused) as exc:
        check_outbound_url("https://kern:clave-secreta@10.0.0.5/")

    assert "clave-secreta" not in str(exc.value)


def test_es_un_value_error_para_que_los_prepare_lo_traduzcan():
    """La constitucion (I.3) manda que `_<x>_prepare` mapee ValueError a needs_data."""
    assert issubclass(OutboundURLRefused, ValueError)


def test_la_suite_resuelve_con_un_doble_hermetico():
    """Control de la configuracion: sin el doble, cada test con un dominio inventado
    seria una consulta de DNS de verdad y, fallando cerrada, un rechazo."""
    assert net_guard.resolve_host is not net_guard.system_resolve
    assert net_guard.is_public_address(net_guard.resolve_host("shop.example.test")[0])
    assert not net_guard.is_public_address(net_guard.resolve_host("localhost")[0])


# -- 2. los sitios que la usan --------------------------------------------------------


class _AdvertoolsGrabador:
    """`advertools` falso: anota cada rastreo pedido y no escribe nada."""

    def __init__(self) -> None:
        self.rastreos: list[list[str]] = []

    def crawl(self, url_list, output_file_path, **kwargs):
        self.rastreos.append(list(url_list))


@pytest.fixture
def advertools(monkeypatch) -> _AdvertoolsGrabador:
    falso = _AdvertoolsGrabador()
    monkeypatch.setitem(sys.modules, "advertools", falso)
    return falso


@pytest.fixture
def robots_leidos(monkeypatch) -> list[str]:
    """`RobotFileParser.read` -- la unica E/S de red de la auto-aprobacion -- grabado."""
    from urllib.robotparser import RobotFileParser

    leidos: list[str] = []
    monkeypatch.setattr(RobotFileParser, "read", lambda self: leidos.append(self.url))
    return leidos


SITIO_APROBADO = (
    "domain: {dominio}\n"
    "robots_txt_respected: true\n"
    "robots_checked_at: '2026-07-01'\n"
    "tos_summary: 'auto-approved via robots.txt'\n"
    "tos_decision: limited\n"
    "rate_limit_seconds: 1.0\n"
    "max_tier_allowed: L1\n"
    "pii_policy: none\n"
)


def test_price_watch_no_va_a_buscar_el_robots_de_una_direccion_privada(tmp_path, robots_leidos, advertools):
    from jobs import price_watch

    with pytest.raises(OutboundURLRefused):
        price_watch.prepare("http://169.254.169.254/latest/meta-data/", {"config_dir": tmp_path})

    assert robots_leidos == []
    assert advertools.rastreos == []
    assert not list(tmp_path.glob("*.yaml")), "un sitio privado no queda aprobado"


def test_price_watch_no_rastrea_una_direccion_privada_aunque_este_aprobada(
    tmp_path, robots_leidos, advertools, monkeypatch,
):
    """La aprobacion ya escrita no la salva: la guardia esta en el rastreo mismo, y un
    nombre aprobado ayer puede apuntar hoy a una red propia."""
    from jobs import price_watch

    dominio = "intranet.example"
    (tmp_path / f"{dominio}.yaml").write_text(SITIO_APROBADO.format(dominio=dominio), encoding="utf-8")
    monkeypatch.setattr(net_guard, "resolve_host", _resolvedor({dominio: ("10.0.0.5",)}))

    with pytest.raises(OutboundURLRefused):
        price_watch.prepare(f"https://{dominio}/catalogo", {"config_dir": tmp_path})

    assert robots_leidos == []
    assert advertools.rastreos == []


def test_price_watch_por_el_agente_sale_needs_data_nombrando_el_rechazo(tmp_path, robots_leidos, advertools):
    from nosilo_core import llm
    from scm_agent import Orchestrator
    from scm_agent.tools import build_default_registry
    from tests.test_ruta_del_llamador_no_se_abre import _SinConocimiento

    res = Orchestrator(
        registry=build_default_registry(), provider=llm.RulesFallback(),
        knowledge=_SinConocimiento(), clients_root=None,
    ).run(
        "price watch", job_type="price_watch", out_dir=tmp_path / "out",
        # sin puerto: con puerto, la auto-aprobacion ya lo rechaza por caracteres
        overrides={"seed_url": "http://127.0.0.1/", "config_dir": tmp_path},
    )

    assert res.status == "needs_data"
    assert "not a public internet address" in " ".join(res.clarifications)
    assert robots_leidos == []
    assert advertools.rastreos == []


def test_un_sitio_publico_sigue_rastreandose(tmp_path, robots_leidos, advertools):
    """La otra mitad: la guardia deja pasar lo publico, y el rastreo ocurre."""
    from jobs import price_watch

    dominio = "shop.example.test"  # el doble de la suite lo resuelve publico
    (tmp_path / f"{dominio}.yaml").write_text(SITIO_APROBADO.format(dominio=dominio), encoding="utf-8")

    price_watch.prepare(f"https://{dominio}/", {"config_dir": tmp_path})

    assert advertools.rastreos == [[f"https://{dominio}/"]]


def test_seo_audit_no_rastrea_una_direccion_privada(tmp_path, advertools):
    from jobs import seo_audit

    with pytest.raises(OutboundURLRefused):
        seo_audit._crawl_domain(
            "http://10.0.0.5/", hostname="10.0.0.5", output_file=tmp_path / "rastreo.jl",
            follow_links=False, user_agent="kern-test", download_delay=1.0,
            concurrent_requests_per_domain=1, scrapy_log_level="ERROR",
        )

    assert advertools.rastreos == []


def test_lighthouse_no_corre_contra_una_direccion_privada(monkeypatch):
    from jobs import seo_audit

    corridas: list = []

    def correr(*args, **kwargs):
        corridas.append(args)
        raise OSError("grabado: el test no corre lighthouse")

    monkeypatch.setattr(seo_audit.shutil, "which", lambda nombre: "/usr/bin/lighthouse")
    monkeypatch.setattr(seo_audit.subprocess, "run", correr)

    resultado = seo_audit.run_lighthouse_audit("http://10.0.0.5/")

    assert corridas == []
    assert resultado.available is False
    assert "not a public internet address" in resultado.note


def test_lighthouse_url_tiene_que_ser_del_dominio_confirmado(monkeypatch):
    """`lighthouse_url` no se comparaba con el dominio confirmado: el rastreo quedaba
    acotado al sitio autorizado y Lighthouse podia apuntar a cualquier otro."""
    from jobs import seo_audit

    pedidas: list[str] = []
    monkeypatch.setattr(seo_audit, "_crawl_domain", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr(seo_audit, "run_lighthouse_audit", lambda url, **k: pedidas.append(url))

    with pytest.raises(ValueError, match="lighthouse_url"):
        seo_audit.prepare(
            "https://tienda.example/",
            {"confirmed_domain": "tienda.example", "lighthouse_url": "https://otro.example/"},
        )

    assert pedidas == []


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


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8069",
    "http://169.254.169.254",
    "https://odoo.intranet.example",
])
def test_odoo_lead_time_no_se_conecta_a_una_direccion_privada(url, web, monkeypatch):
    from src.connectors import odoo_connect

    llamadas: list[str] = []

    class _Proxy:
        def version(self):
            raise OSError("grabado: el test no sale a la red")

    def proxies(destino, timeout=30.0):
        llamadas.append(destino)
        return _Proxy(), _Proxy()

    monkeypatch.setattr(odoo_connect, "server_proxies", proxies)
    monkeypatch.setattr(net_guard, "resolve_host", _resolvedor({"odoo.intranet.example": ("10.1.2.3",)}))

    r = web.post("/api/odoo-lead-time", data={"url": url, "db": "prod", "login": "ops@cliente.example", "api_key": "k"})

    assert r.status_code == 400
    assert r.json()["detail"]["reason"] == odoo_connect.UNREACHABLE
    assert llamadas == []


def test_shopify_scan_no_se_conecta_a_una_direccion_privada(web, monkeypatch):
    from src.connectors import shopify_connect

    armados: list = []
    monkeypatch.setattr(shopify_connect, "live_http", lambda creds, timeout=30.0: armados.append(creds) or None)

    r = web.post("/api/shopify-scan", data={"shop_domain": "10.0.0.5", "access_token": "shpat_test"})

    assert r.status_code == 400
    assert r.json()["detail"]["reason"] == shopify_connect.DOMINIO
    assert armados == []


def test_shopify_no_baja_un_resultado_masivo_de_una_direccion_privada(monkeypatch):
    """El enlace del resultado masivo lo dicta el servidor remoto. Con una tienda falsa
    apuntada por el llamador, ese enlace puede ser el servicio de metadatos."""
    from src.connectors import shopify_connect

    clientes: list = []
    monkeypatch.setattr(shopify_connect, "bare_client", lambda **k: clientes.append(k) or pytest.fail("salio"))

    with pytest.raises(shopify_connect.ShopifyConnectError):
        list(shopify_connect.download_jsonl("http://169.254.169.254/latest/meta-data/"))

    assert clientes == []


def test_el_conector_de_odoo_local_sigue_aceptando_localhost():
    """Lo que la guardia NO toca, a proposito: el laboratorio de Odoo en localhost
    (`tests/integracion/conftest.py`) entra por params en LOCAL, con la conexion entera
    del operador. La guardia esta en la entrada publica, no en el conector."""
    src = Path(__file__).resolve().parents[1] / "jobs" / "odoo_job.py"
    assert "net_guard" not in src.read_text(encoding="utf-8")


# -- 3. la revision de seguridad: lo que la primera version no miraba -------------------


def test_el_resolvedor_del_rastreo_rechaza_lo_no_publico():
    """Cada nombre que resuelve el subproceso de scrapy -- subdominios y redirecciones
    incluidos -- pasa por aca. ``allowed_domains`` acota por nombre, no por direccion."""
    pytest.importorskip("scrapy")
    from scrapy.resolver import CachingThreadedResolver
    from twisted.internet.error import DNSLookupError

    from src import net_guard_scrapy

    assert issubclass(net_guard_scrapy.PublicOnlyResolver, CachingThreadedResolver)
    assert net_guard_scrapy.refuse_non_public(PUBLICA, "tienda.example") == PUBLICA
    for privada in ("10.0.0.5", "127.0.0.1", "169.254.169.254"):
        with pytest.raises(DNSLookupError):
            net_guard_scrapy.refuse_non_public(privada, "x.www.atacante.example")


@pytest.mark.parametrize("modulo", ["jobs.price_watch", "jobs.seo_audit"])
def test_los_dos_rastreos_le_ponen_el_resolvedor_a_scrapy(modulo, advertools, tmp_path, monkeypatch):
    import importlib

    capturado: dict = {}

    def crawl(url_list, output_file_path, **kwargs):
        capturado.update(kwargs.get("custom_settings") or {})

    monkeypatch.setattr(advertools, "crawl", crawl)
    monkeypatch.setenv("PYTHONPATH", "")
    importlib.import_module(modulo)._crawl_domain(
        "https://tienda.example/", hostname="tienda.example", output_file=tmp_path / "r.jl",
        follow_links=False, user_agent="kern-test", download_delay=1.0,
        concurrent_requests_per_domain=1, scrapy_log_level="ERROR",
    )

    assert capturado["TWISTED_DNS_RESOLVER"] == "src.net_guard_scrapy.PublicOnlyResolver"
    assert capturado["DNS_RESOLVER"] == "src.net_guard_scrapy.PublicOnlyResolver"
    raiz = str(Path(__file__).resolve().parents[1])
    assert raiz in __import__("os").environ["PYTHONPATH"].split(__import__("os").pathsep), (
        "el subproceso de scrapy tiene que poder importar el resolvedor"
    )


def test_una_pagina_de_precio_privada_no_se_pide(monkeypatch):
    """La url la trae un CSV o un par confirmado; un nombre aprobado ayer puede apuntar hoy
    a una red propia. Sale ``FetchError`` -- el contrato es no levantar -- y el cliente HTTP
    no recibe el pedido."""
    import httpx

    from src.pricing_intel.acquire.pdp_fetcher import FetchError, fetch_pdp_html

    pedidos: list[str] = []
    cliente = httpx.Client(transport=httpx.MockTransport(lambda r: pedidos.append(str(r.url)) or httpx.Response(200)))
    monkeypatch.setattr(net_guard, "resolve_host", _resolvedor({"tienda.example": ("10.0.0.5",)}))

    resultado = fetch_pdp_html("https://tienda.example/p/1", client=cliente)

    assert isinstance(resultado, FetchError)
    assert pedidos == []


def test_la_descarga_masiva_no_sigue_un_salto_a_una_red_propia(monkeypatch):
    """El primer enlace pasa la guardia y responde 302 al servicio de metadatos: el salto
    tambien pasa por la guardia, no solo el primero."""
    import httpx

    from src.connectors import shopify_connect

    pedidos: list[str] = []

    def responder(request):
        pedidos.append(str(request.url))
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})

    real = shopify_connect.bare_client
    monkeypatch.setattr(shopify_connect, "bare_client",
                        lambda **k: real(transport=httpx.MockTransport(responder), **k))

    with pytest.raises(shopify_connect.ShopifyConnectError):
        list(shopify_connect.download_jsonl("https://storage.example/resultado.jsonl"))

    assert pedidos == ["https://storage.example/resultado.jsonl"]
