"""Una conexion a un sistema externo sale ENTERA del llamador o ENTERA del servidor.

El defecto que esto cierra (2026-11-13, plan ``003-frontera-determinista``, PR-S): cuatro
jobs armaban su conexion campo por campo con ``params.get(k) or os.environ.get(K)``. Un
llamador de ``POST /api/jobs`` que mandaba SOLO ``odoo_url`` heredaba la base, el usuario
y la clave de API del servidor, y ``OdooClient.__init__`` autentica contra esa URL: la
clave del servidor viajaba al host que el llamador habia elegido. En Shopify, el token
salia como cabecera hacia la ``shopify_shop_url`` recibida.

La regla, por grupo de conexion (:data:`GROUPS`):

- si ``params`` trae ALGUN dato del grupo, tiene que traerlos todos; si falta uno, es un
  ``ValueError`` que nombra las claves -- nunca un valor -- y el entorno ni se consulta;
- si no trae ninguno, salen todos del entorno del servidor; si al entorno le falta alguno,
  no hay conexion (``None``) y cada job decide, como antes, si cae a su doble de demo o
  se niega.

Una URL del llamador nunca se junta con un secreto del servidor. Lo que esto NO decide es
si un llamador publico puede pasar datos de conexion: eso lo decide la superficie
(``scm_agent/surface.py``), que en publico los descarta antes de que lleguen al job.

Solo libreria estandar: lo importan jobs que viven en la cadena de arranque de la web.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class ConnectionGroup:
    """Los datos que hacen UNA conexion: ``(clave de params, variable de entorno)``."""

    system: str
    fields: tuple[tuple[str, str], ...]

    @property
    def param_keys(self) -> tuple[str, ...]:
        return tuple(clave for clave, _ in self.fields)

    @property
    def env_vars(self) -> tuple[str, ...]:
        return tuple(variable for _, variable in self.fields)


ODOO = ConnectionGroup("Odoo", (
    ("odoo_url", "ODOO_URL"),
    ("odoo_db", "ODOO_DB"),
    ("odoo_username", "ODOO_USERNAME"),
    ("odoo_api_key", "ODOO_API_KEY"),
))
SHOPIFY = ConnectionGroup("Shopify", (
    ("shopify_shop_url", "SHOPIFY_SHOP_URL"),
    ("shopify_access_token", "SHOPIFY_ACCESS_TOKEN"),
))
MELI = ConnectionGroup("MercadoLibre", (
    ("meli_access_token", "MELI_ACCESS_TOKEN"),
    ("meli_user_id", "MELI_USER_ID"),
))
UNLEASHED = ConnectionGroup("Unleashed", (
    ("unleashed_api_id", "UNLEASHED_API_ID"),
    ("unleashed_api_key", "UNLEASHED_API_KEY"),
))
CIN7 = ConnectionGroup("Cin7", (
    ("cin7_account_id", "CIN7_ACCOUNT_ID"),
    ("cin7_application_key", "CIN7_APPLICATION_KEY"),
))
STARSHIPIT = ConnectionGroup("Starshipit", (
    ("starshipit_api_key", "STARSHIPIT_API_KEY"),
    ("starshipit_subscription_key", "STARSHIPIT_SUBSCRIPTION_KEY"),
))

#: Todo grupo de conexion que un job arma. ``scm_agent/surface.py`` bloquea en publico
#: cada clave de cada uno, asi que un grupo nuevo queda bloqueado al declararse aca.
GROUPS: tuple[ConnectionGroup, ...] = (ODOO, SHOPIFY, MELI, UNLEASHED, CIN7, STARSHIPIT)

#: Configuracion que viaja con una conexion pero no es una credencial: elige QUE parte de
#: la cuenta se lee, no A DONDE se conecta. Queda fuera de la regla de no mezclar -- un
#: llamador local puede fijar la sucursal y usar la tienda del entorno -- y aun asi se
#: bloquea en publico, porque ahi la cuenta es la del servidor.
SETTINGS: Mapping[str, str] = {"location_id": "SHOPIFY_LOCATION_ID"}


def _given(value: object) -> bool:
    """Un dato ausente es ``None`` o texto vacio; un ``0`` o ``False`` es un dato."""
    return value is not None and not (isinstance(value, str) and not value.strip())


def resolve(
    group: ConnectionGroup,
    params: Mapping[str, object] | None,
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, object] | None:
    """Los datos de conexion de ``group``, todos de un solo lado, por clave de params.

    ``environ`` es para los tests; por omision es ``os.environ``. Devuelve los valores
    del llamador tal cual llegaron (un ``meli_user_id`` numerico sigue siendo numero).
    """
    params = params or {}
    supplied = [clave for clave in group.param_keys if _given(params.get(clave))]
    if supplied:
        missing = [clave for clave in group.param_keys if clave not in supplied]
        if missing:
            raise ValueError(
                f"{group.system} connection: params supply {', '.join(supplied)} but not "
                f"{', '.join(missing)}. A {group.system} connection comes entirely from params "
                f"or entirely from the server's environment ({', '.join(group.env_vars)}), "
                "never mixed: a mixed one would send the server's credentials to an address "
                "the caller chose."
            )
        return {clave: params[clave] for clave in group.param_keys}
    entorno = os.environ if environ is None else environ
    valores = {clave: entorno.get(variable) for clave, variable in group.fields}
    if all(_given(v) for v in valores.values()):
        return valores
    return None
