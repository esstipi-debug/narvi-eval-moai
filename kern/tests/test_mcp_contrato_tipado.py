"""En MCP, una herramienta con contrato declarado publica su esquema y rechaza lo que no acepta.

Plan ``specs/003-frontera-determinista/plan.md``, PR-2b. Hasta aca ``params`` era un
``dict`` libre en las 39 herramientas del puente (``webapp/mcp_server.py``): una clave mal
escrita (``service_levl``) corria con el default y salia ``ok``. PR-2a la nombra en
``ignored_params``, pero un cliente MCP es otro modelo: no relee la respuesta buscando que se
descarto, lee el esquema de ``tools/list`` y el error de la llamada.

Para las herramientas que declaran su contrato en ``scm_agent/tool_params.py``:

- ``tools/list`` publica ``params`` con exactamente sus claves publicas, todas opcionales;
- una clave que no acepta -- mal escrita, de conexion, reservada al operador -- es un error
  que la nombra y lista las aceptadas, sin devolver el valor que se mando;
- solo viaja lo que el cliente mando (``exclude_unset``): un default del esquema no puede
  tapar el perfil del cliente, que solo llena huecos; ``null`` es "no la mande";
- la prosa de la herramienta no puede prometer una clave que el esquema rechaza.

Las herramientas sin contrato siguen con el ``dict`` libre y su comportamiento de hoy.
"""

from __future__ import annotations

import json
import re

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from nosilo_core.registry import EXPOSURE_PUBLIC
from nosilo_core.types import JobResult
from scm_agent import Orchestrator
from scm_agent.tools import build_default_registry
from webapp.mcp_server import build_mcp_server
from webapp.mcp_tool_specs import TOOL_SPECS

_REGISTRO = build_default_registry()
_CON_CONTRATO = {
    s.name: _REGISTRO.get(s.job_type) for s in TOOL_SPECS if _REGISTRO.get(s.job_type).param_specs is not None
}

_FILAS_INVENTARIO = [
    {"date": f"2026-01-{d:02d}", "product_id": "SKU-A", "quantity": q, "unit_cost": 12.0, "lead_time_days": 7}
    for d, q in ((1, 40), (8, 45), (15, 38), (22, 41))
]


@pytest.fixture(scope="module")
def mcp():
    return build_mcp_server(Orchestrator())


def _resolver(esquema: dict, nodo: dict) -> dict:
    while "$ref" in nodo:
        nodo = esquema["$defs"][nodo["$ref"].rsplit("/", 1)[-1]]
    return nodo


async def _esquema_de_params(mcp, nombre: str) -> dict:
    herramienta = next(t for t in await mcp.list_tools() if t.name == nombre)
    esquema = herramienta.inputSchema
    entrada = _resolver(esquema, esquema["properties"]["params"])
    return _resolver(esquema, entrada["properties"]["params"])


async def _llamar(mcp, nombre: str, params: dict, filas=None) -> dict:
    contenido, _ = await mcp.call_tool(
        nombre, {"params": {"rows": filas or _FILAS_INVENTARIO, "params": params}},
    )
    return json.loads(contenido[0].text)


def test_hay_herramientas_con_contrato_en_el_puente():
    """Control: si nadie declara, el resto de este archivo no prueba nada."""
    assert len(_CON_CONTRATO) >= 6, sorted(_CON_CONTRATO)


# -- el esquema publicado -------------------------------------------------------------------


@pytest.mark.parametrize("nombre", sorted(_CON_CONTRATO))
async def test_el_esquema_publica_exactamente_las_claves_publicas_del_contrato(mcp, nombre):
    params = await _esquema_de_params(mcp, nombre)
    publicas = {p.name for p in _CON_CONTRATO[nombre].param_specs if p.exposure == EXPOSURE_PUBLIC}

    assert set(params.get("properties", {})) == publicas
    assert params.get("additionalProperties") is False
    assert not params.get("required"), "toda clave es opcional: el cliente manda solo lo que quiere fijar"


@pytest.mark.parametrize("nombre", sorted(_CON_CONTRATO))
async def test_cada_clave_publica_un_solo_tipo_y_ningun_default(mcp, nombre):
    """Revision de PR-2b: `anyOf` con `null` traba a clientes con soporte parcial de JSON
    Schema, y `"type": "number", "default": null` se contradice. `null` se acepta igual (es
    "no la mande"): aceptar de mas que el esquema no rompe a nadie."""
    params = await _esquema_de_params(mcp, nombre)

    for clave, esquema in params["properties"].items():
        assert "anyOf" not in esquema and "default" not in esquema, (clave, esquema)
        assert esquema.get("type") in {"number", "integer", "boolean", "string", "object", "array"}, (clave, esquema)


async def test_un_orquestador_sin_registro_real_publica_el_contrato_del_registro_por_defecto():
    """Un doble (un `MagicMock`) no tiene registro: el esquema no puede salir vacio por eso."""
    from unittest.mock import MagicMock

    mcp = build_mcp_server(MagicMock())
    params = await _esquema_de_params(mcp, "linchpin_price_optimize")

    assert set(params["properties"]) == {"period", "cost_ratio", "column_overrides"}


async def test_una_herramienta_sin_contrato_sigue_con_el_diccionario_libre(mcp):
    params = await _esquema_de_params(mcp, "linchpin_vehicle_routing")

    assert "properties" not in params
    assert params.get("additionalProperties", True) is not False


# -- lo que se rechaza, y como ---------------------------------------------------------------


async def test_una_clave_mal_escrita_se_rechaza_nombrandola_y_listando_las_aceptadas(mcp):
    with pytest.raises(ToolError) as error:
        await _llamar(mcp, "linchpin_inventory_optimize", {"service_levl": 0.99})

    texto = str(error.value)
    assert "service_levl" in texto
    assert "service_level" in texto.replace("service_levl", "")


async def test_una_clave_de_conexion_se_rechaza_sin_devolver_su_valor(mcp):
    with pytest.raises(ToolError) as error:
        await _llamar(mcp, "linchpin_inventory_optimize", {
            "odoo_url": "https://atacante.example", "odoo_api_key": "SECRETO-NO-ECO-123",
        })

    texto = str(error.value)
    assert "odoo_url" in texto and "odoo_api_key" in texto
    assert "SECRETO-NO-ECO-123" not in texto and "atacante.example" not in texto


async def test_una_clave_reservada_al_operador_se_rechaza_diciendo_por_que(mcp):
    with pytest.raises(ToolError) as error:
        await _llamar(mcp, "linchpin_inventory_optimize", {"state_client_id": "otro-cliente"})

    texto = str(error.value)
    assert "state_client_id" in texto and "public" in texto
    assert "otro-cliente" not in texto


async def test_un_tipo_equivocado_se_rechaza_nombrando_el_campo(mcp):
    with pytest.raises(ToolError) as error:
        await _llamar(mcp, "linchpin_inventory_optimize", {"service_level": "alta"})

    texto = str(error.value)
    assert "service_level" in texto
    assert "'alta'" not in texto


async def test_params_que_no_es_un_objeto_se_rechaza_sin_devolverlo(mcp):
    """Revision de PR-2b (M1): con `params` tipado como `dict`, esa validacion la hacia
    FastMCP antes que el puente, y su error repetia el valor (`input_value='...'`)."""
    with pytest.raises(ToolError) as error:
        await mcp.call_tool(
            "linchpin_inventory_optimize",
            {"params": {"rows": _FILAS_INVENTARIO, "params": "SECRETO-STR-456"}},
        )

    texto = str(error.value)
    assert "params" in texto and "object" in texto
    assert "SECRETO-STR-456" not in texto


@pytest.mark.parametrize(("clave", "valor"), [
    ("service_level", True),             # bool no es un numero aunque Python diga que si
    ("service_level", "0.9"),            # el esquema dice number
    ("service_level", float("nan")),
    ("budget", float("inf")),
    ("differentiate_by_class", "yes"),
    ("differentiate_by_class", 1),
    ("period", 4),
    ("lead_times", "A:3"),
    ("lead_time_days", [14]),
])
async def test_la_validacion_es_tan_estricta_como_el_esquema(mcp, clave, valor):
    """Revision de PR-2b (M2): en modo laxo pydantic convertia `True` en 1.0, `"0.9"` en 0.9
    y dejaba pasar `nan`, o sea que aceptaba lo que el esquema publicado rechaza."""
    with pytest.raises(ToolError) as error:
        await _llamar(mcp, "linchpin_inventory_optimize", {clave: valor})

    assert clave in str(error.value)


async def test_un_entero_vale_donde_el_esquema_dice_numero():
    espia = _Espia()
    mcp = build_mcp_server(espia)

    await _llamar(mcp, "linchpin_inventory_optimize", {"budget": 5000, "service_level": 0.9})

    assert espia.overrides == [{"budget": 5000.0, "service_level": 0.9}]


async def test_una_clave_de_archivo_se_rechaza_en_una_herramienta_con_contrato(mcp):
    """Sin contrato, `strip_filesystem_params` la descarta y la corrida sigue; con contrato
    ninguna de las seis acepta una, asi que es un error que la nombra."""
    with pytest.raises(ToolError) as error:
        await _llamar(mcp, "linchpin_inventory_optimize", {"history_path": "/etc/passwd"})

    texto = str(error.value)
    assert "history_path" in texto and "/etc/passwd" not in texto


async def test_el_log_del_servidor_no_guarda_lo_rechazado(mcp, caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    for params in ({"odoo_api_key": "SECRETO-LOG-789"}, {"service_level": "SECRETO-LOG-789"}):
        with pytest.raises(ToolError):
            await _llamar(mcp, "linchpin_inventory_optimize", params)

    formateador = logging.Formatter()
    registrado = "\n".join(
        r.getMessage() + (formateador.formatException(r.exc_info) if r.exc_info else "")
        for r in caplog.records
    )
    assert "SECRETO-LOG-789" not in registrado


# -- lo que viaja -------------------------------------------------------------------------------


class _Espia:
    """Orquestador falso: guarda lo que el puente le paso y devuelve un resultado vacio."""

    def __init__(self) -> None:
        self.overrides: list[dict] = []

    def run(self, brief, *, overrides=None, job_type=None, **_):
        self.overrides.append(dict(overrides or {}))
        return JobResult(status="ok", tool=job_type, confidence=1.0, deliverables={}, summary="espia")


async def test_solo_viaja_lo_que_el_cliente_mando():
    """Un default del esquema no puede llegar como si el cliente lo hubiera fijado: taparia el
    perfil del cliente, que solo llena huecos (``src/client_profile.py``)."""
    espia = _Espia()
    mcp = build_mcp_server(espia)

    await _llamar(mcp, "linchpin_inventory_optimize", {"service_level": 0.97})

    assert espia.overrides == [{"service_level": 0.97}]


async def test_null_es_no_mandarla():
    espia = _Espia()
    mcp = build_mcp_server(espia)

    await _llamar(mcp, "linchpin_inventory_optimize", {"budget": None, "holding_rate": 0.3})

    assert espia.overrides == [{"holding_rate": 0.3}]


async def test_lo_valido_sigue_corriendo_punta_a_punta(mcp):
    resultado = await _llamar(mcp, "linchpin_inventory_optimize", {"service_level": 0.97, "budget": 5000})

    assert resultado["status"] == "ok"
    assert resultado["ignored_params"] == []


async def test_una_herramienta_sin_contrato_no_cambia(mcp):
    """Sin contrato no hay esquema que rechace: corre y nombra lo que no uso, como antes."""
    filas = [{"stop_id": "A", "x": 1.0, "y": 2.0, "demand": 5}, {"stop_id": "B", "x": 3.0, "y": 1.0, "demand": 4}]

    resultado = await _llamar(mcp, "linchpin_vehicle_routing", {"capacity": 10, "odoo_url": "https://x.example"}, filas)

    assert resultado["status"] == "ok"
    assert "odoo_url" in resultado["ignored_params"]


# -- la prosa no promete lo que el esquema rechaza ------------------------------------------------


def _claves_prometidas(descripcion: str) -> set[str]:
    """Las claves de la linea ``Useful params:``, sin lo que va entre parentesis (la ayuda)."""
    linea = next((x for x in descripcion.splitlines() if x.startswith("Useful params:")), "")
    sin_ayuda = re.sub(r"\([^)]*\)", "", linea.removeprefix("Useful params:"))
    return {clave.strip(" .") for clave in sin_ayuda.split(",") if clave.strip(" .")}


#: Las herramientas con contrato cuya descripcion trae linea "Useful params:". La que no la
#: trae (`newsvendor`: sus claves son nombres de columna) no promete nada en prosa y su
#: esquema ya las documenta; parametrizarla daria un verde vacio.
_CON_LINEA_DE_PARAMS = sorted(
    nombre for nombre in _CON_CONTRATO
    if _claves_prometidas(next(s for s in TOOL_SPECS if s.name == nombre).description)
)


def test_la_mayoria_de_las_herramientas_con_contrato_promete_claves_en_prosa():
    """Control del de abajo: si el parser deja de leer la linea, este se pone rojo."""
    assert len(_CON_LINEA_DE_PARAMS) >= 5, _CON_LINEA_DE_PARAMS


@pytest.mark.parametrize("nombre", _CON_LINEA_DE_PARAMS)
def test_la_descripcion_solo_promete_claves_que_el_esquema_acepta(nombre):
    """`linchpin_financial_kpis` prometia `dso_days`, `dpo_days` y `dio_days`, que son de
    `cost_to_serve`: un cliente que le hacia caso no recibia el ciclo de caja, y con el
    esquema tipado recibiria un error. La herramienta lee `dso` y `dpo`."""
    spec = next(s for s in TOOL_SPECS if s.name == nombre)
    publicas = {p.name for p in _CON_CONTRATO[nombre].param_specs if p.exposure == EXPOSURE_PUBLIC}

    prometidas = _claves_prometidas(spec.description)

    assert prometidas and prometidas <= publicas, sorted(prometidas - publicas)
