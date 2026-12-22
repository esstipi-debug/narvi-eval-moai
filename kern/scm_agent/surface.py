"""Que claves de ``params`` no acepta una superficie publica, y por que.

``Orchestrator.run(..., surface=...)``: ``"local"`` por omision (la CLI, los paquetes, los
eventos, los tests en proceso: quien llama es el operador) y ``"public"`` desde las dos
entradas que reciben JSON tipeado por un tercero -- ``POST /api/jobs`` (``webapp/app.py``,
abierto a cualquiera sin ``LINCHPIN_API_KEY``) y el puente MCP (``webapp/mcp_server.py``).

En publico, cada clave de :data:`PUBLIC_BLOCKED` se DESCARTA antes de que el orquestador
arme el pedido, y se NOMBRA en ``JobResult.ignored_params``: el llamador se entera de que
su valor no se uso. Descartar y no rechazar, por la misma razon que el filtro de rutas de
``webapp/mcp_server.py``: la corrida sigue, con la conexion, la identidad y el sello que
pone el servidor.

Tres familias, y lo que se rompe sin cada una:

- **conexion**: con una URL del llamador y el secreto del entorno, el servidor le
  entregaba su clave de Odoo o su token de Shopify a un host ajeno. La regla que cierra
  la MEZCLA vive en ``src/connectors/credentials.py`` y vale en toda superficie; aca se
  cierra, ademas, que un tercero elija conexion alguna sobre la cuenta del servidor.
- **identidad**: ``state_client_id`` elige la particion de memoria del Tower que se lee y
  se escribe. Tipeada por cualquiera, es escribir una foto de stock en las alarmas de
  otro cliente.
- **evidencia**: ``produced_at`` y ``run_id`` son el sello de un registro de auditoria;
  ``idempotency_key`` decide que cambio estacionado es "el mismo". Los pone el proceso.

Hasta que cada herramienta declare sus parametros (PR-2a del plan
``003-frontera-determinista``), esta lista es la defensa: un nombre por fila, con su
razon. ``tests/test_credenciales_no_se_mezclan.py`` la deriva del codigo -- toda clave que
un job lee como ``params.get(k) or os.environ.get(K)`` tiene que estar aca o decir por
escrito por que no es de conexion.
"""

from __future__ import annotations

from collections.abc import Mapping

from nosilo_core.registry import EXPOSURE_PUBLIC, ParamSpec
from src.connectors import credentials

SURFACE_LOCAL = "local"
SURFACE_PUBLIC = "public"
SURFACES = (SURFACE_LOCAL, SURFACE_PUBLIC)

_IDENTITY_AND_EVIDENCE: dict[str, str] = {
    "state_client_id": (
        "elige la particion de memoria del Tower (src/state) que se lee y se escribe; "
        "en publico la identidad del cliente no la tipea el llamador"
    ),
    "produced_at": "fecha del sello de un registro de evidencia: la pone el proceso, no el llamador",
    "run_id": "id del sello de un registro de evidencia: lo genera el proceso, no el llamador",
    "idempotency_key": (
        "decide que cambio estacionado es 'el mismo' (nosilo_core.writeback): una clave "
        "ajena podria chocar o suprimir el cambio de otro; el job la deriva del contenido"
    ),
}

#: clave de params -> por que una superficie publica no la deja llegar a un job.
PUBLIC_BLOCKED: Mapping[str, str] = {
    **{
        clave: (
            f"dato de conexion de {grupo.system}: en publico la conexion sale solo de la "
            "configuracion del servidor, nunca del llamador"
        )
        for grupo in credentials.GROUPS
        for clave in grupo.param_keys
    },
    **{
        clave: (
            "configuracion de la conexion del servidor (que parte de su cuenta se lee); "
            "en publico la cuenta no es del llamador"
        )
        for clave in credentials.SETTINGS
    },
    **_IDENTITY_AND_EVIDENCE,
}


def split_params(params: Mapping[str, object] | None, surface: str) -> tuple[dict, list[str]]:
    """``(lo que llega al job, lo descartado en orden alfabetico)``.

    Una superficie desconocida es un error de programacion y levanta ``ValueError``: no
    hay superficie "intermedia" a la que un typo pueda degradar en silencio.
    """
    if surface not in SURFACES:
        raise ValueError(f"unknown surface {surface!r}; expected one of {', '.join(SURFACES)}")
    params = dict(params or {})
    if surface == SURFACE_LOCAL:
        return params, []
    blocked = sorted(clave for clave in params if clave in PUBLIC_BLOCKED)
    return {k: v for k, v in params.items() if k not in PUBLIC_BLOCKED}, blocked


def apply_contract(
    specs: tuple[ParamSpec, ...] | None, params: Mapping[str, object], surface: str,
) -> tuple[dict, list[str]]:
    """``(lo que llega al tool, lo que se nombra como ignorado)`` segun su contrato.

    Una herramienta sin declarar (``specs is None``) recibe todo, como antes, y no se
    nombra nada: no hay contra que comparar. Una declarada:

    - en **local**, recibe todo y se nombran las claves que NO declara: una clave mal
      escrita (``service_levl``) deja de pasar en silencio. No se descartan: los paquetes
      comparten una bolsa de parametros entre pasos (``scm_agent/packages.py``), y no hay
      modo de bloqueo -- ``strict_params`` conserva su significado.
    - en **publico**, ademas se descartan, y con ellas las declaradas cuya exposicion no es
      ``public`` (rutas, conexiones, identidad, lo que pone el codigo).

    Se aplica sobre lo que mando el llamador, antes del perfil del cliente: una clave del
    perfil no la mando nadie.
    """
    params = dict(params)
    if specs is None:
        return params, []
    declarados = {spec.name: spec for spec in specs}
    fuera = {k for k in params if k not in declarados}
    if surface == SURFACE_LOCAL:
        return params, sorted(fuera)
    fuera |= {k for k in params if k in declarados and declarados[k].exposure != EXPOSURE_PUBLIC}
    return {k: v for k, v in params.items() if k not in fuera}, sorted(fuera)
