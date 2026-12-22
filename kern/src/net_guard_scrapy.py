"""El resolvedor de DNS del rastreo: ningun nombre sale a una direccion no publica.

La revision de seguridad de PR-S (plan ``003-frontera-determinista``) lo encontro: la guardia
de ``src/net_guard.py`` miraba solo el host de la semilla, y ``allowed_domains`` acota por
NOMBRE, no por direccion -- scrapy sigue subdominios del dominio permitido. Con
``www.atacante.com`` publico, un enlace a ``x.www.atacante.com`` que resuelve a
``169.254.169.254`` se descargaba, y ``seo_audit`` devolvia titulos y status de lo que
contestara adentro.

``advertools.crawl`` corre scrapy en un SUBPROCESO, asi que la guardia no puede ser un objeto:
es este resolvedor, nombrado en la configuracion (``DNS_RESOLVER``). Valida cada resolucion
-- semilla, subdominios, redirecciones, ``robots.txt`` -- y scrapy conecta a la direccion
que el mismo devolvio, asi que aca no hay ventana de rebinding. Un literal IP no pasa por
un resolvedor; a esos los filtra ``allowed_domains`` (una IP no es subdominio de un nombre),
y la semilla la mira ``check_outbound_url`` en el proceso padre.

Importa scrapy a nivel de modulo a proposito: solo lo importa el subproceso del rastreo,
que ya lo tiene. Nada de la cadena de arranque de la web lo nombra fuera de un string.
"""

from __future__ import annotations

from scrapy.resolver import CachingThreadedResolver
from twisted.internet.error import DNSLookupError

from src import net_guard

#: Lo que ``_crawl_domain`` pone en ``custom_settings["DNS_RESOLVER"]``.
RESOLVER_PATH = "src.net_guard_scrapy.PublicOnlyResolver"


def refuse_non_public(address: str, name: str) -> str:
    """El callback de cada resolucion: la direccion si es publica, si no ``DNSLookupError``."""
    if not net_guard.is_public_address(str(address)):
        raise DNSLookupError(f"{name}: not a public internet address; refused by src/net_guard.py")
    return address


class PublicOnlyResolver(CachingThreadedResolver):
    """``CachingThreadedResolver`` que rechaza toda resolucion a una direccion no publica."""

    def getHostByName(self, name, timeout=()):  # noqa: N802 - interfaz de Twisted
        deferred = super().getHostByName(name, timeout)
        deferred.addCallback(refuse_non_public, name)
        return deferred
