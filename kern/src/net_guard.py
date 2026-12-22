"""Una URL que llega de afuera no hace que Kern le hable a una direccion privada.

El defecto (2026-11-13, ``specs/003-frontera-determinista/plan.md``, PR-S): ``price_watch``
rastrea el ``seed_url`` que manda el llamador, y la unica compuerta era ``robots.txt``.
Con ``http://169.254.169.254/latest/meta-data/`` (el servicio de metadatos de una nube) o
con ``http://10.0.0.5/`` el servidor iba a buscar el ``robots.txt`` de esa direccion y,
si contestaba que si, la rastreaba. Lo mismo vale para toda direccion que un llamador
publico escribe: el Odoo de ``POST /api/odoo-lead-time``, la tienda de
``POST /api/shopify-scan`` y el enlace de descarga masiva que esa tienda devuelve.

La regla: solo ``http``/``https``; el host tiene que resolver, y TODAS sus direcciones
tienen que ser publicas (``ipaddress.is_global``, y ademas ni multicast ni una IPv4
escondida adentro de una IPv6). Un host que no resuelve se RECHAZA: falla cerrada.

Donde se llama, y por que ahi: en las costuras de red -- justo antes de abrir la
conexion --, no donde entra el parametro. Los tests de esos modulos reemplazan esas
costuras por dobles, asi que no consultan DNS; y la suite entera corre con un
resolvedor doble (``tests/conftest.py``), del mismo modo que corre con las aprobaciones
sin firma. Un test que quiera el resolvedor real lo pide con
``monkeypatch.setattr(net_guard, "resolve_host", net_guard.system_resolve)``.

Lo que NO cubre, dicho para que nadie lo crea cubierto:

- **DNS rebinding fuera del rastreo.** Donde la guardia resuelve y despues la libreria
  que conecta resuelve otra vez (``robots.txt``, las paginas de precio, Odoo y Shopify por
  sus rutas), un atacante que controla el DNS del nombre puede contestar publico la
  primera vez y privado la segunda. El rastreo de scrapy NO tiene ese hueco: su
  resolvedor (``src/net_guard_scrapy.py``) valida cada nombre, subdominios y
  redirecciones incluidos, y scrapy conecta a la direccion que ese mismo resolvedor dio.
- **Redirecciones de ``robots.txt``.** ``RobotFileParser.read`` sigue redirecciones; la
  respuesta solo decide permitido/prohibido, asi que lo que se filtra es un bit.
- **Un proxy de salida.** Si el proceso sale por un proxy, el que resuelve es el proxy.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Sequence
from urllib.parse import urlsplit

ALLOWED_SCHEMES = ("http", "https")

#: NAT64 de prefijo bien conocido (RFC 6052): en una red NAT64, ``64:ff9b::a00:5`` ES
#: ``10.0.0.5``. ``is_global`` lo da por publico, asi que se mira la IPv4 de adentro.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")

#: Rangos que ``is_global`` da por publicos y no lo son para este proposito: IPv6 con una
#: IPv4 "compatible" adentro (obsoleta, ``::10.0.0.5``), site-local (obsoleta, nunca
#: publica) y el anycast de relevos 6to4 (deprecado por RFC 7526).
_NO_PUBLICAS = (
    ipaddress.ip_network("::/96"),
    ipaddress.ip_network("fec0::/10"),
    ipaddress.ip_network("192.88.99.0/24"),
)


class OutboundURLRefused(ValueError):
    """Kern no se conecta a esa direccion. Es un ``ValueError`` a proposito: los
    ``_<x>_prepare`` de ``scm_agent/tools.py`` lo mapean a ``needs_data``."""


def system_resolve(host: str) -> tuple[str, ...]:
    """Las direcciones del host segun el resolvedor del sistema. Levanta ``OSError``."""
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return tuple(sorted({str(info[4][0]) for info in infos}))


#: La costura del resolvedor. Se busca en el modulo en cada llamada, asi que un test la
#: reemplaza con ``monkeypatch.setattr(net_guard, "resolve_host", ...)``.
resolve_host = system_resolve


def is_public_address(address: str) -> bool:
    """``True`` solo si una conexion a ``address`` sale a internet y no a una red propia."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if any(ip.version == red.version and ip in red for red in _NO_PUBLICAS):
        return False
    return bool(ip.is_global) and not ip.is_multicast


def _literal(host: str) -> str | None:
    try:
        return str(ipaddress.ip_address(host.split("%", 1)[0]))
    except ValueError:
        return None


def check_outbound_url(url: object, *, what: str = "URL") -> str:
    """Devuelve ``url`` sin tocar si Kern puede conectarse ahi; si no, levanta
    :class:`OutboundURLRefused`. El mensaje nombra el host, nunca el usuario ni la clave
    que la URL pueda traer adentro."""
    text = str(url or "").strip()
    parts = urlsplit(text)
    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise OutboundURLRefused(
            f"{what}: only http(s) URLs are fetched, got scheme {scheme or '(none)'!r}"
        )
    try:
        host = parts.hostname
    except ValueError:
        host = None
    if not host:
        raise OutboundURLRefused(f"{what}: the URL names no host")
    # Un solo mensaje para "apunta a una red propia" y "no resuelve", y sin las
    # direcciones: dos mensajes distintos, o la IP que contesto un DNS interno, le dirian
    # a un llamador que nombres existen adentro y a donde apuntan.
    rechazo = OutboundURLRefused(
        f"{what}: {host} is not a public internet address (or does not resolve); "
        "Kern only connects to public internet hosts"
    )
    literal = _literal(host)
    if literal is not None:
        addresses: Sequence[str] = (literal,)
    else:
        try:
            addresses = resolve_host(host)
        except (OSError, UnicodeError) as exc:
            raise rechazo from exc
    if not addresses or not all(is_public_address(a) for a in addresses):
        raise rechazo
    return text
