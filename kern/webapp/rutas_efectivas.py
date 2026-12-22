"""Las rutas tal como las despacha el router, cada una con su plantilla completa.

``app.include_router`` cambio de forma en FastAPI 0.137.0 (2026-06-14). Hasta la 0.136.x copiaba
cada ruta del router incluido a ``app.router.routes``, con el prefijo ya puesto en su ``path``.
Desde la 0.137.0 deja un solo envoltorio por inclusion (``fastapi.routing._IncludedRouter``, sin
``path``) y resuelve adentro la ruta que contesta. Lo que recorria ``app.routes`` y leia
``ruta.path`` -- el portero de ``webapp/security.py``, la sesion del navegador y los tests que
inventarian las rutas -- veia ese envoltorio y no la ruta: con una instalacion limpia (fastapi
0.163.1, 2026-11-15) ``/entrar`` y ``/iso`` contestaban 401, y la suite local no lo veia porque el
Python del sistema tenia fastapi 0.135.1.

Este modulo es el unico lugar del repo que conoce las dos formas. Abre el envoltorio con el mismo
metodo con que FastAPI recorre sus rutas (``effective_route_contexts``), sin importar nada privado,
asi que corre igual con la 0.135 y con la 0.163. Una forma que no reconoce se entrega tal cual: si
coincide con el pedido, sin ``path`` no esta en ninguna lista, y el portero la cierra.
``tests/test_rutas_efectivas.py`` fija las dos formas y se pone rojo si FastAPI vuelve a cambiarla.

Lo que el router despacha por fuera de esta lista no pasa por aca: las rutas de baja prioridad que
registra el metodo ``frontend`` de la app (FastAPI posteriores a la 0.137) se prueban despues de
todas las demas, el portero no las veria y pasarian sin clave. Kern no registra ninguna, y el mismo archivo de tests
frena la primera que aparezca (revision de seguridad del 2026-11-15).
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any

from starlette.routing import Match
from starlette.types import Scope


def rutas_efectivas(rutas: Iterable[Any]) -> Iterator[Any]:
    """Cada ruta como la despacha el router, en su orden, con ``path`` = la plantilla completa.

    Un router incluido se reemplaza por las rutas que lleva adentro, en el orden en que el router
    las prueba (los routers anidados, en su lugar). En cada una, la ruta de FastAPI es el contexto
    mismo, con el prefijo ya puesto en ``path`` y en ``matches``; una de Starlette o un montaje
    viene aparte, en una copia ya prefijada (``starlette_route``). Lo demas pasa tal cual.
    """
    for ruta in rutas:
        contextos = getattr(ruta, "effective_route_contexts", None)
        if not callable(contextos):
            yield ruta
            continue
        for contexto in contextos():
            propia = getattr(contexto, "starlette_route", None)
            yield propia if propia is not None else contexto


def ruta_de_destino(rutas: Iterable[Any], alcance: Scope) -> Any | None:
    """La ruta a la que el router mandaria este pedido, o ``None``.

    La regla del router: gana la primera coincidencia COMPLETA y, si no hay ninguna, la primera
    PARCIAL (camino correcto, metodo equivocado: el router contesta 405). Sobre las rutas
    efectivas da lo mismo que el router anidado de FastAPI 0.137+, que tambien elige la primera
    completa de adentro y, sin ella, la primera parcial. Un montaje coincide con todo su prefijo.
    """
    parcial = None
    for ruta in rutas_efectivas(rutas):
        coincide, _ = ruta.matches(alcance)
        if coincide is Match.FULL:
            return ruta
        if coincide is Match.PARTIAL and parcial is None:
            parcial = ruta
    return parcial
