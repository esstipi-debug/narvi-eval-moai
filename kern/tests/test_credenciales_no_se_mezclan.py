"""Una conexion a un sistema externo sale ENTERA del llamador o ENTERA del servidor.

`src/connectors/credentials.py` (plan `specs/003-frontera-determinista`, PR-S). El
defecto: cuatro jobs armaban su conexion campo por campo con
`params.get(k) or os.environ.get(K)`, asi que un llamador que mandaba solo `odoo_url`
heredaba la base, el usuario y la clave de API del servidor -- y `OdooClient` se
autenticaba con ellos contra el host que el llamador habia elegido. Este archivo fija la
regla en tres niveles:

1. **`credentials.resolve`**: todos del llamador, todos del entorno, o ninguno.
2. **los nueve resolvedores de los jobs**: un dato suelto del llamador es un rechazo que
   nombra lo que falta, nunca una conexion a medias.
3. **el patron en el codigo**: ninguna clave de un grupo de conexion vuelve a caer al
   entorno por su cuenta, y toda clave que cae al entorno esta bloqueada en publico
   (o dice por escrito por que no es de conexion).

Lo que una superficie publica deja llegar a un job vive al lado, en
`tests/test_ruta_del_llamador_no_se_abre.py`, que es tambien de donde salen los
grabadores de conexion que usan estos tests.
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

from tests.test_ruta_del_llamador_no_se_abre import (
    ENTORNO_DEL_SERVIDOR,
    HOST_DEL_LLAMADOR,
    _orquestador,
    grabar_conexiones,
    poner_entorno_del_servidor,
)


@pytest.fixture
def entorno_del_servidor(monkeypatch) -> dict[str, str]:
    return poner_entorno_del_servidor(monkeypatch)


@pytest.fixture
def conexiones(monkeypatch) -> list[dict]:
    return grabar_conexiones(monkeypatch)

ENTORNO_ODOO = {
    "ODOO_URL": "https://odoo.del-servidor.example",
    "ODOO_DB": "produccion",
    "ODOO_USERNAME": "kern@servidor.example",
    "ODOO_API_KEY": "clave-del-servidor",
}


class _EntornoQueNoSeLee(dict):
    def get(self, *args, **kwargs):
        raise AssertionError("con una conexion entera del llamador, el entorno no se consulta")


# -- 1. la regla ---------------------------------------------------------------------------


def test_sin_params_la_conexion_sale_entera_del_entorno():
    from src.connectors import credentials

    assert credentials.resolve(credentials.ODOO, {}, environ=ENTORNO_ODOO) == {
        "odoo_url": "https://odoo.del-servidor.example",
        "odoo_db": "produccion",
        "odoo_username": "kern@servidor.example",
        "odoo_api_key": "clave-del-servidor",
    }


def test_con_params_completos_sale_entera_del_llamador_y_el_entorno_ni_se_mira():
    from src.connectors import credentials

    propia = {"odoo_url": "https://la-suya.example", "odoo_db": "d", "odoo_username": "u", "odoo_api_key": "k"}

    assert credentials.resolve(credentials.ODOO, {**propia, "otro": 1}, environ=_EntornoQueNoSeLee()) == propia


def test_un_entorno_incompleto_es_sin_conexion_y_no_un_error():
    """Asi era antes y asi sigue: cada job decide que hace sin conexion (su doble de
    demo, o negarse como Unleashed). Lo unico que cambia es que nadie la completa."""
    from src.connectors import credentials

    assert credentials.resolve(credentials.ODOO, {}, environ={"ODOO_URL": "https://x.example"}) is None


def test_un_valor_vacio_del_llamador_cuenta_como_ausente():
    from src.connectors import credentials

    salida = credentials.resolve(credentials.ODOO, {"odoo_url": "", "odoo_db": None}, environ=ENTORNO_ODOO)

    assert salida == {k.lower(): v for k, v in ENTORNO_ODOO.items()}


def test_el_rechazo_nombra_lo_que_falta_y_nunca_un_valor():
    from src.connectors import credentials

    with pytest.raises(ValueError) as exc:
        credentials.resolve(
            credentials.ODOO, {"odoo_url": "https://la-suya.example", "odoo_api_key": "secreto-del-llamador"},
            environ=ENTORNO_ODOO,
        )

    mensaje = str(exc.value)
    assert "odoo_db" in mensaje and "odoo_username" in mensaje
    for valor in ("secreto-del-llamador", "https://la-suya.example", *ENTORNO_ODOO.values()):
        assert valor not in mensaje


def test_cada_grupo_declara_una_variable_de_entorno_por_clave():
    from src.connectors import credentials

    for grupo in credentials.GROUPS:
        claves = [k for k, _ in grupo.fields]
        variables = [v for _, v in grupo.fields]
        assert len(set(claves)) == len(claves) >= 2, grupo
        assert len(set(variables)) == len(variables), grupo
        assert all(v.isupper() for v in variables), grupo


# -- 2. los resolvedores de los jobs ------------------------------------------------------

#: resolvedor -> (la clave que manda el llamador, las que el rechazo tiene que nombrar).
RESOLVEDORES = {
    "jobs.odoo_job:_make_rpc": ("odoo_url", ("odoo_db", "odoo_username", "odoo_api_key")),
    "jobs.shopify_job:_make_connector": ("shopify_shop_url", ("shopify_access_token",)),
    "jobs.channel_replenishment_job:_shopify_channel": ("shopify_shop_url", ("shopify_access_token",)),
    "jobs.channel_replenishment_job:_meli_channel": ("meli_user_id", ("meli_access_token",)),
    "jobs.channel_replenishment_job:_odoo_erp": ("odoo_url", ("odoo_db", "odoo_username", "odoo_api_key")),
    "jobs.channel_replenishment_job:_unleashed_erp": ("unleashed_api_id", ("unleashed_api_key",)),
    "jobs.service_scan_job:_resolve_source": ("unleashed_api_id", ("unleashed_api_key",)),
    "jobs.service_scan_job:_resolve_source#cin7": ("cin7_account_id", ("cin7_application_key",)),
    "jobs.service_scan_job:_resolve_carrier": ("starshipit_api_key", ("starshipit_subscription_key",)),
}


def _resolvedor(ruta: str):
    modulo, nombre = ruta.split("#")[0].split(":")
    return getattr(importlib.import_module(modulo), nombre)


@pytest.mark.parametrize("ruta", sorted(RESOLVEDORES))
def test_un_dato_de_conexion_del_llamador_no_hereda_el_resto_del_entorno(ruta, entorno_del_servidor, conexiones):
    clave, faltan = RESOLVEDORES[ruta]

    with pytest.raises(ValueError) as exc:
        _resolvedor(ruta)({clave: HOST_DEL_LLAMADOR})

    mensaje = str(exc.value)
    assert all(f in mensaje for f in faltan), mensaje
    assert not [v for v in ENTORNO_DEL_SERVIDOR.values() if v in mensaje], "el rechazo repite un dato del servidor"
    assert conexiones == []


def test_en_local_un_odoo_url_suelto_sale_needs_data_sin_conectarse(entorno_del_servidor, conexiones, tmp_path):
    """La regla del job vale en cualquier superficie: tambien para el operador local."""
    res = _orquestador().run(
        "plan odoo", job_type="odoo_replenishment", overrides={"odoo_url": HOST_DEL_LLAMADOR}, out_dir=tmp_path,
    )

    assert res.status == "needs_data"
    assert "odoo_api_key" in " ".join(res.clarifications)
    assert conexiones == []


def test_una_conexion_entera_del_llamador_se_respeta_en_local(entorno_del_servidor, conexiones):
    """La otra mitad: lo que se cierra es la MEZCLA, no la conexion propia del llamador."""
    from jobs import odoo_job
    from src.connectors.odoo import OdooError

    with pytest.raises(OdooError):
        odoo_job._make_rpc({
            "odoo_url": HOST_DEL_LLAMADOR, "odoo_db": "suya", "odoo_username": "el", "odoo_api_key": "la-suya",
        })

    assert conexiones == [{"sistema": "odoo", "destino": HOST_DEL_LLAMADOR, "secreto": "la-suya"}]


# -- 3. el patron "parametro o entorno", derivado del codigo ------------------------------

_RAIZ = Path(__file__).resolve().parents[1]
#: Donde vive el codigo de produccion. Los tests, ejemplos y scripts no son superficie.
_RAICES_DE_PRODUCCION = ("jobs", "src", "scm_agent", "nosilo_core", "packs", "webapp", "warehouse")

#: Claves con el patron parametro-o-entorno que NO se bloquean en publico, con la razon.
#: Solo se achica, y falla si una entrada quedo vieja.
PATRON_SIN_BLOQUEAR = {
    "use_odoo": (
        "scm_agent/package_specs.py::_odoo_gate: decide SI un paquete corre su paso de Odoo, "
        "no A DONDE se conecta -- la conexion la arma jobs/odoo_job.py con su grupo de "
        "credenciales --, y los paquetes no estan en ninguna superficie publica"
    ),
}


def _con_puntos(nodo: ast.AST) -> str:
    if isinstance(nodo, ast.Name):
        return nodo.id
    if isinstance(nodo, ast.Attribute):
        return f"{_con_puntos(nodo.value)}.{nodo.attr}"
    return ""


def _lee_el_entorno(nodo: ast.AST) -> bool:
    if isinstance(nodo, ast.Call):
        return _con_puntos(nodo.func) in {"os.environ.get", "environ.get", "os.getenv", "getenv"}
    if isinstance(nodo, ast.Subscript):
        return _con_puntos(nodo.value) in {"os.environ", "environ"}
    return False


def _clave_de_params(nodo: ast.AST) -> str | None:
    """La clave literal de un `<algo>.get("k", ...)` o `<algo>["k"]` que no es el entorno."""
    if _lee_el_entorno(nodo):
        return None
    if isinstance(nodo, ast.Call) and isinstance(nodo.func, ast.Attribute) and nodo.func.attr == "get":
        primero = nodo.args[0] if nodo.args else None
        if isinstance(primero, ast.Constant) and isinstance(primero.value, str):
            return primero.value
    if isinstance(nodo, ast.Subscript) and isinstance(nodo.slice, ast.Constant):
        if isinstance(nodo.slice.value, str):
            return nodo.slice.value
    return None


def _claves_parametro_o_entorno(arbol: ast.AST) -> set[str]:
    """Las tres formas de "del llamador, si no del entorno": ``p.get(k) or env``,
    ``p.get(k, env)`` y ``p[k] if ... else env``."""
    claves: set[str] = set()
    for nodo in ast.walk(arbol):
        if isinstance(nodo, ast.BoolOp) and isinstance(nodo.op, ast.Or):
            if any(_lee_el_entorno(v) for v in nodo.values):
                claves |= {c for v in nodo.values if (c := _clave_de_params(v)) is not None}
        elif (isinstance(nodo, ast.Call) and isinstance(nodo.func, ast.Attribute)
              and nodo.func.attr == "get" and len(nodo.args) == 2 and _lee_el_entorno(nodo.args[1])):
            if (c := _clave_de_params(nodo)) is not None:
                claves.add(c)
        elif isinstance(nodo, ast.IfExp):
            ramas = (nodo.test, nodo.body, nodo.orelse)
            if any(_lee_el_entorno(r) for r in ramas):
                claves |= {c for r in ramas if (c := _clave_de_params(r)) is not None}
    return claves


def _patron_en_el_repo() -> dict[str, list[str]]:
    encontradas: dict[str, list[str]] = {}
    for raiz in _RAICES_DE_PRODUCCION:
        for ruta in sorted((_RAIZ / raiz).rglob("*.py")):
            arbol = ast.parse(ruta.read_text(encoding="utf-8"))
            for clave in _claves_parametro_o_entorno(arbol):
                encontradas.setdefault(clave, []).append(ruta.relative_to(_RAIZ).as_posix())
    return encontradas


def test_el_escaneo_ve_el_patron_en_sus_tres_formas():
    """Control positivo sobre un fragmento: sin esto, un escaneo ciego pasaria todo."""
    arbol = ast.parse(
        'a = params.get("uno") or os.environ.get("UNO")\n'
        'b = p.get("dos", None) or os.getenv("DOS") or "x"\n'
        'c = os.environ["TRES"] or params["tres"]\n'
        'd = params.get("cuatro") or "sin entorno"\n'
        'e = params.get("cinco", os.environ.get("CINCO"))\n'
        'f = params["seis"] if "seis" in params else os.environ["SEIS"]\n'
    )
    assert _claves_parametro_o_entorno(arbol) == {"uno", "dos", "tres", "cinco", "seis"}


def test_ninguna_clave_de_un_grupo_de_conexion_cae_al_entorno_por_su_cuenta():
    """Las claves de conexion pasan por `credentials.resolve`, que no mezcla. Una que vuelva
    al `params.get(k) or os.environ.get(K)` reabre el defecto aunque este bloqueada en
    publico: el operador local tambien se merece una conexion que no se arma a medias."""
    from src.connectors import credentials

    del_grupo = {k for g in credentials.GROUPS for k in g.param_keys}
    mezcladas = {c: r for c, r in _patron_en_el_repo().items() if c in del_grupo}

    assert not mezcladas, f"conexion armada campo por campo, sin credentials.resolve: {mezcladas}"


def test_toda_clave_parametro_o_entorno_esta_bloqueada_en_publico():
    from scm_agent import surface

    encontradas = _patron_en_el_repo()
    assert "location_id" in encontradas, "control: el escaneo tiene que ver el repo"
    sueltas = {
        c: rutas for c, rutas in encontradas.items()
        if c not in surface.PUBLIC_BLOCKED and c not in PATRON_SIN_BLOQUEAR
    }

    assert not sueltas, (
        f"claves que caen al entorno del servidor y una superficie publica deja pasar: {sueltas}. "
        "Bloquealas en scm_agent/surface.py o, si no son de conexion, decilo en PATRON_SIN_BLOQUEAR."
    )


def test_la_lista_de_exentas_no_tiene_entradas_viejas():
    viejas = set(PATRON_SIN_BLOQUEAR) - set(_patron_en_el_repo())
    assert not viejas, f"ya no hay patron parametro-o-entorno para {sorted(viejas)}: sacalas"
