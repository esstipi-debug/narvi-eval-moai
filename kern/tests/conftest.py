"""Configuracion de la suite: `tests/` entra al sys.path para los helpers locales.

Hasta el 2026-09-11 este archivo tenia otra razon de ser: saltear, bajo
KERN_CI_NO_CORE=1, todo test cuyo grafo de imports llegara a `nosilo_core`, para
que la CI pudiera correr sin la credencial del repo privado. El core vive en este
repo desde el PR-3 y la suite entera corre en cualquier checkout.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import pytest

from src.connectors.lectura import ENV_INTERPRETE as ENV_LECTURA

try:  # dependencia de desarrollo; sin ella fallan solo los tests que la importan
    from hypothesis import settings as _hypothesis_settings
except ImportError:  # pragma: no cover - depende del extra instalado
    _hypothesis_settings = None

if _hypothesis_settings is not None:
    # Una suite reproducible: los mismos casos en cada corrida (sin aleatoriedad entre
    # corridas), sin base de ejemplos en disco que cambie lo que se prueba segun la
    # maquina, y sin plazo por caso -- un plazo depende de la carga del equipo, y un
    # test que falla por lentitud ajena no dice nada del codigo.
    _hypothesis_settings.register_profile(
        "kern", derandomize=True, database=None, deadline=None, print_blob=False,
    )
    _hypothesis_settings.load_profile("kern")

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

_STATE_ENV_SUBDIRS: tuple[tuple[str, str], ...] = (
    ("LINCHPIN_LEADS_DIR", "leads"),
    ("LINCHPIN_LEAD_REPORTS_DIR", "lead_reports"),
    ("LINCHPIN_PRICING_LEDGER_PATH", "pricing_ledger"),
    ("LINCHPIN_SKU_MAP_PATH", "sku_map"),
)


def pytest_configure(config) -> None:
    """Aisla desde antes de la recoleccion las rutas ligadas al importar modulos."""
    raiz = tempfile.TemporaryDirectory(prefix="kern-pytest-state-", ignore_cleanup_errors=True)
    previos = {nombre: os.environ.get(nombre) for nombre, _ in _STATE_ENV_SUBDIRS}
    for nombre, sub in _STATE_ENV_SUBDIRS:
        destino = Path(raiz.name) / sub
        destino.mkdir(parents=True, exist_ok=True)
        os.environ[nombre] = str(destino)
    config._kern_isolated_state_tmp = raiz
    config._kern_isolated_state_prev_env = previos


def pytest_unconfigure(config) -> None:
    ledger_mod = sys.modules.get("src.pricing_intel.ledger")
    if ledger_mod is not None and getattr(ledger_mod, "_default_ledger", None) is not None:
        try:
            ledger_mod._default_ledger.close()
        except Exception:
            pass
        ledger_mod._default_ledger = None

    sku_map_mod = sys.modules.get("src.pricing_intel.match.sku_map")
    if sku_map_mod is not None and getattr(sku_map_mod, "_default_sku_map", None) is not None:
        try:
            sku_map_mod._default_sku_map.close()
        except Exception:
            pass
        sku_map_mod._default_sku_map = None

    previos = getattr(config, "_kern_isolated_state_prev_env", None)
    if previos is not None:
        for nombre, valor in previos.items():
            os.environ.pop(nombre, None)
            if valor is not None:
                os.environ[nombre] = valor
    raiz = getattr(config, "_kern_isolated_state_tmp", None)
    if raiz is not None:
        raiz.cleanup()

# El interruptor KERN_CI_NO_CORE existio del 2026-08-25 al 2026-09-11 y salteaba
# todo archivo de test cuyo grafo de imports llegara a nosilo_core -- el 70% de la
# suite -- para que la CI pudiera correr sin la credencial del repo privado. Ya no
# hay credencial ni repo privado: el core vive en nosilo_core/ y la suite entera
# corre en cualquier checkout. Un gate que saltea 5.000 tests deja de ser un gate.
collect_ignore: list[str] = []


@pytest.fixture(autouse=True, scope="session")
def _suite_sin_indice_de_lectura():
    """La suite no levanta el indice de lectura, aunque la maquina lo tenga instalado.

    ``KERN_LECTURA_PYTHON`` (ver ``src/connectors/lectura.py`` y ``.env.example``)
    enciende el indice de libros: 1,6 GB de RSS y ~17 s por consulta. Una corrida de
    paquete lo consulta una vez, y ``tests/test_packages.py`` corre los ocho paquetes
    de punta a punta -- con la variable puesta, la suite del que construyo el indice
    pasaria minutos levantando servidores que ningun test necesita, y en una maquina
    justa de memoria ademas se pondria inestable. Un test no puede depender de como
    esta configurada la maquina que lo corre.

    No deja el camino vivo sin cubrir: ``tests/test_packages_lecturas.py`` setea la
    variable a mano -- contra un servidor falso para el timeout, y contra el indice de
    verdad en el test marcado ``integracion``, que ``pyproject.toml`` deselecciona por
    defecto.
    """
    previo = os.environ.pop(ENV_LECTURA, None)
    yield
    if previo is not None:
        os.environ[ENV_LECTURA] = previo


@pytest.fixture(autouse=True, scope="session")
def _suite_con_aprobaciones_sin_firma():
    """La suite corre con el opt-in de desarrollo de las aprobaciones sin firma.

    Sin ``LINCHPIN_APPROVAL_SECRET``, ``nosilo_core.writeback.apply()`` rechaza todo
    cambio que necesita aprobacion. Los tests que hacen ``approve()`` + ``apply()``
    prueban la escritura, no la configuracion del deploy, asi que corren con
    ``LINCHPIN_ALLOW_UNSIGNED_APPROVALS=1``: el mismo interruptor que usa quien
    desarrolla en local. El secreto de la maquina se saca por la misma razon que el
    indice de lectura de arriba.

    No deja el rechazo sin cubrir: ``tests/test_writeback.py`` borra las dos
    variables con ``monkeypatch`` para probar lo que corre un deploy que no las seteo.
    """
    nombres = (
        "LINCHPIN_APPROVAL_SECRET",
        "LINCHPIN_ALLOW_UNSIGNED_APPROVALS",
        "LINCHPIN_APPROVAL_SCHEME",
        "LINCHPIN_APPROVER_KEYS",
    )
    previos = {nombre: os.environ.pop(nombre, None) for nombre in nombres}
    os.environ["LINCHPIN_ALLOW_UNSIGNED_APPROVALS"] = "1"
    yield
    for nombre, valor in previos.items():
        os.environ.pop(nombre, None)
        if valor is not None:
            os.environ[nombre] = valor


@pytest.fixture(autouse=True, scope="session")
def _suite_con_la_app_abierta():
    """La suite corre con el interruptor de desarrollo que abre la app sin clave.

    Desde el 2026-11-14 la app nace cerrada: sin ``LINCHPIN_API_KEY`` ni
    ``KERN_API_KEY``, toda ruta fuera de ``webapp/rutas_publicas.py`` contesta 401.
    Los tests que golpean ``/api/jobs`` o el Tower prueban la ruta, no la
    configuracion del deploy, asi que corren con ``LINCHPIN_ALLOW_OPEN_API=1``: el
    mismo interruptor que usa quien desarrolla en local. Mismo idioma que el de las
    aprobaciones sin firma de arriba.

    No deja el default sin cubrir: ``tests/test_app_cerrada_por_defecto.py`` borra la
    variable con ``monkeypatch`` para probar lo que corre un deploy que no la seteo.
    """
    nombre = "LINCHPIN_ALLOW_OPEN_API"
    previo = os.environ.pop(nombre, None)
    os.environ[nombre] = "1"
    yield
    os.environ.pop(nombre, None)
    if previo is not None:
        os.environ[nombre] = previo


@pytest.fixture(autouse=True, scope="session")
def _suite_con_la_bitacora_del_cockpit_aparte(tmp_path_factory):
    """La bitacora durable del cockpit no se escribe en el ``data/`` del repo desde la suite.

    Cada aprobacion y cada deshacer del cockpit agrega un renglon a
    ``STATE_PATHS["cockpit_bitacora"]`` (``src/data_paths.py``). Los tests que aprueban por
    ``/api/cockpit/approve-t2`` dejarian esos renglones en la bitacora de quien corre la suite;
    corren contra una carpeta temporal. ``tests/test_cockpit_bitacora.py`` la apunta a la suya.
    """
    nombre = "LINCHPIN_COCKPIT_BITACORA_PATH"
    previo = os.environ.pop(nombre, None)
    os.environ[nombre] = str(tmp_path_factory.mktemp("bitacora") / "cockpit_bitacora.sqlite3")
    yield
    os.environ.pop(nombre, None)
    if previo is not None:
        os.environ[nombre] = previo


@pytest.fixture(autouse=True, scope="session")
def _suite_con_almacenes_de_precios_y_leads_aparte(tmp_path_factory):
    """Respaldo de sesion para que leads y pricing ledger no escriban en el repo."""
    base = tmp_path_factory.mktemp("state")
    agregados: list[str] = []
    for nombre, sub in _STATE_ENV_SUBDIRS:
        if not os.environ.get(nombre):
            destino = base / sub
            destino.mkdir(parents=True, exist_ok=True)
            os.environ[nombre] = str(destino)
            agregados.append(nombre)
    yield
    for nombre in agregados:
        os.environ.pop(nombre, None)


#: Lo que contesta el resolvedor doble para cualquier nombre que no sea ``localhost``:
#: una direccion publica (la de example.com hasta 2024). Nunca se conecta nadie a ella.
DIRECCION_PUBLICA_DE_PRUEBA = "93.184.216.34"


def _resolvedor_de_prueba(host: str) -> tuple[str, ...]:
    nombre = host.lower().rstrip(".")
    if nombre == "localhost" or nombre.endswith(".localhost"):
        return ("127.0.0.1", "::1")
    return (DIRECCION_PUBLICA_DE_PRUEBA,)


@pytest.fixture(autouse=True, scope="session")
def _suite_con_dns_doble():
    """La suite no consulta el DNS: ``src.net_guard`` resuelve con un doble.

    La guardia de URL saliente (``src/net_guard.py``) resuelve cada host antes de dejar
    salir una conexion y falla CERRADA si no resuelve. Los tests de price_watch,
    seo_audit y los conectores usan dominios inventados (``shop.example.test``) contra
    dobles de transporte: con el resolvedor real, cada uno seria una consulta de DNS de
    verdad y, fallando cerrada, un rechazo. El doble contesta como el DNS de un mundo
    donde todo nombre es publico salvo ``localhost``; las IP literales no pasan por aca.

    No deja la falla cerrada sin cubrir: ``tests/test_net_guard.py`` pide el resolvedor
    real para ``localhost`` y uno que no contesta para el rechazo.
    """
    from src import net_guard

    previo = net_guard.resolve_host
    net_guard.resolve_host = _resolvedor_de_prueba
    yield
    net_guard.resolve_host = previo
