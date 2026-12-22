"""Registro de claves publicas de quienes aprueban escrituras (esquema Ed25519).

Un archivo JSON, nombrado por ``LINCHPIN_APPROVER_KEYS``, que mapea cada aprobador a su
clave PUBLICA Ed25519: los 32 bytes crudos en base64 (lo que devuelve
``encode_public_key``)::

    {"m.rios": "kD8W...=", "a.rojas": "Zt3q...="}

La clave privada nunca pasa por el servidor: la guarda quien firma, y firma en su equipo
(``nosilo_core.writeback.sign_approval``). Con el servidor sabiendo solo claves publicas,
nada de lo que el servidor tiene alcanza para fabricar una aprobacion a nombre de otro.

``cryptography`` se importa adentro de cada funcion, como ``anthropic`` en
``nosilo_core.llm``: el core sigue importando sin el paquete, y el esquema HMAC no lo usa.
Sin el paquete, el esquema Ed25519 falla cerrado (``nosilo_core.writeback`` lo reporta).
"""

from __future__ import annotations

import base64
import binascii
import json
import os
from pathlib import Path
from typing import Any

#: Ruta ABSOLUTA del archivo de claves publicas. Con la variable presente (aun vacia),
#: ``nosilo_core.writeback`` verifica cada aprobacion contra la clave de quien la firma.
APPROVER_KEYS_ENV = "LINCHPIN_APPROVER_KEYS"

_P = 2**255 - 19
#: La coordenada y (modulo p) de los cinco puntos de orden pequeno de Ed25519: el neutro,
#: el de orden 2, el de orden 4 y los dos de orden 8 (la misma lista de bloqueo que usa
#: libsodium). Con uno de estos como clave publica, una firma armada SIN clave privada
#: verifica (R = neutro y S = 0 alcanza contra el neutro), y ``cryptography`` no los
#: rechaza: medido. Un placeholder de ceros en el registro seria una firma en blanco.
_SMALL_ORDER_Y = frozenset({
    0,
    1,
    _P - 1,
    2707385501144840649318225287225658788936804267575313519463743609750303402022,
    55188659117513257062467267217118295137698188065244968500265048394206261417927,
})


def _small_order(raw: bytes) -> bool:
    """Si ``raw`` codifica un punto de orden pequeno, tambien con una y no canonica (>= p)."""
    y = int.from_bytes(raw, "little") & ((1 << 255) - 1)  # sin el bit de signo de x
    return y % _P in _SMALL_ORDER_Y


def _unique_names(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Un objeto JSON con un nombre repetido: ``json`` se quedaria con el ultimo en silencio."""
    names = [name for name, _ in pairs]
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        raise ValueError(f"aprobador repetido en el registro: {', '.join(repeated)}")
    return dict(pairs)


def encode_public_key(public_key: Any) -> str:
    """Una clave publica Ed25519 como la guarda el registro: 32 bytes crudos en base64."""
    from cryptography.hazmat.primitives import serialization

    raw = public_key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(raw).decode("ascii")


def load_approver_keys(path: str | Path) -> dict[str, object]:
    """``{aprobador: Ed25519PublicKey}`` leido de ``path``.

    Todo o nada: un archivo que falta, que no es JSON, que no es un objeto, con un nombre
    repetido, con UNA clave que no es Ed25519 o que es de orden pequeno, o con la misma clave
    bajo dos nombres levanta ``ValueError`` con la razon. Un registro leido a medias dejaria
    afuera a alguien sin decirlo, y eso se lee igual que "no esta autorizado". Una clave,
    una persona: con una clave compartida el audit no puede decir quien de los dos firmo.
    """
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_unique_names)
    except (OSError, ValueError, RecursionError) as exc:
        raise ValueError(f"no se pudo leer el registro de claves {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"el registro de claves {path} tiene que ser un objeto {{aprobador: clave}}")
    keys: dict[str, object] = {}
    owner_of: dict[bytes, str] = {}
    for approver, encoded in data.items():
        try:
            raw = base64.b64decode(encoded, validate=True)
            keys[approver] = Ed25519PublicKey.from_public_bytes(raw)
        except (TypeError, ValueError, binascii.Error) as exc:
            raise ValueError(
                f"{path}: la clave de {approver!r} no es una clave publica Ed25519 (32 bytes en base64): {exc}"
            ) from exc
        if _small_order(raw):
            raise ValueError(f"{path}: la clave de {approver!r} es de orden pequeno: verifica firmas que nadie firmo")
        if raw in owner_of:
            raise ValueError(f"{path}: {owner_of[raw]!r} y {approver!r} tienen la misma clave")
        owner_of[raw] = approver
    return keys


def configured_approver_keys() -> dict[str, object]:
    """El registro que nombra ``LINCHPIN_APPROVER_KEYS``, leido en cada llamada (como el
    secreto HMAC): rotar una clave es editar el archivo, sin reiniciar. ``ValueError`` si
    la variable falta o esta vacia, si la ruta no es absoluta (una relativa depende del
    directorio desde el que arranco cada proceso) o si el archivo no se puede usar.

    El archivo es la raiz de confianza del esquema: el proceso que aplica escrituras tiene
    que poder leerlo y NO escribirlo. Si puede escribirlo, puede registrar una clave suya.
    """
    path = os.environ.get(APPROVER_KEYS_ENV, "").strip()
    if not path:
        raise ValueError(f"{APPROVER_KEYS_ENV} no esta configurada: no hay claves contra las que verificar")
    if not Path(path).is_absolute():
        raise ValueError(f"{APPROVER_KEYS_ENV} tiene que ser una ruta absoluta, no {path!r}")
    return load_approver_keys(path)
