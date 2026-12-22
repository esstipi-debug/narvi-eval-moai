"""Browser sign-in: the operator types the key once and reads its pages from a browser (P-30).

Plan ``specs/003-frontera-determinista/plan.md``, pending P-30, closed by the user's decision on
2026-11-14 ("Si, despues"). Since "cerrar por defecto" the doorkeeper
(``webapp/security.py::portero_middleware``) asks for ``X-API-Key`` on every route outside
``webapp/rutas_publicas.py``, whether or not a key is configured -- and a browser navigation sends
no header, so ``/tower``, ``/operator`` and the API docs stopped opening from a browser.

``/entrar`` takes the key once, in a POST form, and answers with a session cookie that opens ONLY
reads (GET/HEAD) of :data:`LECTURAS_CON_SESION`: the routes that answered without the header until
that change. The cookie carries an expiry, a random nonce and an HMAC under a key derived from the
API key -- never the key itself. A copied cookie does not reveal it, and rotating the key closes
every session at once. The cookie is ``HttpOnly`` and ``SameSite=Strict``, is ``Secure`` in
production, and lasts :data:`DURACION_SEGUNDOS`.

Anything that changes something still needs the header, so another site's page cannot drive a
write with the operator's cookie. ``SameSite=Strict`` already keeps the browser from sending it
there; the rule does not depend on that. The form refuses another site's requests and limits
failed attempts per client, and a failed attempt says the same whatever went wrong. Fail closed:
with no key configured there is nothing to compare against, so nobody signs in.
``tests/test_sesion_del_navegador.py`` holds each of those.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import math
import os
import secrets
import time
from collections import OrderedDict, deque
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Match

from webapp import rutas_efectivas

COOKIE = "kern_session"
DURACION_SEGUNDOS = 12 * 60 * 60
#: Failed sign-ins a client may make inside :data:`VENTANA_SEGUNDOS` before the form answers 429.
#: Per process (each worker counts its own) and per client -- see :func:`_cliente` for what
#: "client" means behind a proxy.
INTENTOS_MAXIMOS = 5
VENTANA_SEGUNDOS = 5 * 60
#: Bound on the clients remembered, so a scripted run of fresh addresses cannot grow it forever.
_CLIENTES_MAXIMOS = 10_000

#: What the session opens, by route template as the app registers it. The routes that answered
#: without the header until "cerrar por defecto": the operator's own pages and the API
#: documentation. Reads only.
LECTURAS_CON_SESION = frozenset({
    "/tower", "/api/events", "/operator", "/operator-docs",
    "/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json",
})
#: Inside a mount the session opens fewer files than the mount serves. ``/operator-docs`` serves
#: the whole ``documentation/operator/`` folder, and the ``/operator`` page reads only its
#: markdown: anything else there (a CSV, say) needs the header (security review, P-30).
_SOLO_EN_EL_MONTAJE = {"/operator-docs": (".md",)}
#: The header a deploy's proxy fills with the caller's real address, when the deploy names it
#: (``Fly-Client-IP`` on Fly). Unset, the attempt limit counts by the address the server sees.
CLIENT_IP_HEADER_ENV = "LINCHPIN_CLIENT_IP_HEADER"
DESTINO_POR_OMISION = "/tower"
_LECTURA = frozenset({"GET", "HEAD"})
_VERSION = "v1"
#: Compared against when no key is configured, so a sign-in takes the same path either way.
_RELLENO = secrets.token_bytes(32)

_FALLAS: OrderedDict[str, deque[float]] = OrderedDict()


# -- the token: what the cookie carries --------------------------------------------------------


def _clave_de_firma(api_key: str) -> bytes:
    return hmac.new(api_key.encode("utf-8"), b"kern-browser-session-" + _VERSION.encode(), hashlib.sha256).digest()


def _firma(api_key: str, cuerpo: str) -> str:
    return hmac.new(_clave_de_firma(api_key), cuerpo.encode("utf-8"), hashlib.sha256).hexdigest()


def emitir(api_key: str, *, ahora: float | None = None) -> str:
    """A session token: ``v1.<expiry>.<nonce>.<hmac>``. Never contains the key."""
    vence = int((time.time() if ahora is None else ahora) + DURACION_SEGUNDOS)
    cuerpo = f"{_VERSION}.{vence}.{secrets.token_urlsafe(16)}"
    return f"{cuerpo}.{_firma(api_key, cuerpo)}"


def valida(token: str, api_key: str, *, ahora: float | None = None) -> bool:
    """Whether ``token`` was issued under ``api_key`` and has not expired. False without a key."""
    if not api_key or not token:
        return False
    partes = token.split(".")
    if len(partes) != 4 or partes[0] != _VERSION or not partes[1].isdigit():
        return False
    esperada = _firma(api_key, ".".join(partes[:3]))
    if not hmac.compare_digest(partes[3].encode("utf-8"), esperada.encode("utf-8")):
        return False
    return int(partes[1]) > (time.time() if ahora is None else ahora)


# -- what the doorkeeper asks ------------------------------------------------------------------


def abre(request: Request, ruta: object, api_key: str) -> bool:
    """Whether this request's session cookie opens ``ruta``: a read of a session page, signed
    under the configured key and not expired."""
    plantilla = getattr(ruta, "path", None)
    if request.method not in _LECTURA or plantilla not in LECTURAS_CON_SESION:
        return False
    extensiones = _SOLO_EN_EL_MONTAJE.get(plantilla)
    if extensiones is not None and not request.url.path.lower().endswith(extensiones):
        return False
    return valida(request.cookies.get(COOKIE, ""), api_key)


def lleva_a_entrar(request: Request, ruta: object, api_key: str) -> bool:
    """Whether a refused request is a browser navigation to a session page that the form could
    open: with a key configured, a GET that asks for HTML. Without a key there is no form to
    send it to -- it stays a 401."""
    return (
        bool(api_key)
        and request.method == "GET"
        and getattr(ruta, "path", None) in LECTURAS_CON_SESION
        and "text/html" in request.headers.get("accept", "")
    )


def url_de_entrada(request: Request) -> str:
    """``/entrar`` with the page to come back to. A path, never the key."""
    return "/entrar?siguiente=" + quote(request.url.path, safe="/")


# -- the form ----------------------------------------------------------------------------------


router = APIRouter()


@router.get("/entrar", response_class=HTMLResponse)
def entrar_pagina(request: Request, siguiente: str = DESTINO_POR_OMISION) -> Response:
    """The sign-in form, or -- with a valid session already -- where to go and how to leave."""
    from webapp import security

    destino = _destino_seguro(request, siguiente)
    if valida(request.cookies.get(COOKIE, ""), security.API_KEY):
        return _pagina(_ya_adentro(destino))
    return _pagina(_formulario(destino))


@router.post("/entrar")
def entrar(
    request: Request, clave: str = Form(""), siguiente: str = Form(DESTINO_POR_OMISION),
) -> Response:
    """Compare the key in constant time and, if it matches, leave the session cookie."""
    from webapp import security

    if _de_otro_sitio(request):
        return _pagina(_aviso("Este formulario solo acepta pedidos de esta misma página."), status_code=403)
    cliente = _cliente(request)
    espera = _espera(cliente, time.monotonic())
    if espera:
        return _pagina(
            _aviso("Demasiados intentos. Esperá unos minutos y volvé a probar."),
            status_code=429, headers={"Retry-After": str(espera)},
        )
    api_key = security.API_KEY
    # Digests of both sides, so not even the key's length shows in how long the answer takes.
    escrita = hashlib.sha256(clave.encode("utf-8")).digest()
    esperada = hashlib.sha256(api_key.encode("utf-8")).digest() if api_key else _RELLENO
    coincide = hmac.compare_digest(escrita, esperada)
    destino = _destino_seguro(request, siguiente)
    if not (api_key and coincide):
        _anotar_falla(cliente, time.monotonic())
        return _pagina(_formulario(destino, fallo=True), status_code=401)
    _FALLAS.pop(cliente, None)
    respuesta = RedirectResponse(destino, status_code=303)
    respuesta.headers["Cache-Control"] = "no-store"
    respuesta.set_cookie(
        COOKIE, emitir(api_key), max_age=DURACION_SEGUNDOS, path="/",
        httponly=True, secure=_segura(request, security.ENV), samesite="strict",
    )
    return respuesta


@router.post("/salir")
def salir(request: Request) -> Response:
    """Drop the session cookie from this browser. A copied token still works until it expires
    (it is stateless); rotating the key closes every session."""
    from webapp import security

    if _de_otro_sitio(request):
        return _pagina(_aviso("Este formulario solo acepta pedidos de esta misma página."), status_code=403)
    respuesta = RedirectResponse("/", status_code=303)
    respuesta.delete_cookie(
        COOKIE, path="/", httponly=True, secure=_segura(request, security.ENV), samesite="strict",
    )
    return respuesta


def reiniciar_intentos() -> None:
    """Forget every failed attempt (tests)."""
    _FALLAS.clear()


# -- the rules behind the form -----------------------------------------------------------------


def _de_otro_sitio(request: Request) -> bool:
    """A browser says where a form came from: ``Sec-Fetch-Site``, and ``Origin`` on a POST.
    Only this page itself (``same-origin``) or a typed address (``none``) count as here. An
    ``Origin`` that does not even parse counts as another site."""
    sitio = request.headers.get("sec-fetch-site", "").strip().lower()
    if sitio and sitio not in ("same-origin", "none"):
        return True
    origen = request.headers.get("origin")
    if origen is None:
        return False
    try:
        anfitrion = urlsplit(origen).netloc.lower()
    except ValueError:
        return True
    return origen.strip().lower() == "null" or anfitrion != request.url.netloc.lower()


def _cliente(request: Request) -> str:
    """Who is trying, for the attempt limit.

    The address the server sees. Behind a proxy that is the proxy's, shared by every visitor:
    then a run of wrong keys from anyone holds back everyone, the operator included, until the
    window passes (security review, P-30). A deploy whose proxy writes the caller's real address
    into a header it controls names that header in :data:`CLIENT_IP_HEADER_ENV` (``Fly-Client-IP``
    on Fly), and the limit counts by it. Only such a header can be trusted: one a caller can send
    would let it pick a fresh bucket for every guess.
    """
    cabecera = os.environ.get(CLIENT_IP_HEADER_ENV, "").strip()
    if cabecera:
        valor = request.headers.get(cabecera, "").split(",")[0].strip()
        if valor:
            return valor[:64]
    return request.client.host if request.client else "anon"


def _segura(request: Request, entorno: str) -> bool:
    """``Secure`` in production, and over HTTPS anywhere. Not over plain local HTTP: there the
    browser would drop the cookie and nobody could sign in to a development server."""
    return entorno == "production" or request.url.scheme == "https"


def _espera(cliente: str, ahora: float) -> int:
    """Seconds this client must wait before trying again; 0 when it may try now."""
    fallas = _FALLAS.get(cliente)
    if not fallas:
        return 0
    while fallas and fallas[0] <= ahora - VENTANA_SEGUNDOS:
        fallas.popleft()
    if len(fallas) < INTENTOS_MAXIMOS:
        return 0
    return max(1, math.ceil(fallas[0] + VENTANA_SEGUNDOS - ahora))


def _anotar_falla(cliente: str, ahora: float) -> None:
    fallas = _FALLAS.setdefault(cliente, deque())
    _FALLAS.move_to_end(cliente)
    fallas.append(ahora)
    while len(_FALLAS) > _CLIENTES_MAXIMOS:
        _FALLAS.popitem(last=False)


def _destino_seguro(request: Request, siguiente: str) -> str:
    """Where to go after signing in: a session page of this app, or the Tower. Never another
    site -- an open redirect would make the form a hop for a phishing link -- and never a write."""
    try:
        partes = urlsplit(siguiente or "")
    except ValueError:
        return DESTINO_POR_OMISION
    camino = partes.path
    if partes.scheme or partes.netloc or not camino.startswith("/") or camino.startswith("//"):
        return DESTINO_POR_OMISION
    if "\\" in camino or ".." in camino.split("/"):
        return DESTINO_POR_OMISION
    alcance = {"type": "http", "path": camino, "root_path": "", "method": "GET"}
    # Una ruta de un router incluido cuenta por la de adentro, con su plantilla completa.
    for ruta in rutas_efectivas.rutas_efectivas(request.app.router.routes):
        coincide, _ = ruta.matches(alcance)
        if coincide is Match.FULL:
            return camino if getattr(ruta, "path", None) in LECTURAS_CON_SESION else DESTINO_POR_OMISION
    return DESTINO_POR_OMISION


# -- the page ----------------------------------------------------------------------------------


_ESTILO = """
:root{color-scheme:dark;--ink:#080b11;--panel:#0f141d;--line:#1f2733;--txt:#e6edf3;--dim:#8b98a8;
--accent:#4fd1c5;--warn:#f0b35a;--sans:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--ink);color:var(--txt);
font:15px/1.55 var(--sans);padding:16px}
main{width:100%;max-width:420px;background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:28px}
h1{margin:0 0 8px;font-size:20px}
p{margin:0 0 16px;color:var(--dim)}
label{display:block;margin:0 0 6px;font-weight:600}
input[type=password]{width:100%;padding:10px 12px;border-radius:8px;border:1px solid var(--line);
background:var(--ink);color:var(--txt);font:14px var(--sans)}
button,a.boton{display:inline-block;margin-top:16px;padding:10px 16px;border-radius:8px;border:0;
background:var(--accent);color:#04201d;font:600 14px var(--sans);text-decoration:none;cursor:pointer}
.fallo{color:var(--warn)}
form.salir button{background:transparent;color:var(--dim);border:1px solid var(--line)}
"""


def _pagina(cuerpo: str, *, status_code: int = 200, headers: dict[str, str] | None = None) -> HTMLResponse:
    documento = (
        '<!doctype html><html lang="es"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="dark"><meta name="robots" content="noindex">'
        f"<title>Entrar a Kern</title><style>{_ESTILO}</style></head><body><main>{cuerpo}</main></body></html>"
    )
    respuesta = HTMLResponse(documento, status_code=status_code, headers=headers)
    respuesta.headers["Cache-Control"] = "no-store"
    return respuesta


def _formulario(destino: str, *, fallo: bool = False) -> str:
    aviso = '<p class="fallo" role="alert">No se pudo entrar.</p>' if fallo else ""
    return (
        "<h1>Entrar</h1>"
        "<p>Escribí la clave de API de este servidor. Abre por 12 horas la lectura del Tower, de las "
        "páginas del operador y de la documentación de la API. Lo que cambia algo sigue pidiendo la "
        "clave en cada pedido.</p>"
        f"{aviso}"
        '<form method="post" action="/entrar">'
        '<label for="clave">Clave de API</label>'
        '<input id="clave" type="password" name="clave" autocomplete="current-password" required autofocus>'
        f'<input type="hidden" name="siguiente" value="{html.escape(destino, quote=True)}">'
        "<button type=\"submit\">Entrar</button></form>"
    )


def _ya_adentro(destino: str) -> str:
    return (
        "<h1>Ya entraste</h1>"
        "<p>La sesión abre la lectura hasta que venza o salgas.</p>"
        f'<a class="boton" href="{html.escape(destino, quote=True)}">Seguir</a>'
        '<form class="salir" method="post" action="/salir"><button type="submit">Salir</button></form>'
    )


def _aviso(texto: str) -> str:
    return f'<h1>Entrar</h1><p class="fallo" role="alert">{html.escape(texto)}</p>'
