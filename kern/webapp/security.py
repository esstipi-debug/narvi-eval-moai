"""Security layer for the Inventory Planner web app.

Three controls, all configured by environment variable:

* **Security headers + path-aware CSP** — always on. Every route gets the
  strict policy (`_BASE_CSP`); `/console` previously carried a relaxed CSP for
  its React/Babel prototype, now retired in favor of local vanilla modules.
* **Rate limiting** — sliding window per client IP. Disabled unless
  ``LINCHPIN_RATE_LIMIT`` > 0.
* **API-key gate** — closed by default (2026-11-14). Every route outside
  ``webapp/rutas_publicas.py`` requires ``X-API-Key``; without ``LINCHPIN_API_KEY`` /
  ``KERN_API_KEY`` configured those routes answer 401 saying so, unless the
  development switch ``LINCHPIN_ALLOW_OPEN_API=1`` opens them. Until that date a
  missing key was a no-op and the app was open.

Config is read at *call time* via module globals so tests (and a reload) can
flip it with ``monkeypatch.setattr(security, "API_KEY", ...)``.
"""

from __future__ import annotations

import hmac
import logging
import math
import os
import time
from collections import defaultdict, deque
from collections.abc import Callable

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

from nosilo_core.access import PolicyEngine, PolicySet
from nosilo_core.writeback import UNSIGNED_APPROVALS_ENV, unsigned_approvals_allowed
from webapp import principal, rutas_efectivas, rutas_publicas, sesion_navegador


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# ---- configuration (module-level so it stays monkeypatchable) -----------------
RATE_LIMIT = _int_env("LINCHPIN_RATE_LIMIT", 0)  # max requests per window; 0 disables
RATE_WINDOW = _int_env("LINCHPIN_RATE_WINDOW", 60)  # window length, seconds
#: La variable del contrato self-serve, y la que este deploy ya tiene como
#: secret. La legada gana si estan las dos: solo puede pasar en el deploy del
#: operador, y ahi la vieja es la configurada. Mismo criterio conservador que
#: KERN_DATA_DIR -- lo que produccion ya setea sigue mandando.
API_KEY_ENV_CONTRATO = "KERN_API_KEY"
API_KEY_ENV_LEGADO = "LINCHPIN_API_KEY"


def leer_api_key() -> str:
    """El valor de la key, mire donde mire. Vacio = sin gate."""
    for nombre in (API_KEY_ENV_LEGADO, API_KEY_ENV_CONTRATO):
        if nombre in os.environ:
            valor = os.environ[nombre].strip()
            if valor:
                return valor
    return ""


def estado_api_key() -> str:
    """``configurada`` | ``apagada_a_proposito`` | ``sin_configurar``.

    Los tres, no dos, porque la spec de empaquetado lo pide asi: *"la diferencia
    entre 'no configuraste' y 'configuraste vacio' es explicita"*. Un
    duenno-operador solo en su LAN que apaga la auth a proposito no tiene que
    recibir la misma alarma que alguien que se la olvido y expuso el puerto.
    """
    if leer_api_key():
        return "configurada"
    declarada = any(n in os.environ for n in (API_KEY_ENV_LEGADO, API_KEY_ENV_CONTRATO))
    return "apagada_a_proposito" if declarada else "sin_configurar"


API_KEY = leer_api_key()  # empty = no key: the gate stays closed unless API_ABIERTA_ENV opens it
#: The development switch that opens the app while no key is configured. Same idiom
#: as ``nosilo_core.writeback.UNSIGNED_APPROVALS_ENV``: ``1``/``true``/``yes`` open,
#: anything else (``0`` and ``false`` included) keeps it closed. Read at call time,
#: so a test flips it with ``monkeypatch.setenv``. Inert once a key is configured,
#: and ignored under ``LINCHPIN_ENV=production`` (:func:`api_abierta`).
API_ABIERTA_ENV = "LINCHPIN_ALLOW_OPEN_API"
#: What a protected route answers without a key configured. Names what is missing
#: and where, and nothing about the switch: that one is for the operator's log.
SIN_CLAVE_DETALLE = (
    f"no API key configured: this route requires {API_KEY_ENV_LEGADO} "
    f"(or {API_KEY_ENV_CONTRATO}) to be set on the server"
)
CLAVE_INVALIDA_DETALLE = "invalid or missing API key"
#: What the open development mode answers a request the browser marks as coming from
#: another site: a page the developer happens to visit must not drive the open app.
OTRO_SITIO_DETALLE = (
    "cross-site request refused: the app is open without an API key for local "
    "development and only answers its own pages"
)


def estado_de_la_negativa(negativa: str) -> int:
    """The status a refusal answers with: 403 for another site's request in the open mode -- it
    is not a missing credential but a request this mode will not take --, 401 for the rest.

    403 is also what the routes' own cross-site checks answer (``webapp/cockpit.py``, the
    approvals), so a caller sees the same refusal wherever it is caught first.
    """
    return 403 if negativa == OTRO_SITIO_DETALLE else 401


def interruptor_prendido() -> bool:
    """Whether :data:`API_ABIERTA_ENV` is written as on, whatever the environment."""
    return os.environ.get(API_ABIERTA_ENV, "").strip().lower() in ("1", "true", "yes")


def api_abierta() -> bool:
    """Whether the development switch opens the app while no key is configured.

    Never under ``LINCHPIN_ENV=production``: the switch is for development, and a stray
    copy of a development env file must not open a production deploy (security review
    of 2026-11-14). There it is ignored -- the app stays closed -- and both
    :func:`production_warnings` and the boot banner say so.
    """
    return ENV != "production" and interruptor_prendido()
CORS_ORIGINS = [o.strip() for o in os.environ.get("LINCHPIN_CORS_ORIGINS", "").split(",") if o.strip()]
ENV = os.environ.get("LINCHPIN_ENV", "development").strip().lower()  # "production" tightens checks
REQUIRE_SECURE = os.environ.get("LINCHPIN_REQUIRE_SECURE", "").strip().lower() in ("1", "true", "yes")
# Signs writeback Approvals (nosilo_core/writeback.py) so they can't be forged by
# constructing the dataclass directly. NOT the "empty disables" convention above:
# empty means every approval-gated write is refused (fail closed).
APPROVAL_SECRET = os.environ.get("LINCHPIN_APPROVAL_SECRET", "").strip()
# The development opt-in that lets apply() take unsigned approvals while no secret
# is set. Read through nosilo_core so what counts as "on" lives in one place.
ALLOW_UNSIGNED_APPROVALS = unsigned_approvals_allowed()


#: The deployment's access policy. ``None`` means ungoverned: every principal is
#: permitted every action and no field classification is applied, which is the
#: shipped default and what keeps this layer from changing existing behaviour.
#: Set at boot by a deployment that wants authorisation. Module-level so tests
#: (and a reload) can flip it, same convention as the gates above.
POLICY: PolicySet | None = None


def policy_engine() -> PolicyEngine:
    """The decision point, built from :data:`POLICY` at call time."""
    return PolicyEngine(POLICY)


def production_warnings() -> list[str]:
    """Misconfiguration warnings for a production deploy.

    Empty in development (or when production is fully secured). The app logs these
    loudly at startup and, when ``LINCHPIN_REQUIRE_SECURE`` is set, refuses to
    boot - so an unauthenticated public deploy fails *loud*, not silent.
    """
    if ENV != "production":
        return []
    out: list[str] = []
    if not API_KEY:
        out.append(
            "LINCHPIN_API_KEY is not set - the app is closed: every route outside "
            "webapp/rutas_publicas.py answers 401 (POST /api/jobs included)"
        )
    if not API_KEY and interruptor_prendido():
        out.append(
            f"{API_ABIERTA_ENV} is on - a development switch, IGNORED in production: it "
            "does not open the app here"
        )
    if POLICY is None:
        out.append(
            "webapp.security.POLICY is not set - no access policy is configured, so every "
            "principal is permitted every action and no field classification is applied"
        )
    if principal.TRUSTED_IDENTITY_HEADERS:
        # Reading identity from client-settable headers is a complete
        # authentication bypass unless a reverse proxy strips the client's own
        # copy first. That requirement lives outside this codebase, so the most
        # this can do is refuse to let it be forgotten.
        out.append(
            "LINCHPIN_TRUSTED_IDENTITY_HEADERS is on - X-Auth-Subject is taken at face value. "
            "This is safe ONLY behind a proxy that terminates auth and strips client-supplied "
            "X-Auth-* headers; without one, any caller can claim any identity"
        )
        if not API_KEY:
            out.append(
                "LINCHPIN_TRUSTED_IDENTITY_HEADERS is on with no LINCHPIN_API_KEY - there is "
                "nothing at all stopping a caller from asserting its own identity"
            )
    if RATE_LIMIT <= 0:
        out.append("LINCHPIN_RATE_LIMIT is 0 - POST /api/jobs is not rate limited")
    if not APPROVAL_SECRET:
        out.append(
            "LINCHPIN_APPROVAL_SECRET is not set - nosilo_core.writeback refuses every "
            "approval-gated write (Odoo, Shopify, Excel, autonomy promotions) until it is"
        )
    if ALLOW_UNSIGNED_APPROVALS:
        out.append(
            f"{UNSIGNED_APPROVALS_ENV} is on - a development and test switch: while "
            "LINCHPIN_APPROVAL_SECRET is unset, any code with access to "
            "nosilo_core.writeback can sign an approval by hand and apply() takes it"
        )
    return out


def banner_de_arranque() -> list[str]:
    """Lo que se dice al arrancar sin clave: si la app quedo CERRADA o la abrio el interruptor.

    Precondicion 4 de la spec de empaquetado: *arranque sin API key = banner
    explicito, no silencio ni crash*. Desde el 2026-11-14 ("cerrar por defecto") sin
    clave la app arranca CERRADA -- contestan solo las rutas de
    ``webapp/rutas_publicas.py`` --, asi que el banner ya no avisa que todo esta
    abierto: dice que se cierra y como se configura la clave, o que el interruptor de
    desarrollo (:data:`API_ABIERTA_ENV`) la abrio.

    Por que no alcanzaba `production_warnings()`: esa lista arranca con
    ``if ENV != "production": return []``, y un cliente que corre `docker run`
    no setea `LINCHPIN_ENV`. O sea que el unico aviso que existia estaba apagado
    justo en el caso que importa. Medido antes de esto, importando `webapp.app`
    con el entorno limpio: cero lineas de log sobre seguridad.

    Este banner NO mira `ENV`, y no reemplaza a `production_warnings()` -- que
    sigue igual porque `LINCHPIN_REQUIRE_SECURE` se niega a bootear cuando esa
    lista trae algo, y volverla no vacia en development habria roto el arranque
    de cualquiera que la tuviera puesta.

    Devuelve [] cuando hay key (ahi el interruptor es inerte). Nunca levanta: la
    spec pide banner, no crash.
    """
    estado = estado_api_key()
    if estado == "configurada":
        return []

    if api_abierta():
        return [
            "=" * 72,
            f"Kern arranca ABIERTA y sin clave: {API_ABIERTA_ENV} abre todas las rutas.",
            "",
            "POST /api/jobs corre trabajos contra tus datos y GET /jobs-output/* sirve "
            "los entregables a cualquiera que alcance este puerto. Es un interruptor de "
            "desarrollo: en un deploy, configura la clave y sacalo.",
            "=" * 72,
        ]

    vacia = []
    if estado == "apagada_a_proposito":
        vacia = [
            f"{API_KEY_ENV_CONTRATO} esta declarada vacia. Hasta el 2026-11-14 eso dejaba "
            "la app abierta a proposito; ahora la deja cerrada, como cualquier falta de clave.",
            "",
        ]
    if interruptor_prendido():
        vacia += [
            f"{API_ABIERTA_ENV} esta prendido, pero con LINCHPIN_ENV=production se ignora: "
            "es un interruptor de desarrollo.",
            "",
        ]
    return [
        "=" * 72,
        "Kern arranca CERRADA: no hay API key configurada.",
        "",
        *vacia,
        "Contestan solo las rutas publicas (webapp/rutas_publicas.py: la salud, el sitio, "
        "el embudo de /demo). Todas las demas -- POST /api/jobs y GET /jobs-output/* "
        "incluidos -- contestan 401 hasta que configures la clave:",
        f"    docker run -p 8000:8000 -e {API_KEY_ENV_CONTRATO}=<una-clave-larga> ...",
        "",
        f"Para desarrollo local, {API_ABIERTA_ENV}=1 abre la app sin clave.",
        "=" * 72,
    ]


def emitir_banner_de_arranque() -> None:
    """Manda el banner al log, en WARNING. Lo llama `webapp/app.py` al importar.

    WARNING en todos los estados sin clave, tambien con la variable declarada vacia,
    que hasta el 2026-11-14 bajaba a INFO porque era una decision: ahora esa decision
    deja la app cerrada, y quien la tomo se tiene que enterar. Ademas es lo unico que
    se ve -- el criterio de `emitir_aviso_de_escrituras`: este logger cae en el
    handler de ultimo recurso de Python, que imprime de WARNING para arriba.
    """
    log = logging.getLogger("linchpin.security")
    for linea in banner_de_arranque():
        log.warning("%s", linea)


def aviso_de_escrituras() -> list[str]:
    """Lo que se dice al arrancar sobre las escrituras que necesitan aprobacion.

    ``nosilo_core.writeback.apply()`` falla cerrado: sin ``LINCHPIN_APPROVAL_SECRET``
    rechaza toda escritura que necesita aprobacion, porque una aprobacion firmada con
    clave vacia la puede reproducir cualquiera. La app igual arranca y sirve
    lecturas; esto dice por que la primera aprobacion va a rebotar, antes de que
    rebote.

    Canal aparte del banner de la API key, a proposito: la precondicion 4 de la spec
    de empaquetado es sobre la key, y `banner_de_arranque()` no cambia. Devuelve []
    con secreto (ahi el opt-in de desarrollo es inerte). Nunca levanta.
    """
    if APPROVAL_SECRET:
        return []
    if ALLOW_UNSIGNED_APPROVALS:
        return [
            f"{UNSIGNED_APPROVALS_ENV} esta activo y no hay LINCHPIN_APPROVAL_SECRET: las "
            "aprobaciones no se firman, y cualquier codigo con acceso a "
            "nosilo_core.writeback puede fabricar una. Solo para desarrollo y tests.",
        ]
    return [
        "Sin LINCHPIN_APPROVAL_SECRET: Kern lee y calcula, pero rechaza toda escritura "
        "que necesita aprobacion (Odoo, Shopify, Excel, promociones de autonomia) hasta "
        "que la configures.",
    ]


def emitir_aviso_de_escrituras() -> None:
    """Manda el aviso al log, en WARNING. Lo llama `webapp/app.py` al importar.

    WARNING en los dos estados, tambien en el seguro, por el criterio de
    `emitir_banner_de_arranque`: un secreto que falta es un olvido posible, y quien
    quiere escribir se tiene que enterar aca y no en el primer rechazo. Ademas es lo
    unico que se ve: `observability.configure_logging()` solo configura
    `linchpin.access`, asi que este logger cae en el handler de ultimo recurso de
    Python, que imprime de WARNING para arriba. Medido arrancando la app con
    LINCHPIN_LOG_LEVEL=INFO: una linea INFO aca no sale.
    """
    log = logging.getLogger("linchpin.security")
    for linea in aviso_de_escrituras():
        log.warning("%s", linea)


# ---- rate-limiter state -------------------------------------------------------
_BUCKETS: dict[str, deque[float]] = defaultdict(deque)
CLOCK: Callable[[], float] = time.monotonic


def reset_rate_limit() -> None:
    """Drop all rate-limiter state (used by tests for isolation)."""
    _BUCKETS.clear()


def _client_key(request: Request) -> str:
    return request.client.host if request.client else "anon"


def check_rate_limit(
    request: Request, *, key: str | None = None, now: float | None = None
) -> None:
    """Evaluate sliding-window rate limit at ``now`` (defaults to ``CLOCK()``)."""
    limit = RATE_LIMIT
    if limit <= 0:  # feature off
        return
    window = RATE_WINDOW
    moment = CLOCK() if now is None else now
    bucket = _BUCKETS[key if key is not None else _client_key(request)]
    cutoff = moment - window
    while bucket and bucket[0] <= cutoff:
        bucket.popleft()
    if len(bucket) >= limit:
        retry_after = max(1, math.ceil(bucket[0] + window - moment))
        raise HTTPException(
            status_code=429,
            detail="rate limit exceeded",
            headers={"Retry-After": str(retry_after), "X-Kern-Reason-Code": "rate_limit"},
        )
    bucket.append(moment)


def rate_limit(request: Request, *, key: str | None = None) -> None:
    """FastAPI dependency: 429 once a client exceeds RATE_LIMIT within RATE_WINDOW.

    ``key`` overrides the default per-IP bucket (``_client_key(request)``) - pass
    a caller identity (e.g. an authenticated MCP client's name) to give that
    caller its own quota instead of sharing one bucket with every other request
    from the same source IP.
    """
    check_rate_limit(request, key=key)


def negativa_de_clave(request: Request) -> str | None:
    """Why this request may not reach a protected route, or ``None`` when it may.

    With a key configured, ``X-API-Key`` must match it. Without one, the route is
    closed unless the development switch (:data:`API_ABIERTA_ENV`) opens it -- and,
    open, it still refuses what the browser marks ``Sec-Fetch-Site: cross-site``: a
    plain form POST from any page the developer visits needs no preflight, and binding
    to 127.0.0.1 does not stop it (security review of 2026-11-14). The
    comparison is on bytes: ``hmac.compare_digest`` refuses a ``str`` with non-ASCII
    characters, and a header is caller-typed, so comparing strings turned a header
    with a non-ASCII value into a 500 instead of a 401.
    """
    expected = API_KEY
    if not expected:
        if not api_abierta():
            return SIN_CLAVE_DETALLE
        if request.headers.get("sec-fetch-site", "").strip().lower() == "cross-site":
            return OTRO_SITIO_DETALLE
        return None
    provided = request.headers.get("x-api-key", "")
    if hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        return None
    return CLAVE_INVALIDA_DETALLE


def require_api_key(request: Request) -> None:
    """FastAPI dependency: 401 unless the request may reach a protected route.

    Closed without a key since 2026-11-14 (:func:`negativa_de_clave`): until then a
    missing key made this a no-op. :func:`portero_middleware` already applies the
    same rule to every route outside ``webapp/rutas_publicas.py``; the dependency
    stays on the routes that had it so each one still says, where it is declared,
    that it needs the key -- and so a route mounted on another app keeps it.
    """
    negativa = negativa_de_clave(request)
    if negativa is not None:
        raise HTTPException(status_code=estado_de_la_negativa(negativa), detail=negativa)


async def principal_middleware(request: Request, call_next):
    """Attach the caller's identity and starting authority to every request.

    Runs for every route, including the ones with no auth dependency, because
    "who was this" is as useful on an anonymous request as on an authenticated
    one - an audit entry that only exists for authenticated calls cannot answer
    what an unauthenticated caller did.

    Attaches, never enforces. Authorisation is the policy engine's job at the
    point of access; a middleware that returned 403 here would have to guess the
    action and resource from the URL, which is exactly the kind of guess that
    goes wrong quietly. Handlers read ``request.state.principal``.

    Cannot fail the request: identity derivation is wrapped so a malformed header
    degrades to anonymous rather than turning into a 500.
    """
    try:
        who = principal.principal_from_request(request, api_key=API_KEY)
    except Exception:  # pragma: no cover - defensive; derivation is already total
        who = principal.anonymous()
    request.state.principal = who
    request.state.capability = principal.capability_for(who)
    return await call_next(request)


def request_principal(request: Request):
    """The principal attached by :func:`principal_middleware`.

    Falls back to anonymous rather than raising, so a handler exercised without
    the middleware (a unit test, a sub-application) behaves like an
    unauthenticated call instead of blowing up.
    """
    return getattr(request.state, "principal", None) or principal.anonymous()


def request_capability(request: Request):
    """The starting authority attached by :func:`principal_middleware`."""
    existing = getattr(request.state, "capability", None)
    return existing if existing is not None else principal.capability_for(request_principal(request))


def ruta_de_destino(request: Request):
    """The route the app's router will dispatch this request to, or ``None``.

    The router's own rule, so the doorkeeper never judges a different route than
    the one that answers: the first FULL match wins, and otherwise the first PARTIAL
    one (right path, wrong method: the router answers 405 there). Mounts included --
    a ``Mount`` matches its whole prefix. A router added with ``include_router``
    counts by the route inside it, with its full template: since FastAPI 0.137 the
    router list holds one path-less wrapper per inclusion, and judging the wrapper
    answered 401 on public routes (``webapp/rutas_efectivas.py``).
    """
    return rutas_efectivas.ruta_de_destino(request.app.router.routes, request.scope)


def ruta_publica(ruta) -> bool:
    """Whether a registered route answers without the operator's key."""
    plantilla = getattr(ruta, "path", None)
    return plantilla in rutas_publicas.PUBLICAS or plantilla in rutas_publicas.AUTENTICACION_PROPIA


async def portero_middleware(request: Request, call_next):
    """The doorkeeper: every route outside ``webapp/rutas_publicas.py`` requires the key.

    The user's decision of 2026-11-14 ("Cerrar por defecto"). Until then each route
    opted into the key with ``Depends(require_api_key)`` -- a no-op without a key --
    and a route nobody remembered was open: P-15, P-16 and P-29 were three of them.
    Now the default is the other way round: what is public is a list with a reason
    per route, and a route that is not on it is protected wherever it comes from (a
    router, a ``StaticFiles`` mount, a sub-app). ``tests/test_app_cerrada_por_defecto.py``
    walks ``app.routes`` and turns red when one is neither.

    A path that reaches no route passes through to the router's 404 (or its
    trailing-slash redirect, which is judged again when it is followed). Subsumes
    the old ``jobs_output_auth_middleware``: ``/jobs-output`` is a mount off the list.

    Registered between ``principal_middleware`` (inside) and
    ``security_headers_middleware`` (outside), so a 401 from here still carries the
    hardening headers and no handler -- nor identity derivation -- runs for it.

    A browser has one more way in (P-30, ``webapp/sesion_navegador.py``): the session
    cookie that ``/entrar`` leaves opens READS of the operator's pages, and nothing else.
    A browser navigation to one of them without that cookie is sent to the form instead
    of a bare 401 -- only when a key is configured, since without one nobody can enter.
    """
    ruta = ruta_de_destino(request)
    if ruta is None or ruta_publica(ruta):
        return await call_next(request)
    negativa = negativa_de_clave(request)
    if negativa is None or sesion_navegador.abre(request, ruta, API_KEY):
        return await call_next(request)
    if sesion_navegador.lleva_a_entrar(request, ruta, API_KEY):
        return RedirectResponse(sesion_navegador.url_de_entrada(request), status_code=303)
    return JSONResponse({"detail": negativa}, status_code=estado_de_la_negativa(negativa))


# ---- security headers + path-aware CSP ----------------------------------------
_BASE_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)
def csp_for_path(path: str) -> str:
    return _BASE_CSP


async def security_headers_middleware(request: Request, call_next):
    """Attach hardening headers to every response (idempotent via setdefault)."""
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault("Content-Security-Policy", csp_for_path(request.url.path))
    return response
