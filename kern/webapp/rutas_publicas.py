"""Which routes answer without the operator's API key, and why. Every other route requires it.

The user's decision on 2026-11-14 ("Cerrar por defecto"), plan
``specs/003-frontera-determinista/plan.md``. Until then the app was open by design when no
key was configured (``webapp/security.py::require_api_key`` was a no-op), and every new route
was born open: P-15, P-16 and P-29 closed, one at a time, routes nobody had given a key
dependency. Now there is one doorkeeper (``webapp/security.py::portero_middleware``) and what
is public is this list: a route that is not here -- wherever it comes from, a router or a
mount -- requires the key.

What makes a route public: it neither reads the operator's data nor writes on the server
(except the /demo funnel, which stores leads on purpose), and it is part of the public site --
the /demo funnel, the content (blog, packages, landing pages), health, static assets -- or an
interface or a calculator without data: what it does goes through routes that do require the
key, or works on what the visitor sends. A route that reads the operator's data is never here,
even when a public page links to it.

``AUTENTICACION_PROPIA``: routes that do not use the operator's key because they carry their
own. ``tests/test_app_cerrada_por_defecto.py`` walks ``app.routes`` and turns red when a route
is in neither list and does not answer 401 without a key, or when an entry here no longer
matches a route.

Keys are route templates exactly as the app registers them (``route.path``); a mount is its
prefix. A route inside a router added with ``include_router`` is listed by its full template,
prefix included: that is how the doorkeeper sees it on any FastAPI, also since 0.137, where the
router list holds a single path-less wrapper per inclusion (``webapp/rutas_efectivas.py``).
"""

from __future__ import annotations

from types import MappingProxyType

_EMBUDO = "the /demo funnel: the public lead magnet"
_CONTENIDO = "public site content"
_SIN_DATOS = "an interface without data: everything it does goes through routes that require the key"
_CALCULADORA = "a calculator over what the visitor sends: reads no operator data, writes nothing"

PUBLICAS: MappingProxyType[str, str] = MappingProxyType({
    # -- health and assets
    "/api/health": "health check: the deploy's orchestrator probes it without the key",
    # -- the operator's browser sign-in (P-30, webapp/sesion_navegador.py)
    "/entrar": (
        "the browser sign-in form: a POST that compares the key in constant time, refuses other "
        "sites and limits attempts; it reads no data, and its session opens only reads"
    ),
    "/salir": "drops this browser's session cookie; reads no data",
    "/static": "CSS, JS and images of the public pages",
    # -- the public site (in the sitemap, or linked from it)
    "/": f"{_CONTENIDO} (sitemap): the sample dashboard over data/sample_demand_portfolio.csv",
    "/how-it-works": f"{_CONTENIDO} (sitemap): numbers curated at write time, nothing per request",
    "/blog": f"{_CONTENIDO} (sitemap)",
    "/blog/en": f"{_CONTENIDO} (sitemap)",
    "/blog/{slug}": f"{_CONTENIDO} (sitemap)",
    "/blog/{slug}.md": f"{_CONTENIDO}: the raw article for AI crawlers (robots.txt allows it)",
    "/robots.txt": "crawler instructions",
    "/sitemap.xml": "the sitemap itself",
    "/llms.txt": "machine index of the public site",
    "/llms.es.txt": "machine index of the public site, Spanish",
    "/paquetes": f"{_CONTENIDO}: the package sales grid",
    "/paquetes/{slug}": f"{_CONTENIDO}: one package's one-pager",
    "/paquetes-docs": f"{_CONTENIDO}: the package documents /paquetes/{{slug}} renders",
    "/stocky-alternative": f"{_CONTENIDO}: a landing page",
    "/one-plan": f"{_CONTENIDO}: a landing page",
    "/api/pricing-quote": "the price of a package for the revenue the visitor declares",
    # -- the /demo funnel
    "/demo": _EMBUDO,
    "/demo/en": _EMBUDO,
    "/api/verticals": f"{_EMBUDO}: the industries it can serve, no data",
    "/api/demo-data": f"{_EMBUDO}: rows of the bundled data/sample_demand.csv",
    "/api/leads": f"{_EMBUDO}: the email gate; storing the lead is the point",
    "/api/demo-scan": f"{_EMBUDO}: over the visitor's own upload",
    "/api/demo-lead-time": f"{_EMBUDO}: over the visitor's own upload",
    "/api/demo-disruption": f"{_EMBUDO}: over the visitor's own upload",
    "/api/demo-gap-value": f"{_EMBUDO}: over the visitor's own upload",
    "/api/demo-price-scan": f"{_EMBUDO}: an isolated ledger per scan, removed after",
    "/api/demo/inspect-file": f"{_EMBUDO}: Nivel 0 upload inspection and column-mapping proposal",
    "/api/demo/confirm-mapping": f"{_EMBUDO}: applies user-confirmed mapping and cleans staged file",
    "/api/demo/chat": f"{_EMBUDO}: bounded Claude Q&A over summarized session JSON only",
    "/demo-output/{token}/{name}": f"{_EMBUDO}: the visitor's own workbook, behind its token",
    "/corrida-nivel-0": f"{_EMBUDO}: self-serve pay-per-run Level-0 audit landing and preview console",
    "/api/corrida-nivel-0/preview": f"{_EMBUDO}: deterministic Level-0 run over visitor CSVs or sample, locked behind payment",
    "/api/corrida-nivel-0/{run_id}": f"{_EMBUDO}: status and checkout resolution for one visitor's run_id",
    "/api/corrida-nivel-0/{run_id}/download/{artifact}": f"{_EMBUDO}: fail-closed artifact download gated on paid_unlocked state (402 until paid)",
    "/api/portfolio": (
        "the sample dashboard of /: it serves data/sample_demand_portfolio.csv. When "
        "LINCHPIN_PORTFOLIO_DATA_FILE points at another file -- the operator's data -- the "
        "route itself requires the key"
    ),
    # -- interfaces without data
    "/console": f"{_SIN_DATOS} (POST /api/jobs)",
    "/cockpit": f"{_SIN_DATOS} (/api/cockpit/*)",
    "/pricing": "a dashboard tab that renders an empty state: no price run is stored yet",
    # -- calculators
    "/decisiones": f"{_SIN_DATOS} (/api/decide/*, calculators)",
    "/api/decide/capacidad": _CALCULADORA,
    "/api/decide/negociacion": _CALCULADORA,
    "/api/decide/proveedor": _CALCULADORA,
    "/api/decide/inventario": _CALCULADORA,
    "/api/decide/compra": _CALCULADORA,
    "/api/decide/liquidar": _CALCULADORA,
    "/api/decide/campana": _CALCULADORA,
    "/api/decide/promo-tronco": _CALCULADORA,
    "/api/decide/descuento-cruzado": _CALCULADORA,
    "/iso": "the public ISO evidence page",
    "/api/iso": "the committed public ISO pack",
    "/api/iso/orden": _CALCULADORA,
    "/api/detectar": f"{_CALCULADORA} (applicability over the visitor's plant profile)",
    "/warehouse": f"{_CALCULADORA} (a parametric layout)",
    "/api/warehouse": f"{_CALCULADORA} (a parametric layout)",
})

AUTENTICACION_PROPIA: MappingProxyType[str, str] = MappingProxyType({
    "/webhooks/stripe": (
        "signed by Stripe (STRIPE_WEBHOOK_SECRET): Stripe cannot send the operator's key"
    ),
    "/mcp": (
        "a key per paying client (webapp/mcp_auth.py), sold apart from the operator's; an "
        "empty key is refused there, so it has no open mode"
    ),
})
