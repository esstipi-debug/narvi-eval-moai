"""FastAPI backend for the Inventory Planner — a thin layer over the engine.

All numbers come from src/ (forecasting, policies, constraints). The frontend is
a single static page; this app exposes the portfolio computation and serves it.

Run:
    py -m uvicorn webapp.app:app --reload      # from the repo root
    # then open http://localhost:8000
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

# Make `src` importable no matter where uvicorn is launched from.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import pandas as pd  # noqa: E402
from fastapi import Body, Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile  # noqa: E402
from fastapi.encoders import jsonable_encoder  # noqa: E402
from fastapi.exceptions import RequestValidationError  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import (  # noqa: E402
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles  # noqa: E402

from jobs import abc_xyz_job, excess_obsolete_job  # noqa: E402
from jobs.intake import load_table  # noqa: E402
from jobs.notify import notify  # noqa: E402
from jobs.price_monitor import accept_observation  # noqa: E402
from jobs.scheduled_jobs import PRODUCTION_JOB_IDS, production_registry  # noqa: E402
from nosilo_core.access import PRINCIPAL_HUMAN, Principal  # noqa: E402
from nosilo_core.writeback import (  # noqa: E402
    ApprovalSecretNotConfigured,
    WritebackRefused,
    unsigned_approvals_allowed,
)
from scm_agent import Orchestrator, metrics  # noqa: E402
from scm_agent.autonomy import DEFAULT_PATH as AUTONOMY_DEFAULT_PATH  # noqa: E402
from scm_agent.autonomy import (  # noqa: E402
    STATUS_APPLYING,
    STATUS_AUTO_EXECUTED,
    STATUS_PENDING,
    AutonomyLedger,
    AutonomyRecord,
    acknowledge_pending,
    approve_pending_writeback,
    open_pending_writeback,
    reject_pending,
)
from scm_agent.autonomy_promotion import (  # noqa: E402
    PromotionLedger,
    PromotionRecord,
    approve_promotion,
    reject_promotion,
)
from scm_agent.event_intent import DEFAULT_ROUTING_PATH as EVENT_ROUTING_DEFAULT_PATH  # noqa: E402
from scm_agent.events import DEFAULT_PATH as EVENTS_DEFAULT_PATH  # noqa: E402
from scm_agent.events import Event, EventLedger  # noqa: E402
from scm_agent.monitors import EVENT_COMPETITOR_PRICE_MOVE, run_all_monitors  # noqa: E402
from src import net_guard  # noqa: E402
from src.connectors import odoo_connect, shopify_connect  # noqa: E402
from src.constraints import InventoryItem, allocate_under_budget  # noqa: E402
from src.data_paths import resolve_state_path  # noqa: E402
from src.forecasting import ForecastResult, forecast_demand  # noqa: E402
from src.mcp_keys import McpKeyStore  # noqa: E402
from src.policies import continuous_review_sq, periodic_review_rs  # noqa: E402
from src.pricing_intel.acquire.watcher import ChangeDetectionWebhookError, parse_changedetection_webhook  # noqa: E402
from src.pricing_intel.ledger import DEFAULT_BASE_PATH as PRICE_LEDGER_DEFAULT_PATH  # noqa: E402
from src.pricing_intel.ledger import PriceLedger  # noqa: E402
from src.pricing_intel.match.sku_map import DEFAULT_BASE_PATH as SKU_MAP_DEFAULT_PATH  # noqa: E402
from src.pricing_intel.match.sku_map import SkuMap  # noqa: E402
from src.sources import CsvDemandSource  # noqa: E402
from src.state.store import DEFAULT_BASE_PATH as STATE_STORE_DEFAULT_PATH  # noqa: E402
from src.state.store import StateStore  # noqa: E402
from warehouse.generator import generate_layout  # noqa: E402
from warehouse.html_export import to_html  # noqa: E402
from warehouse.qa import validate as validate_layout  # noqa: E402
from webapp import (  # noqa: E402
    access_policy,
    demo_disruption,
    demo_gap_value,
    demo_gap_workbook,
    demo_lead_time_scan,
    demo_price_scan,
    demo_scan,
    demo_stock_workbook,
    demo_verticals,
    demo_workbook,
    observability,
    security,
)
from webapp import principal as principal_identity  # noqa: E402
from webapp.blog_loader import post_by_slug, posts_for_lang  # noqa: E402
from webapp.blog_page import render_blog_article_html, render_blog_index_html  # noqa: E402
from webapp.blog_seo import build_llms_txt, build_robots_txt, build_sitemap_xml  # noqa: E402
from webapp.cockpit import router as cockpit_router  # noqa: E402
from webapp.corrida_nivel0 import (  # noqa: E402
    RUN_ID_PREFIX as CORRIDA_N0_PREFIX,
)
from webapp.corrida_nivel0 import (  # noqa: E402
    _get_corrida_store,
)
from webapp.corrida_nivel0 import (  # noqa: E402
    router as corrida_nivel0_router,
)
from webapp.decisions import router as decisions_router  # noqa: E402
from webapp.demo_advisor import router as demo_advisor_router  # noqa: E402
from webapp.how_it_works_page import render_how_it_works_html  # noqa: E402
from webapp.iso import router as iso_router  # noqa: E402
from webapp.mcp_auth import McpKeyAuthMiddleware  # noqa: E402
from webapp.mcp_server import build_mcp_server, strip_filesystem_params  # noqa: E402
from webapp.offers import OFFERS, get_offer  # noqa: E402
from webapp.one_plan_page import render_one_plan_html  # noqa: E402
from webapp.operator_profile import get_operator_profile  # noqa: E402
from webapp.paquetes_page import render_index_html, render_offer_html  # noqa: E402
from webapp.pricing_page import render_pricing_html  # noqa: E402
from webapp.pricing_quote import router as pricing_quote_router  # noqa: E402
from webapp.sesion_navegador import router as sesion_navegador_router  # noqa: E402
from webapp.stocky_alternative_page import render_stocky_alternative_html  # noqa: E402
from webapp.stripe_webhook import (  # noqa: E402
    OUTCOME_MISSING_BUYER_IDENTITY,
    classify_stripe_event,
)
from webapp.stripe_webhook import SignatureError as StripeSignatureError  # noqa: E402
from webapp.stripe_webhook import verify_signature as verify_stripe_signature  # noqa: E402
from webapp.tower_page import T1_DISPLAY_LIMIT, render_tower_html  # noqa: E402
from webapp.vistas import router as vistas_router  # noqa: E402

DATA_FILE = Path(
    os.environ.get("LINCHPIN_PORTFOLIO_DATA_FILE", "").strip()
    or (_REPO_ROOT / "data" / "sample_demand_portfolio.csv")
)
SAMPLE_STOCK_FILE = _REPO_ROOT / "data" / "sample_stock_snapshot.csv"
SAMPLE_RECEIPTS_FILE = _REPO_ROOT / "data" / "sample_receipts.csv"
# El par que cruza: mismos SKU en los dos archivos, que es lo que la valorizacion
# necesita y lo que sample_receipts.csv (por si solo, para /api/demo-lead-time) no da.
SAMPLE_RECEIPTS_PORTFOLIO_FILE = _REPO_ROOT / "data" / "sample_receipts_portfolio.csv"
SAMPLE_DEMAND_PORTFOLIO_FILE = _REPO_ROOT / "data" / "sample_demand_portfolio.csv"
# Lead mini-reports + follow-up drafts (operator-facing; gitignored). On a cloud
# deploy point this at the persistent volume (e.g. /data/leads) or it is ephemeral.
LEAD_REPORTS_DIR = Path(resolve_state_path("lead_reports"))
STATIC_DIR = Path(__file__).resolve().parent / "static"
OPERATOR_DOCS_DIR = _REPO_ROOT / "documentation" / "operator"
PAQUETES_DOCS_DIR = _REPO_ROOT / "documentation" / "paquetes"
JOBS_OUTPUT_DIR = _REPO_ROOT / "webapp" / "_jobs_output"
JOBS_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
# Captured demo leads (PII; gitignored). Same env-var-override pattern as
# LEAD_REPORTS_DIR above, and for the same reason: the default sits on the
# Machine's EPHEMERAL root filesystem, so on a cloud deploy it is wiped every
# single time. That is the exact failure fly.toml's [env] block already
# documents fixing for events, autonomy, state and the pricing ledger -- this
# was the one durable store left with no way to point it at the volume.
LEADS_DIR = Path(resolve_state_path("leads"))
LEADS_DIR.mkdir(parents=True, exist_ok=True)
LEADS_FILE = LEADS_DIR / "leads.jsonl"  # one JSON object per captured demo lead (PII; gitignored)
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # cap /api/jobs uploads at 25 MB
JOBS_TTL_SECONDS = 3600  # per-job output dirs older than this are swept on the next request

# SIBLING of JOBS_OUTPUT_DIR, deliberately not a child: _prune_old_jobs() rmtree's
# every child dir older than the TTL, so a child here would be swept wholesale.
# Separate subtree also keeps it outside the /jobs-output API-key gate, which is
# what lets an anonymous /demo visitor fetch their own workbook.
DEMO_OUTPUT_DIR = _REPO_ROOT / "webapp" / "_demo_output"
DEMO_TTL_SECONDS = 3600
#: Lo unico que este arbol sirve. Cualquier otro nombre es un 404, para que la ruta
#: no se convierta en un lector de archivos arbitrario.
DEMO_DOWNLOADS = {"plazo_real.xlsx", "escaneo_stock.xlsx", "brecha_en_plata.xlsx"}
XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PERIODS_PER_YEAR = 52.0
MAX_LEAD_PERIODS = 52.0

_ORCHESTRATOR: Orchestrator | None = None
_MCP_KEY_STORE: McpKeyStore | None = None
MCP_KEYS_PATH = resolve_state_path("mcp_keys")
# Both already honor their own LINCHPIN_EVENTS_PATH/LINCHPIN_AUTONOMY_PATH env
# vars via scm_agent.events.DEFAULT_PATH / scm_agent.autonomy.DEFAULT_PATH -
# referenced here (not re-read from os.environ) so there is one source of
# truth. Named as module attributes (not inlined at each ledger-constructing
# call site) so tests can monkeypatch them the same way MCP_KEYS_PATH already
# is - a bare EventLedger()/AutonomyLedger() call binds its default `path`
# argument once at import time, which a test's monkeypatch.setenv(...) run
# AFTER that import can never retroactively change.
EVENTS_LEDGER_PATH = EVENTS_DEFAULT_PATH
AUTONOMY_LEDGER_PATH = AUTONOMY_DEFAULT_PATH
#: Conectores de escritura que la web usa para aplicar un pendiente firmado, por
#: ``Changeset.target`` (``register_writeback_store``). Vacio por defecto: registrar
#: Odoo, Excel u otro es parte del despliegue, como federar la identidad. Sin conector
#: para un target, firmar ese pendiente es un 503 que lo dice -- nunca se arma un
#: conector a partir de un dato guardado en la cola, porque eso dejaria que un valor
#: persistido elija que sistema abre Kern.
WRITEBACK_STORES: dict[str, object] = {}
# Same monkeypatch-friendly convention, for the one real file
# api_approve_promotion() mutates (Linchpin 3.0 PR-9) -- config/event_routing.yaml.
EVENT_ROUTING_PATH = EVENT_ROUTING_DEFAULT_PATH
# Same monkeypatch-friendly convention, for POST /api/watch (Linchpin 3.0
# PR-15) -- the PRODUCTION price ledger + sku_map, not demo_price_scan.py's
# own per-request isolated ledger (a real watcher webhook's observations are
# real continuous-monitoring data, meant to persist).
PRICE_LEDGER_PATH = PRICE_LEDGER_DEFAULT_PATH
SKU_MAP_PATH = SKU_MAP_DEFAULT_PATH
# Same monkeypatch-friendly convention, for POST /api/jobs/run-scheduled's
# run_all_monitors() call -- the PRODUCTION src.state store (src/state/store.py's
# own default_store() singleton would work too, but a fresh-per-call instance
# here matches this file's own EventLedger/PriceLedger/SkuMap convention, and
# is what makes this path monkeypatchable in tests).
STATE_STORE_PATH = STATE_STORE_DEFAULT_PATH


def _get_orchestrator() -> Orchestrator:
    global _ORCHESTRATOR
    if _ORCHESTRATOR is None:
        # Client profiles are DISABLED on this surface by default: /api/jobs and the
        # MCP mount are multi-tenant, and `client` here is a caller-typed display
        # label, not an authenticated identity — honoring it for profile lookup would
        # let any caller pull another client's real cost parameters by naming them.
        # A local single-operator deployment can opt in via LINCHPIN_CLIENTS_ROOT.
        clients_root = os.environ.get("LINCHPIN_CLIENTS_ROOT", "").strip() or None
        _ORCHESTRATOR = Orchestrator(clients_root=clients_root)
    return _ORCHESTRATOR


def _get_mcp_key_store() -> McpKeyStore:
    """Lazy singleton, same pattern as _get_orchestrator(). Looked up fresh by
    McpKeyAuthMiddleware on every request (not baked in at mount time), so tests
    can monkeypatch this function to swap in an in-memory store."""
    global _MCP_KEY_STORE
    if _MCP_KEY_STORE is None:
        _MCP_KEY_STORE = McpKeyStore(MCP_KEYS_PATH)
    return _MCP_KEY_STORE


def _get_event_ledger() -> EventLedger:
    """A FRESH connection per call, unlike _get_mcp_key_store()'s cached
    singleton: sqlite3 connections default to check_same_thread=True and
    EventLedger/AutonomyLedger were not built with McpKeyStore's
    check_same_thread=False + Lock pairing, so a request-scoped open/close
    (matching jobs/digest_job.py's own_ledger convention) is the safe
    lifecycle here, not a persisted cross-request object. Still indirected
    through this function (reading EVENTS_LEDGER_PATH, not a bare
    EventLedger()) so tests can monkeypatch either the path or this function
    itself, matching _get_mcp_key_store()'s "swap via monkeypatch" precedent."""
    return EventLedger(EVENTS_LEDGER_PATH)


def _get_autonomy_ledger() -> AutonomyLedger:
    """See _get_event_ledger()'s docstring -- same fresh-connection-per-call
    reasoning applies here."""
    return AutonomyLedger(AUTONOMY_LEDGER_PATH)


def _get_price_ledger() -> PriceLedger:
    """A FRESH connection per call -- see ``_get_event_ledger()``'s docstring
    for why (sqlite3's ``check_same_thread=True`` default)."""
    return PriceLedger(PRICE_LEDGER_PATH)


def _get_sku_map() -> SkuMap:
    """See ``_get_event_ledger()``'s docstring -- same fresh-connection-per-call
    reasoning applies here."""
    return SkuMap(SKU_MAP_PATH)


def _get_state_store() -> StateStore:
    """See ``_get_event_ledger()``'s docstring -- same fresh-connection-per-call
    reasoning applies here. Used only by POST /api/jobs/run-scheduled's
    ``run_all_monitors()`` call: the Control Tower's inventory monitors
    (rop_breach, stockout_projected, ...) read whatever ``src.state`` domains
    happen to be populated -- an empty store (nothing written yet) makes them
    silently contribute zero events, same as everywhere else in this
    codebase (``run_all_monitors``'s own documented "empty Tower on day one
    is expected" contract)."""
    return StateStore(STATE_STORE_PATH)


def _get_promotion_ledger() -> PromotionLedger:
    """See _get_event_ledger()'s docstring -- same fresh-connection-per-call
    reasoning applies here. Shares AUTONOMY_LEDGER_PATH with
    _get_autonomy_ledger() -- scm_agent.autonomy_promotion.PromotionLedger's
    own default path is the SAME scm_agent.autonomy.DEFAULT_PATH (see that
    module's docstring: one autonomy.sqlite3, two tables)."""
    return PromotionLedger(AUTONOMY_LEDGER_PATH)


class SafeJSONResponse(JSONResponse):
    """Reject non-finite floats at serialization — never emit invalid JSON."""

    def render(self, content: object) -> bytes:
        return json.dumps(content, allow_nan=False, separators=(",", ":")).encode("utf-8")


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Runs the mounted MCP sub-app's own lifespan (its session manager's task
    group) inside this app's lifespan.

    Mounting a sub-app with `app.mount()` does NOT propagate ASGI lifespan
    events into it - only the top-level app receives `lifespan.startup` from
    the server (uvicorn). Without this, FastMCP's `streamable_http_app()` never
    runs `session_manager.run()`, and every real tool call 500s with "Task
    group is not initialized" the moment a client gets past auth - the auth
    gate itself (`webapp/mcp_auth.py`, tested in `tests/test_mcp_mount.py`)
    still returns clean 401s, so this gap doesn't show up there. `_mcp_asgi_app`
    is looked up by name (module global) rather than a closure over a value,
    since it doesn't exist yet at this point in the module - it's built after
    `app` below - but this function only runs at server startup, long after
    module load finishes.
    """
    async with _mcp_asgi_app.router.lifespan_context(_mcp_asgi_app):
        yield


# Initialize error tracking (Sentry) as early as possible -- a no-op unless the
# operator has set SENTRY_DSN (webapp/observability.py). Called before the app is
# built so its FastAPI integration instruments every route from the first request.
observability.init_observability()

app = FastAPI(
    title="Inventory Planner", version="1.0.0", default_response_class=SafeJSONResponse, lifespan=_lifespan
)


def _json_safe_validation_data(obj: object) -> object:
    """Convert non-finite floats (e.g. from allow_inf_nan=False errors) into strings so 422 JSON serializes safely."""
    if isinstance(obj, float) and not math.isfinite(obj):
        return str(obj)
    if isinstance(obj, (list, tuple)):
        return [_json_safe_validation_data(item) for item in obj]
    if isinstance(obj, dict):
        return {k: _json_safe_validation_data(v) for k, v in obj.items()}
    return obj


@app.exception_handler(RequestValidationError)
async def _validation_exception_handler(_request: Request, exc: RequestValidationError) -> SafeJSONResponse:
    return SafeJSONResponse(
        status_code=422,
        content={"detail": _json_safe_validation_data(jsonable_encoder(exc.errors()))},
    )

# The doorkeeper (2026-11-14, "cerrar por defecto"): every route outside
# webapp/rutas_publicas.py requires the key, and without a key configured it answers
# 401 unless LINCHPIN_ALLOW_OPEN_API opens it. Replaces jobs_output_auth_middleware,
# which gated only /jobs-output/* and only once a key was set.
# Registered BEFORE security_headers_middleware so the latter stays the outermost
# layer and still runs (via its post-call_next setdefault calls) even when this
# short-circuits with an early 401 - Starlette's innermost-added-middleware-first
# dispatch order means the reverse registration would strip hardening headers off
# every 401 this middleware returns (caught by code review, verified live).
# Identity, attached to request.state for every route. Registered FIRST, which
# under Starlette's dispatch order makes it the innermost layer: it runs
# immediately before the handler, so request.state.principal is always set by the
# time one reads it, and it never sees a request that an outer layer already
# short-circuited with a 401 (no handler runs for those either).
app.middleware("http")(security.principal_middleware)
app.middleware("http")(security.portero_middleware)
# Always-on hardening headers (+ path-aware CSP). CORS is opt-in via env allowlist.
app.middleware("http")(security.security_headers_middleware)
if security.CORS_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=security.CORS_ORIGINS,
        allow_methods=["GET", "POST"],
        allow_headers=["*"],
    )

# Structured per-request access log (+ X-Request-ID). Registered last so it wraps
# the others and records the final status/duration.
app.middleware("http")(observability.request_log_middleware)
if observability.should_configure_logging():
    observability.configure_logging()

# The deployment's access policy, assigned before the warnings below read it.
# `security.POLICY` ships as None and nothing in the tree ever set it, so a
# production boot with LINCHPIN_REQUIRE_SECURE could not start at all - that is
# the crash that has kept production on a pre-2026-08-03 image. See
# webapp/access_policy.py for the rule, and for the debt: the policy is
# configured here, not yet enforced anywhere.
#
# Unconditional, NOT `if security.ENV == "production"`. An assignment that only
# happens in production is the exact asymmetry that lets a boot failure reach the
# deployment instead of the test run, which is the family this bug came from.
security.POLICY = access_policy.build_policy()

# Fail loud on an unsecured production boot; refuse outright if REQUIRE_SECURE.
# El gate de auth queda sin llave mucho mas seguido que en produccion: un
# cliente self-serve corre `docker run` sin setear LINCHPIN_ENV, asi que
# production_warnings() -- que arranca con `if ENV != "production": return []` --
# no dice nada justo en el caso que importa. Precondicion 4 de la spec de
# empaquetado: "arranque sin API key = banner explicito, no silencio ni crash".
security.emitir_banner_de_arranque()
# Sin LINCHPIN_APPROVAL_SECRET las escrituras que necesitan aprobacion se rechazan
# (nosilo_core.writeback falla cerrado). La app arranca igual; esto lo dice antes de
# que rebote la primera aprobacion.
security.emitir_aviso_de_escrituras()

_PROD_WARNINGS = security.production_warnings()
for _w in _PROD_WARNINGS:
    logging.getLogger("linchpin.security").warning("production hardening: %s", _w)
if _PROD_WARNINGS and security.REQUIRE_SECURE:
    raise RuntimeError("LINCHPIN_REQUIRE_SECURE is set but: " + "; ".join(_PROD_WARNINGS))

# Decision-support guardrail calculators (the human-facing Guided Execution Layer).
app.include_router(decisions_router)
# Public Level-0 advisor (/api/demo/inspect-file, confirm-mapping, bounded chat).
app.include_router(demo_advisor_router)

# Decision Cockpit (Nivel 1): one planilla, four steps - intake + quality mirror,
# plan, one-click T2 approval with undo, twin workbook (webapp/cockpit.py; the
# page is GET /cockpit). Its writes only ever touch the per-session working copy.
app.include_router(cockpit_router)
# Its step 3 by decision intent (webapp/vistas.py): read-only, blocks from
# config/decision_intents.yaml, every number from the engine (specs/004-preflight).
app.include_router(vistas_router)

# GMV-band commercial-pricing quote adapter (webapp/pricing_quote.py, Task 3 of
# the GMV-band GTM plan) - GET /api/pricing-quote, a thin read-only wrapper over
# src/commercial_pricing.py. Stateless, no auth required (same public-read
# posture as GET /paquetes; nothing here is sensitive or mutating).
app.include_router(pricing_quote_router)

# ISO operations/supply-chain catalog (knowledge/iso/catalogo.json): GET /api/iso,
# POST /api/detectar, GET /api/iso/orden, GET /iso (catalog + detector + order).
# Read-only floor evidence —
# never a conformity ruling. Stdlib JSON + FastAPI only (prod-boot safe).
app.include_router(iso_router)

# The operator's browser sign-in (P-30): /entrar leaves a session cookie that opens only reads
# of the operator's pages; the doorkeeper honors it (webapp/security.py::portero_middleware).
app.include_router(sesion_navegador_router)

# Corrida Unica Nivel 0 (USD 99 pay-per-run sobre scripts/trunk_demo.py): preview
# bloqueado hasta pago Stripe o unlock autenticado del operador.
app.include_router(corrida_nivel0_router)

# Read-only MCP server (Phase A go-to-market: sell analysis-only access to other
# AI agents). Shares this process's orchestrator (avoids loading the knowledge
# graph twice) but is gated by its OWN per-client key store, not LINCHPIN_API_KEY -
# see webapp/mcp_auth.py. No writeback tool (e.g. odoo_replenishment) is ever
# exposed here; see webapp/mcp_tool_specs.py for the exact exposed surface.
_mcp_asgi_app = build_mcp_server(_get_orchestrator()).streamable_http_app()
# A lambda, not the bare function: `_get_mcp_key_store` must be looked up by NAME
# in this module's globals on every call (late binding), not captured by value
# here at mount time - otherwise tests monkeypatching `app_module._get_mcp_key_store`
# would never reach the already-constructed middleware instance below.
_mcp_asgi_app.add_middleware(McpKeyAuthMiddleware, key_store_getter=lambda: _get_mcp_key_store())
app.mount("/mcp", _mcp_asgi_app)


def _reject_nonfinite(token: str) -> float:
    raise ValueError(f"non-finite JSON token: {token}")


@dataclass(frozen=True)
class SkuForecast:
    """Per-SKU data that does NOT depend on the sliders — computed once."""

    product_id: str
    forecast: ForecastResult
    unit_cost: float
    lead_periods: float
    history: list[float]


# ---- forecasts are slider-independent → compute once and cache per method ----

_FORECASTS: dict[str, list[SkuForecast]] = {}
_VALID_FORECAST_METHODS = frozenset({"auto", "auto_modern", "auto_ets", "tsb", "ses", "croston"})


def _load_forecasts(method: str = "auto") -> list[SkuForecast]:
    if method not in _VALID_FORECAST_METHODS:
        raise ValueError(f"unknown forecast method: {method!r}")
    if method not in _FORECASTS:
        source = CsvDemandSource(str(DATA_FILE), periods_per_year=PERIODS_PER_YEAR)
        out: list[SkuForecast] = []
        for pid in source.list_products():
            series = source.demand_series(pid)
            meta = source.metadata(pid)
            out.append(
                SkuForecast(
                    product_id=pid,
                    forecast=forecast_demand(series, method=method),
                    unit_cost=meta.mean_unit_cost,
                    lead_periods=meta.lead_time_periods,
                    history=[float(x) for x in series],
                )
            )
        _FORECASTS[method] = out
    return _FORECASTS[method]


def _status(forecast: ForecastResult) -> dict[str, str]:
    if forecast.is_intermittent:
        return {"key": "review", "label": "review"}
    if abs(forecast.bias) >= 2:
        return {"key": "risk", "label": "high bias"}
    return {"key": "ok", "label": "on track"}


def _sku_payload(
    sf: SkuForecast,
    *,
    service_level: float,
    order_cost: float,
    holding_rate: float,
    lead: float,
) -> dict:
    fc = sf.forecast
    inputs = fc.to_engine_inputs(periods_per_year=PERIODS_PER_YEAR)
    holding_cost = max(holding_rate * sf.unit_cost, 1e-6)

    if fc.is_intermittent:
        pol = periodic_review_rs(
            annual_demand=inputs["annual_demand"],
            mean_demand_per_period=inputs["mean_demand_per_period"],
            demand_std_per_period=inputs["demand_std_per_period"],
            holding_cost_per_unit=holding_cost,
            fixed_order_cost=order_cost,
            lead_time_periods=lead,
            review_period=1.0,
            cycle_service_level=service_level,
        )
        kind = "(R, S)"
        order_quantity = None
    else:
        pol = continuous_review_sq(
            annual_demand=inputs["annual_demand"],
            mean_demand_per_period=inputs["mean_demand_per_period"],
            demand_std_per_period=inputs["demand_std_per_period"],
            holding_cost_per_unit=holding_cost,
            fixed_order_cost=order_cost,
            lead_time_periods=lead,
            cycle_service_level=service_level,
        )
        kind = "(s, Q)"
        order_quantity = pol.order_quantity

    ss = pol.safety_stock.safety_stock
    cycle_units = pol.expected_cycle_stock
    cycle_investment = cycle_units * sf.unit_cost
    ss_investment = ss * sf.unit_cost
    # Reorder line for the chart/stat: mu*L + safety, on the lead-time-only risk
    # (matches the design). For (s,Q) this equals pol.reorder_point; for (R,S) it
    # stays distinct from order-up-to S = mu*(L+R) + safety.
    risk_reorder = inputs["mean_demand_per_period"] * lead + ss

    return {
        "id": sf.product_id,
        "method": fc.method,
        "intermittent": fc.is_intermittent,
        "forecast": fc.forecast,
        "demand_mean": fc.demand_mean,
        "demand_std": fc.demand_std,
        "error_std": fc.error_std,
        "bias": fc.bias,
        "mae": fc.mae,
        "unit_cost": sf.unit_cost,
        "lead_periods": lead,
        "policy_kind": kind,
        "order_quantity": order_quantity,
        "order_up_to": pol.order_up_to_level,
        "reorder_point": risk_reorder,
        "safety_stock": ss,
        "z_factor": pol.safety_stock.service_level_factor,
        "cycle_units": cycle_units,
        "cycle_investment": cycle_investment,
        "ss_investment": ss_investment,
        "investment": cycle_investment + ss_investment,
        "status": _status(fc),
        "history": sf.history,
    }


def compute_portfolio(
    *,
    service_level: float,
    order_cost: float,
    holding_rate: float,
    budget: float,
    lead_overrides: dict[str, float],
    forecast_method: str = "auto",
) -> dict:
    forecasts = _load_forecasts(forecast_method)
    skus = [
        _sku_payload(
            sf,
            service_level=service_level,
            order_cost=order_cost,
            holding_rate=holding_rate,
            lead=lead_overrides.get(sf.product_id, sf.lead_periods),
        )
        for sf in forecasts
    ]

    # Budget allocation via the real constraints engine. Map cycle stock onto an
    # equivalent order_quantity so InventoryItem.cycle_investment matches exactly.
    items = [
        InventoryItem(
            product_id=s["id"],
            order_quantity=2.0 * s["cycle_units"],
            safety_stock=s["safety_stock"],
            unit_cost=s["unit_cost"],
        )
        for s in skus
    ]
    plan = allocate_under_budget(items, budget)
    cycle_floor = sum(it.cycle_investment for it in items)
    ss_total = sum(it.safety_investment for it in items)

    n_risk = sum(1 for s in skus if s["status"]["key"] == "risk")
    n_intermittent = sum(1 for s in skus if s["intermittent"])

    return {
        "params": {
            "service_level": service_level,
            "order_cost": order_cost,
            "holding_rate": holding_rate,
            "budget": budget,
            "periods_per_year": PERIODS_PER_YEAR,
            "forecast_method": forecast_method,
        },
        "skus": skus,
        "totals": {
            "requested": plan.requested_investment,
            "cycle_floor": cycle_floor,
            "ss_total": ss_total,
            "scale": plan.safety_stock_scale,
            "final": plan.final_investment,
            "feasible": plan.feasible,
            "headroom": budget - plan.requested_investment,
            "n_risk": n_risk,
            "n_intermittent": n_intermittent,
            "n_skus": len(skus),
        },
    }


def _portfolio_es_la_muestra() -> bool:
    """Whether DATA_FILE is the bundled sample. Read at call time, like the rest."""
    return DATA_FILE.resolve() == SAMPLE_DEMAND_PORTFOLIO_FILE.resolve()


def _clave_si_no_es_la_muestra(request: Request) -> None:
    """`/api/portfolio` is public while it serves the bundled sample, and only then.

    It is the sample dashboard of `/` (webapp/rutas_publicas.py). Pointed at another
    file with LINCHPIN_PORTFOLIO_DATA_FILE -- the operator's own demand -- it stops
    being a sample, so it asks for the key like every other route.
    """
    if not _portfolio_es_la_muestra():
        security.require_api_key(request)


@app.get(
    "/api/portfolio",
    dependencies=[Depends(security.rate_limit), Depends(_clave_si_no_es_la_muestra)],
)
def api_portfolio(
    service_level: float = Query(0.95, gt=0.0, lt=1.0),
    order_cost: float = Query(80.0, gt=0.0),
    holding_rate: float = Query(0.22, gt=0.0, le=2.0),
    budget: float = Query(44000.0, ge=0.0),
    forecast_method: str = Query(
        "auto",
        description="Forecast engine: auto (AutoETS/TSB when [forecast] installed), "
        "auto_modern, auto_ets, tsb, ses, croston",
    ),
    lead_overrides: str | None = Query(None, description="JSON object {sku: lead_periods}"),
) -> dict:
    if forecast_method not in _VALID_FORECAST_METHODS:
        raise HTTPException(
            status_code=400,
            detail=f"forecast_method must be one of: {sorted(_VALID_FORECAST_METHODS)}",
        )
    overrides: dict[str, float] = {}
    if lead_overrides:
        try:
            raw = json.loads(lead_overrides, parse_constant=_reject_nonfinite)
            if not isinstance(raw, dict):
                raise ValueError("not an object")
            for key, value in raw.items():
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ValueError("values must be numbers")
                lead = float(value)
                if not math.isfinite(lead) or not (0 < lead <= MAX_LEAD_PERIODS):
                    raise ValueError("lead out of range")
                overrides[str(key)] = lead
        except (ValueError, TypeError) as exc:
            raise HTTPException(
                status_code=400,
                detail=f"lead_overrides must be a JSON object of finite numbers in (0, {MAX_LEAD_PERIODS:g}]",
            ) from exc

    return compute_portfolio(
        service_level=service_level,
        order_cost=order_cost,
        holding_rate=holding_rate,
        budget=budget,
        lead_overrides=overrides,
        forecast_method=forecast_method,
    )


@app.get("/api/verticals")
def api_verticals() -> dict:
    """Los rubros que /demo puede servir, con el orden de salidas de cada uno.

    Publico y sin datos: es la pregunta unica del embudo ("que mueves?"), y la
    pagina la arma con esto en vez de tener la lista escrita en el HTML. Esa
    diferencia es la metrica de control: un tercer vertical es un archivo en
    config/verticals/, no un cambio de codigo ni de plantilla.
    """
    return demo_verticals.verticals_payload()


@app.get("/api/demo-data")
def api_demo_data() -> dict:
    import csv

    path = _REPO_ROOT / "data" / "sample_demand.csv"
    rows: list[dict] = []
    try:
        with path.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            for index, row in enumerate(reader):
                if index >= 20:
                    break
                rows.append(dict(row))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="sample_demand.csv not found") from exc
    return {"rows": rows, "count": len(rows), "source": "sample_demand.csv"}


@app.get("/api/health")
def api_health() -> dict:
    """Public on purpose (the deploy's health check probes it without the key).

    Counts the SKUs only while the dashboard serves the bundled sample: pointed at the
    operator's own file, the count would be the operator's data on a public route
    (security review of 2026-11-14), and the probe would read that file to get it.
    """
    if not _portfolio_es_la_muestra():
        return {"ok": True}
    return {"ok": True, "skus": len(_load_forecasts())}


# ---- POST /webhooks/stripe: el pago que emite la credencial ------------------
# Cierra la brecha L3 (documentation/KERN_BRECHAS_DE_LANZAMIENTO.md). Hasta aca
# webapp/billing.py declaraba en su propio docstring que "does NOT call the
# Stripe API": resolvia un STRIPE_LINK_<SLUG> puesto a mano y no existia el
# evento que diera de alta una credencial sola, asi que cada venta terminaba en
# un operador emitiendo la key a mano.
#
# Se lee el secreto EN CADA LLAMADA, no al importar: mismo patron que
# security.API_KEY, para que un test lo cambie con monkeypatch sin reconstruir la
# app -- y para que rotarlo no exija un redeploy.
#
# LO QUE ESTA RUTA NO HACE: no llama a la API de Stripe y no mueve dinero. Solo
# verifica lo que llego y emite la credencial que corresponde.
def _stripe_webhook_secret() -> str:
    return os.environ.get("STRIPE_WEBHOOK_SECRET", "").strip()


@app.post("/webhooks/stripe", dependencies=[Depends(security.rate_limit)])
async def stripe_payment_webhook(request: Request):
    """Emite la key MCP de una compra pagada, una sola vez por compra.

    Contesta 200 en todo lo que no sea firma invalida -- incluidos los eventos
    que no son compras y los reintentos -- porque Stripe reintenta hasta recibir
    un 2xx: contestar error a algo que ya esta atendido convierte un evento en
    una cadena de reintentos que no termina.

    La respuesta NUNCA lleva la key. Va a Stripe, no al comprador.
    """
    log = logging.getLogger("linchpin.billing")
    cuerpo = await request.body()
    try:
        verify_stripe_signature(
            cuerpo, request.headers.get("stripe-signature", ""), _stripe_webhook_secret()
        )
    except StripeSignatureError as exc:
        # El motivo va al log del operador; la respuesta no lo distingue. Decirle
        # a quien prueba firmas cual de los cuatro casos fallo le da un oraculo.
        log.warning("webhook de Stripe rechazado: %s", exc)
        return JSONResponse({"error": "invalid signature"}, status_code=400)

    decision = classify_stripe_event(cuerpo)
    if decision.outcome == OUTCOME_MISSING_BUYER_IDENTITY:
        log.warning(
            "webhook de Stripe: sesion pagada %s sin email/identidad de comprador; no se pudo emitir credencial",
            decision.session_id,
        )
        return JSONResponse({"status": "ignored"}, status_code=200)
    compra = decision.purchase
    if compra is None:
        return JSONResponse({"status": "ignored"}, status_code=200)

    if compra.client_name.startswith(CORRIDA_N0_PREFIX):
        outcome, _rec = _get_corrida_store().unlock_for_payment(
            compra.client_name, compra.payment_ref
        )
        if outcome == "unlocked":
            notify(
                f"Kern: pago Corrida Nivel 0 recibido de {compra.email} "
                f"({compra.payment_ref}) para {compra.client_name}. Descarga habilitada."
            )
            log.info("webhook de Stripe: corrida %s desbloqueada (%s)", compra.client_name, compra.payment_ref)
            return JSONResponse(
                {"status": "unlocked_corrida_n0", "run_id": compra.client_name},
                status_code=200,
            )
        if outcome == "already_unlocked":
            log.info("webhook de Stripe: corrida %s ya desbloqueada", compra.client_name)
            return JSONResponse(
                {"status": "already_unlocked", "run_id": compra.client_name},
                status_code=200,
            )
        log.warning(
            "webhook de Stripe: corrida %s no desbloqueada (%s, %s)",
            compra.client_name,
            outcome,
            compra.payment_ref,
        )
        return JSONResponse({"status": "ignored"}, status_code=200)

    key = _get_mcp_key_store().issue_for_payment(
        compra.client_name, compra.payment_ref, email=compra.email
    )
    if key is None:
        # Ya habia una key para esta compra: reintento de Stripe o reenvio manual
        # desde su panel. El indice unico parcial de McpKeyStore lo impide en la
        # base, no aca -- esto solo lo reporta.
        log.info("webhook de Stripe: %s ya tenia credencial", compra.payment_ref)
        return JSONResponse({"status": "already_issued"}, status_code=200)

    # El aviso al operador NO lleva la key: un webhook de notificacion la dejaria
    # escrita en el log de un tercero. Lleva a quien hay que entregarsela y por
    # que compra; la key sale de list_keys() por su hash, nunca en claro.
    notify(
        f"Kern: pago recibido de {compra.email} ({compra.payment_ref}). "
        f"Credencial MCP emitida; falta entregarsela."
    )
    log.info("webhook de Stripe: credencial emitida para %s", compra.payment_ref)
    return JSONResponse({"status": "issued"}, status_code=200)


@app.post("/api/leads", dependencies=[Depends(security.rate_limit)])
async def api_leads(email: str = Form(...), source: str = Form("demo")) -> dict:
    """Capture a demo lead: validate the email and append it to a JSONL store.

    The store lives under webapp/_leads/ (gitignored — it holds PII) and is never
    versioned. No API key is required: this is the public demo's email gate.
    """
    addr = email.strip().lower()
    if len(addr) > 254 or not EMAIL_RE.match(addr):
        raise HTTPException(status_code=400, detail="invalid email")
    clean_source = re.sub(r"[^\w.\-]", "", source)[:40] or "demo"
    record = {
        "email": addr,
        "source": clean_source,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    with LEADS_FILE.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    return {"ok": True}


def _prune_old_jobs(now: float | None = None) -> None:
    """Best-effort sweep: drop per-job output dirs older than JOBS_TTL_SECONDS.

    Called at the start of each /api/jobs request so generated deliverables and
    uploads do not accumulate forever. Failures are swallowed (cleanup is opportunistic).
    """
    cutoff = (now if now is not None else time.time()) - JOBS_TTL_SECONDS
    try:
        entries = list(JOBS_OUTPUT_DIR.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_dir() and entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def _prune_old_demo_outputs(now: float | None = None) -> None:
    """Same best-effort sweep as _prune_old_jobs, over the anonymous demo subtree."""
    cutoff = (now if now is not None else time.time()) - DEMO_TTL_SECONDS
    try:
        entries = list(DEMO_OUTPUT_DIR.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_dir() and entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def _demo_download_url(path: Path) -> str | None:
    """Mint the public URL for a generated demo artifact, or None if it escaped.

    Same containment guard as the /api/jobs minting path: resolve, then require
    the result to sit under DEMO_OUTPUT_DIR. On failure the caller OMITS the key
    rather than returning a link that 404s.
    """
    try:
        rel = path.resolve().relative_to(DEMO_OUTPUT_DIR.resolve())
    except (ValueError, OSError):
        return None
    return "/demo-output/" + rel.as_posix()


def _safe_upload_basename(filename: str) -> str:
    """Reduce a client-supplied filename to a bare basename, raising 400 if it
    doesn't survive the reduction (empty, '.', '..') — never trust the
    client-supplied filename for anything beyond this. Called from the async
    handler BEFORE the upload-size check, so an invalid filename is rejected
    with the same precedence as before this endpoint's asyncio.to_thread split
    (filename validity is a 400 regardless of how large the accompanying body is).
    """
    raw_name = filename.replace("\\", "/")
    safe_name = os.path.basename(raw_name)
    if not safe_name or safe_name in (".", ".."):
        raise HTTPException(status_code=400, detail="invalid upload filename")
    return safe_name


def _run_job_sync(
    brief: str,
    client: str,
    job_type: str | None,
    parsed_params: dict,
    use_sample: bool,
    safe_filename: str | None,
    file_bytes: bytes | None,
) -> dict:
    """The blocking half of /api/jobs: temp-dir staging, Orchestrator.run(), and
    building the response dict (download-URL map + the serialized `guided`
    outcome). Offloaded via asyncio.to_thread (see api_jobs below) so a real
    analysis (pandas/Excel work, CPU-bound) never blocks the event loop - with
    WEB_CONCURRENCY=1 in production, running this inline used to stall every
    other request, including /api/health, for the run's duration.

    ``safe_filename`` is already basename-validated by _safe_upload_basename
    (called from the async handler) — the containment check below is
    defense-in-depth against a future caller that skips that step, not the
    primary guard.
    """
    _prune_old_jobs()

    job_dir = Path(tempfile.mkdtemp(dir=JOBS_OUTPUT_DIR))
    data_path: str | None = None
    if safe_filename and file_bytes is not None:
        upload = job_dir / safe_filename
        if upload.resolve().parent != job_dir.resolve():
            raise HTTPException(status_code=400, detail="invalid upload filename")
        upload.write_bytes(file_bytes)
        data_path = str(upload)

    # Demo path: no upload, but the visitor asked to try the bundled sample dataset.
    if data_path is None and use_sample:
        data_path = str(DATA_FILE)

    # `params` is caller-typed JSON (SECURITY.md threat model #2) and, with the app open
    # without an API key (LINCHPIN_ALLOW_OPEN_API), anyone's. Until 2026-10-30 it reached the jobs unfiltered, so every *_path a job reads
    # (`history_path`, `inventory_path`, ...) named a server file of the caller's choosing.
    # The SAME filter as the MCP bridge, so the two external entries cannot drift apart.
    # `surface="public"` (2026-11-14, scm_agent/surface.py): connection, tenant and
    # evidence keys are dropped too, and named back in `ignored_params`. Until then a
    # caller could send only `odoo_url` and inherit the server's Odoo key toward it.
    # `server_connections` (P-15, scm_agent/server_connection.py): with no API key this
    # route is closed (portero_middleware, 2026-11-14) unless the development switch
    # opens it, and then it is anyone's -- defense in depth: a tool that opens THIS server's connection (Odoo, Shopify, ...)
    # answers needs_clarification instead of running -- whether or not the environment
    # carries those credentials. With a key, `require_api_key` already vouched for the caller.
    # `server_writes` (P-16, src/caller_context.py): the same anonymous run cannot leave a
    # persistent approval behind -- `price_watch` still watches a site the operator already
    # approved, but a never-seen one is not auto-approved into config/sites/.
    vouched = bool(security.API_KEY)
    result = _get_orchestrator().run(
        brief, data_path=data_path, overrides=strip_filesystem_params(parsed_params),
        job_type=job_type or None, client=client, out_dir=job_dir, surface="public",
        server_connections=vouched, server_writes=vouched,
    )

    download_urls: dict[str, str] = {}
    for name, path in result.deliverables.items():
        try:
            rel = Path(path).resolve().relative_to(JOBS_OUTPUT_DIR.resolve())
            download_urls[name] = "/jobs-output/" + rel.as_posix()
        except ValueError:
            pass  # path outside JOBS_OUTPUT_DIR — skip download link, keep deliverable entry

    return {
        "status": result.status,
        "tool": result.tool,
        "confidence": result.confidence,
        "summary": result.summary,
        "deliverables": result.deliverables,
        "download_urls": download_urls,
        "qa_issues": result.qa_issues,
        "clarifications": result.clarifications,
        "citations": result.citations,
        "kb_warnings": result.kb_warnings,
        # Params the caller sent and the run did not use (dropped by the public surface).
        "ignored_params": result.ignored_params,
        # The never-unprotected contract, machine-readable: ranked options, a
        # prepared handoff, or an escalation (route_to/sla/reason) - whichever
        # the tool produced. Orchestrator.run() always attaches one (falling
        # back to a generic one derived from `status` when a tool supplies
        # none), so this is never null for a real orchestrator result. Frozen
        # dataclasses all the way down (nosilo_core/guided.py) -> plain, JSON-safe dicts.
        "guided": asdict(result.guided) if result.guided is not None else None,
    }


@app.post("/api/jobs", dependencies=[Depends(security.rate_limit), Depends(security.require_api_key)])
async def api_jobs(
    brief: str = Form(...),
    client: str = Form("Client"),
    job_type: str | None = Form(None),
    params: str = Form("{}"),
    use_sample: bool = Form(False),
    file: UploadFile | None = File(None),
) -> dict:
    try:
        parsed_params = json.loads(params) if params else {}
        if not isinstance(parsed_params, dict):
            raise ValueError("params must be a JSON object")
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"invalid params JSON: {exc}") from exc

    # Sanitize the client-supplied label before it lands in report copy/headings.
    client = re.sub(r"[^\w\s.,\-]", "", client)[:100].strip() or "Client"

    # Genuine async I/O stays on the event loop; only the CPU-bound orchestrator
    # run (+ its filesystem staging) moves to a thread below.
    safe_filename: str | None = None
    file_bytes: bytes | None = None
    if file is not None and file.filename:
        safe_filename = _safe_upload_basename(file.filename)  # 400 before the size check below
        file_bytes = await file.read(MAX_UPLOAD_BYTES + 1)
        if len(file_bytes) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail=f"upload exceeds {MAX_UPLOAD_BYTES} bytes")

    return await asyncio.to_thread(
        _run_job_sync, brief, client, job_type, parsed_params, use_sample, safe_filename, file_bytes,
    )


MAX_LEAD_DIRS = 5000  # bounds LEAD_REPORTS_DIR when LINCHPIN_RATE_LIMIT is left at its off-by-default 0


def _prune_excess_lead_dirs(limit: int = MAX_LEAD_DIRS) -> None:
    """Cap LEAD_REPORTS_DIR at `limit` lead directories, evicting the oldest.

    Unlike JOBS_OUTPUT_DIR, lead directories are the funnel's durable artifact
    (an operator reviews them later) so they are deliberately NOT TTL-purged --
    but /api/demo-scan is unauthenticated and rate limiting is OFF by default
    (LINCHPIN_RATE_LIMIT=0), so an unbounded lead store is a trivial scripted
    disk-exhaustion vector (a fresh email per request, forever). This is a
    best-effort count cap, not a substitute for setting LINCHPIN_RATE_LIMIT in
    production -- see SECURITY.md.
    """
    try:
        entries = [e for e in LEAD_REPORTS_DIR.iterdir() if e.is_dir()]
    except OSError:
        return
    if len(entries) <= limit:
        return
    entries.sort(key=lambda e: e.stat().st_mtime)
    for stale in entries[: len(entries) - limit]:
        shutil.rmtree(stale, ignore_errors=True)


async def _stage_table_upload(file: UploadFile) -> tuple[Path, str]:
    """Land a visitor's table (CSV or Excel) in an isolated per-request tempdir.

    The SECURITY.md upload controls for the demo funnels in ONE place --
    basename-only filename, 25 MB cap, TTL-purged staging dir -- so a new funnel
    endpoint cannot ship with a quietly weaker copy of them. Returns the staged
    path and the sanitized label the report and telemetry line carry.

    The staged name keeps the caller's extension on purpose: ``jobs.intake.load_table``
    dispatches CSV vs. Excel on the suffix, so flattening it here would silently
    send every .xlsx down the ``read_csv`` path. The client whose inventory lives
    in a spreadsheet is the archetypal visitor of this funnel, not an edge case.
    """
    import tempfile

    safe_name = _safe_upload_basename(file.filename or "upload")
    scan_dir = Path(tempfile.mkdtemp(dir=JOBS_OUTPUT_DIR))
    upload = scan_dir / safe_name
    if upload.resolve().parent != scan_dir.resolve():
        raise HTTPException(status_code=400, detail="invalid upload filename")
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"upload exceeds {MAX_UPLOAD_BYTES} bytes")
    try:
        upload.write_bytes(data)
    except OSError as exc:
        # A filename that's syntactically fine for os.path.basename() can still be
        # rejected by the underlying filesystem (Windows: <>:"|?*, reserved names;
        # any OS: an overlong path) - a 400, not a crash.
        raise HTTPException(status_code=400, detail="invalid upload filename") from exc
    return upload, safe_name


def _lead_dir_for(addr: str) -> Path:
    """The traversal-checked lead directory for an email, created on demand."""
    _prune_excess_lead_dirs()
    lead_dir = LEAD_REPORTS_DIR / demo_scan.safe_lead_dirname(addr)
    if lead_dir.resolve().parent != LEAD_REPORTS_DIR.resolve():
        raise HTTPException(status_code=400, detail="invalid email")
    lead_dir.mkdir(parents=True, exist_ok=True)
    return lead_dir


@app.post("/api/demo-scan", dependencies=[Depends(security.rate_limit)])
async def api_demo_scan(
    email: str = Form(...),
    use_sample: bool = Form(False),
    file: UploadFile | None = File(None),
    lang: str = Form("es"),
) -> dict:
    """The /demo funnel: one stock CSV -> the Diagnostico's teaser numbers.

    Public like /api/leads (the demo IS the lead magnet), rate-limited, and the
    upload path enforces the same SECURITY.md controls as /api/jobs: 25 MB cap,
    basename-only filenames pinned to an isolated per-request tempdir under
    JOBS_OUTPUT_DIR, TTL-purged. Lead artifacts (mini-report + follow-up DRAFT,
    never auto-sent) are written under LEAD_REPORTS_DIR only when QA passes --
    the raw upload itself is never copied there.
    """
    addr = email.strip().lower()
    if len(addr) > 254 or not EMAIL_RE.match(addr):
        raise HTTPException(status_code=400, detail="invalid email")

    _prune_old_jobs()

    if file is not None and file.filename:
        data_path, dataset_label = await _stage_table_upload(file)
    elif use_sample:
        data_path, dataset_label = SAMPLE_STOCK_FILE, "sample_stock_snapshot.csv"
    else:
        raise HTTPException(status_code=400, detail="sube un CSV o Excel de stock o marca use_sample")

    try:
        df = load_table(data_path)
    except Exception as exc:  # pandas raises several parse/encoding error types
        raise HTTPException(status_code=400, detail=f"no se pudo leer el archivo: {exc}") from exc
    # El tope de filas es la regla de negocio del demo gratis y no viajaba con el
    # `nrows=20000` que reemplazo `load_table`: aquel era un tope de LECTURA, este
    # es la puerta. `load_table` no acepta `nrows` -- tiene que elegir hoja y fila
    # de encabezado antes de saber cuantas filas hay -- asi que se mide despues.
    if len(df) > 10000:
        raise HTTPException(status_code=413, detail="archivo demasiado grande para el diagnóstico gratis, usa Starter Mass")
    try:
        result = demo_scan.run_demo_scan(df, lang="en" if lang.strip().lower() == "en" else "es")
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"columnas requeridas: {demo_scan.REQUIRED_COLUMNS_HINT} ({exc})",
        ) from exc

    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if result.ok:
        # QA passed -> persist the operator's follow-up artifacts for this lead.
        lead_dir = _lead_dir_for(addr)
        (lead_dir / "mini_report.md").write_text(
            demo_scan.render_mini_report(result, email=addr, dataset_label=dataset_label, ts=ts),
            encoding="utf-8",
        )
        (lead_dir / "followup_email_draft.md").write_text(
            demo_scan.render_followup_email(result, email=addr, dataset_label=dataset_label),
            encoding="utf-8",
        )
        _prune_old_demo_outputs()
        DEMO_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        book_dir = Path(tempfile.mkdtemp(dir=DEMO_OUTPUT_DIR))
        book = demo_stock_workbook.write_stock_workbook(
            result, book_dir / "escaneo_stock.xlsx", dataset_label=dataset_label, ts=ts
        )
        shutil.copyfile(book, lead_dir / "escaneo_stock.xlsx")
        workbook_url = _demo_download_url(book)


    # Telemetry line ALWAYS (feeds funnel metrics); artifacts only on QA pass.
    record = {
        "email": addr,
        "source": "demo-scan",
        "ts": ts,
        "dataset": dataset_label,
        "status": "ok" if result.ok else "qa_failed",
        "result": result.headline if result.ok else None,
    }
    with LEADS_FILE.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    if not result.ok:
        return {"status": "qa_failed", "qa_issues": list(result.qa_issues), "dataset": dataset_label}
    payload = {
        "status": "ok",
        "headline": result.headline,
        "findings": list(result.findings),
        "cta_url": demo_scan.CTA_PATH,
        "dataset": dataset_label,
    }
    # Se omite la clave entera si el minteo fallo: mejor sin boton que con uno roto.
    if workbook_url:
        payload["workbook_url"] = workbook_url
    return payload


@app.post("/api/demo-lead-time", dependencies=[Depends(security.rate_limit)])
async def api_demo_lead_time(
    email: str = Form(...),
    use_sample: bool = Form(False),
    file: UploadFile | None = File(None),
    vertical: str = Form(""),
) -> dict:
    """The /demo funnel, salida #1: a receipts CSV -> real lead time vs. declared.

    The output 05-GTM-KERN puts first, because it is a fact about the visitor's
    own data rather than an opinion: the ERP says 21 days, the last 40 receipts
    say 34 with a deviation of 11. Same shape as /api/demo-scan -- public,
    rate-limited, shared upload controls, lead artifacts written only when QA
    passes, follow-up e-mail a DRAFT that is never auto-sent.
    """
    addr = email.strip().lower()
    if len(addr) > 254 or not EMAIL_RE.match(addr):
        raise HTTPException(status_code=400, detail="invalid email")

    _prune_old_jobs()

    if file is not None and file.filename:
        data_path, dataset_label = await _stage_table_upload(file)
    elif use_sample:
        data_path, dataset_label = SAMPLE_RECEIPTS_FILE, "sample_receipts.csv"
    else:
        raise HTTPException(
            status_code=400, detail="sube un CSV o Excel de recepciones o marca use_sample"
        )

    try:
        df = load_table(data_path)
    except Exception as exc:  # pandas raises several parse/encoding error types
        raise HTTPException(status_code=400, detail=f"no se pudo leer el archivo: {exc}") from exc
    try:
        # Tabla de alias del rubro cuando el visitante declaro uno. Un slug
        # desconocido o manipulado devuelve None y mapea con la tabla generica:
        # esto es un formulario publico, no el perfil que escribio un operador.
        result = demo_lead_time_scan.run_lead_time_scan(
            df, aliases=demo_verticals.aliases_for(vertical)
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"columnas requeridas: {demo_lead_time_scan.REQUIRED_COLUMNS_HINT} ({exc})",
        ) from exc

    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    workbook_url: str | None = None
    if result.ok:
        lead_dir = _lead_dir_for(addr)
        (lead_dir / "lead_time_report.md").write_text(
            demo_lead_time_scan.render_mini_report(
                result, dataset_label=dataset_label, ts=ts
            ),
            encoding="utf-8",
        )
        (lead_dir / "lead_time_followup_draft.md").write_text(
            demo_lead_time_scan.render_followup_email(
                result, email=addr, dataset_label=dataset_label
            ),
            encoding="utf-8",
        )
        # El entregable que el visitante SI puede abrir. El .md de arriba es para
        # el operador; quien sube una planilla no lee markdown.
        # Solo bajo result.ok, igual que los otros dos artefactos: con QA fallado
        # `findings` viene vacio y el libro seria un resultado sin resultado.
        _prune_old_demo_outputs()
        DEMO_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        book_dir = Path(tempfile.mkdtemp(dir=DEMO_OUTPUT_DIR))
        book = demo_workbook.write_lead_time_workbook(
            result, book_dir / "plazo_real.xlsx", dataset_label=dataset_label, ts=ts
        )
        # Una copia para el operador, junto al .md. Ese arbol NUNCA se sirve.
        shutil.copyfile(book, lead_dir / "plazo_real.xlsx")
        workbook_url = _demo_download_url(book)

    # Telemetry line ALWAYS (feeds funnel metrics); artifacts only on QA pass.
    record = {
        "email": addr,
        "source": "demo-lead-time",
        "ts": ts,
        "dataset": dataset_label,
        "status": "ok" if result.ok else "qa_failed",
        "result": result.headline if result.ok else None,
    }
    with LEADS_FILE.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    if not result.ok:
        return {
            "status": "qa_failed",
            "qa_issues": list(result.qa_issues),
            "dataset": dataset_label,
        }
    payload = {
        "status": "ok",
        "headline": result.headline,
        "findings": list(result.findings),
        "dropped": result.dropped,
        "cta_url": demo_lead_time_scan.CTA_PATH,
        "dataset": dataset_label,
    }
    # Se omite la clave entera si el minteo fallo: mejor sin boton que con uno roto.
    if workbook_url:
        payload["workbook_url"] = workbook_url
    return payload


def _solo_hosts_publicos(url: str, **detail: object) -> None:
    """400 si la direccion que tipeo el llamador no es publica (``src/net_guard.py``).

    Las dos rutas que reciben el host de un sistema del cliente (Odoo, Shopify) se
    conectaban a lo que llegara: con ``http://10.0.0.5`` el servidor iba a la red
    propia de su despliegue, y la diferencia entre "no se llego" y "contesta pero no
    es un Odoo" respondia si ahi habia algo. Aca y no en el conector: el laboratorio
    de Odoo en localhost y ``examples/verify_odoo_live.py`` (que sondea 127.0.0.1 a
    proposito) son del operador local. Vacia pasa: el conector ya tiene su mensaje.
    """
    if not url:
        return
    try:
        net_guard.check_outbound_url(url)
    except net_guard.OutboundURLRefused as exc:
        raise HTTPException(status_code=400, detail={"message": str(exc), **detail}) from exc


@app.post(
    "/api/odoo-lead-time",
    dependencies=[Depends(security.rate_limit), Depends(security.require_api_key)],
)
def api_odoo_lead_time(
    url: str = Form(""),
    db: str = Form(""),
    login: str = Form(""),
    api_key: str = Form(""),
    since: str = Form(""),
) -> dict:
    """Salida #1 leida de un Odoo Online vivo, en SOLO LECTURA. Cuatro campos.

    Odoo Online no admite modulos de terceros (``odoo_addon/linchpin_dry_run`` es
    para Odoo.sh y on-premise), asi que la unica puerta al SaaS es la External
    API. Esto reemplaza la subida del CSV de recepciones por una lectura directa
    y desemboca en el MISMO ``scan_from_deliveries`` que come el camino del CSV:
    el motor no se entera de donde vinieron las filas.

    Autenticada y con rate limit, igual que ``POST /api/jobs`` y por la misma
    razon que el spec del agente de setup exige para su consola: una credencial
    del ERP de un cliente no se pide en un formulario anonimo, por mas que el
    alcance sea de solo lectura.

    ``def`` y no ``async def`` a proposito: la lectura de Odoo es I/O de red
    sincrona con timeout de 30 s por llamada, y FastAPI corre los handlers
    sincronos en su threadpool. Declararlo ``async`` bloquearia el event loop
    entero mientras un Odoo lento contesta.

    Tres cosas que NO hace, y cada una es deliberada:

    * **No escribe en Odoo.** Ni con aprobacion. Esta ruta no toca
      ``nosilo_core.writeback`` y ``odoo_connect`` no ejecuta un solo metodo que
      no sea de lectura -- hay un test que lo comprueba por las llamadas hechas.
    * **No persiste la clave de API, ni la registra en el archivo de leads.** Se
      usa para esta lectura y se descarta con el request. Los cuatro campos
      llegan con default "" en vez de ser obligatorios para que un campo faltante
      lo rechace este handler con su propio mensaje, y no un 422 de validacion
      cuyo cuerpo puede arrastrar el resto del formulario.
    * **No emite el .xlsx por el arbol publico de /demo-output.** Ese arbol se
      sirve sin autenticacion contra un token efimero, que esta bien para una
      planilla anonima del embudo y es un escalon menos que la puerta que esta
      ruta acaba de poner. Los numeros van en el JSON; el libro es trabajo del
      Diagnostico, sobre un canal que ya identifica al cliente.
    """
    creds = odoo_connect.OdooCredentials(url=url, db=db, login=login, api_key=api_key)
    _solo_hosts_publicos(creds.url, reason=odoo_connect.UNREACHABLE, models=[])
    entrada = odoo_connect.scan_input(creds, since=since.strip() or None)

    if not entrada.check.ok:
        # 400 y no 500: lo que esta mal son los datos que mando el llamador, y el
        # mensaje ya viene escrito en el idioma del cliente con la pantalla de SU
        # Odoo donde se arregla. `reason` es para que la UI ramifique sin parsear
        # texto.
        raise HTTPException(
            status_code=400,
            detail={
                "reason": entrada.check.reason,
                "message": entrada.check.message,
                "models": list(entrada.check.models),
            },
        )

    pre = entrada.preflight
    resumen = {
        "n_receipts": pre.n_receipts,
        "n_suppliers": pre.n_suppliers,
        "first_receipt": pre.first_receipt,
        "last_receipt": pre.last_receipt,
        "span_days": pre.span_days,
        "n_with_declared": pre.n_with_declared,
        "dropped": pre.dropped,
        "warnings": list(pre.warnings),
    }
    if not pre.ok:
        # La conexion sirve y el Odoo no tiene con que medir. `needs_data` es el
        # mismo vocabulario de estados del orquestador, y `missing` nombra lo que
        # falta: nunca se cae al plazo declarado de la ficha del proveedor, que
        # es la promesa que este escaneo viene a contrastar.
        return {"status": "needs_data", "preflight": resumen, "missing": list(pre.missing)}

    result = demo_lead_time_scan.scan_from_deliveries(
        entrada.grouped, entrada.dropped, entrada.source_notes
    )
    if not result.ok:
        return {
            "status": "qa_failed",
            "preflight": resumen,
            "qa_issues": list(result.qa_issues),
        }
    return {
        "status": "ok",
        "connection": {"host": creds.host, "server_version": entrada.check.server_version},
        "preflight": resumen,
        "headline": result.headline,
        "findings": list(result.findings),
        "dropped": result.dropped,
        "cta_url": demo_lead_time_scan.CTA_PATH,
    }


#: Tope de SKU multi-bodega que se detallan en la respuesta. Existe porque un
#: catalogo grande por varias locations infla el JSON sin que nadie lo lea, y va
#: DECLARADO en el cuerpo (``n_multi_location`` + ``truncated``): un tope
#: silencioso se lee como "estos son todos" cuando no lo son.
_POOLING_MAX_SKUS = 50


#: Cuanto espera el handler a una lectura masiva antes de devolver `in_progress`.
#: Corto a proposito: el hilo del threadpool que espera es un hilo que no atiende.
_BULK_MAX_WAIT_SEGUNDOS = 20.0


def _modo_de_ordenes(valor: str) -> str:
    """Valida el modo aqui, para que un valor raro no llegue como 500.

    ``paged`` es el default y no cambia: pagina barata para la tienda chica.
    ``bulk`` no tiene techo de costo ni de tamano y es el unico que sirve para un
    historial largo, a cambio de ser asincrono.
    """
    limpio = (valor or "").strip() or shopify_connect.ORDERS_PAGED
    if limpio not in (shopify_connect.ORDERS_PAGED, shopify_connect.ORDERS_BULK):
        raise HTTPException(
            status_code=400,
            detail={
                "reason": "parametro_invalido",
                "message": f"orders_mode tiene que ser {shopify_connect.ORDERS_PAGED!r} o "
                           f"{shopify_connect.ORDERS_BULK!r}, llego {limpio!r}.",
            },
        )
    return limpio


def _entero_opcional(valor: str, campo: str) -> int | None:
    """Vacio -> None; ``"12"`` -> 12; ``"doce"`` -> 400 nombrando el campo.

    Se parsea aqui y no con ``int = Form(...)`` para que un valor invalido lo
    rechace este handler nombrando el campo, y no un 422 de validacion de forma
    cuyo cuerpo puede arrastrar el resto del formulario -- que en esta ruta
    incluye el token.
    """
    limpio = (valor or "").strip()
    if not limpio:
        return None
    try:
        return int(limpio)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail={
                "reason": "parametro_invalido",
                "message": f"{campo} tiene que ser un numero entero, llego {limpio!r}.",
            },
        ) from None


def _pooling(stock_rows: tuple[dict, ...]) -> dict:
    """El stock por bodega: el resumen completo, y el detalle multi-bodega acotado.

    La dimension location es la fuente de valor #2 de esta ruta ("tienes 40
    unidades muertas en Santiago y estas comprando las mismas 40 para
    Concepcion"), asi que la respuesta la EXPONE en vez de plegarla. El resumen
    por location es chico y va entero; el detalle por SKU se corta en
    ``_POOLING_MAX_SKUS`` y el corte va declarado en el cuerpo.
    """
    por_location: dict[str, dict] = {}
    por_sku: dict[str, list[dict]] = {}
    for fila in stock_rows:
        loc = por_location.setdefault(
            fila["location_id"],
            {
                "location_id": fila["location_id"],
                "name": fila["location_name"],
                "n_skus": 0,
                "units": 0.0,
            },
        )
        # Solo lo que tiene existencias: la lectura emite la grilla completa
        # (una fila por SKU y bodega, con cero donde no hay), asi que contar
        # filas le daria a TODA bodega el mismo total -- el del catalogo.
        if fila["on_hand"] > 0:
            loc["n_skus"] += 1
        loc["units"] += fila["on_hand"]
        por_sku.setdefault(fila["product_id"], []).append(
            {
                "location_id": fila["location_id"],
                "name": fila["location_name"],
                "on_hand": fila["on_hand"],
            }
        )

    multi = {
        sku: filas
        for sku, filas in por_sku.items()
        if sum(1 for f in filas if f["on_hand"] > 0) > 1
    }
    ordenados = sorted(multi.items(), key=lambda kv: -sum(f["on_hand"] for f in kv[1]))
    recortado = ordenados[:_POOLING_MAX_SKUS]
    return {
        "locations": sorted(por_location.values(), key=lambda x: -x["units"]),
        "stock_by_location": {
            "n_multi_location": len(multi),
            "truncated": len(ordenados) > len(recortado),
            "limit": _POOLING_MAX_SKUS,
            "skus": dict(recortado),
        },
    }


@app.get(
    "/api/shopify-scan/setup",
    dependencies=[Depends(security.rate_limit), Depends(security.require_api_key)],
)
def api_shopify_setup() -> dict:
    """Que tiene que configurar el comerciante ANTES de conectar, y por que.

    Existe porque el permiso que rompe el analisis es el que nadie marca:
    ``read_all_orders``. Sin el, Shopify entrega solo los ultimos 60 dias de
    ordenes con una respuesta exitosa y una lista corta, y la clasificacion sale
    con la forma correcta y las letras equivocadas. Enterarse de eso recien
    cuando el escaneo avisa cuesta una vuelta entera: crear la app, marcar el
    permiso que falta y REINSTALARLA, porque el token no toma permisos nuevos.

    El cuerpo sale de ``shopify_connect.setup_copy()``, que se arma con las
    mismas constantes que valida el conector. Copiar la lista de permisos a una
    plantilla la desincroniza en el primer cambio, y la copia vieja es la que el
    comerciante lee.

    Sin secretos: es la misma informacion que esta en la documentacion publica de
    Shopify. Va detras de la misma puerta que el escaneo por consistencia, no
    porque haya algo que proteger.
    """
    return {"status": "ok", **shopify_connect.setup_copy()}


@app.post(
    "/api/shopify-scan",
    dependencies=[Depends(security.rate_limit), Depends(security.require_api_key)],
)
def api_shopify_scan(
    shop_domain: str = Form(""),
    access_token: str = Form(""),
    since: str = Form(""),
    until: str = Form(""),
    required_days: str = Form(""),
    min_periods: str = Form(""),
    orders_mode: str = Form(shopify_connect.ORDERS_PAGED),
    bulk_id: str = Form(""),
) -> dict:
    """T03 (ABC/XYZ) y T11 (excedente/obsoleto) desde una tienda Shopify viva, en SOLO LECTURA.

    Dos campos: el dominio ``.myshopify.com`` y el Admin API access token de una
    app CUSTOM -- la que el comerciante crea en su propio admin. NO es una app
    del App Store: eso exige OAuth, app embebida, los tres webhooks de GDPR y
    Billing API, y nada de eso esta en esta ruta.

    Desemboca en los MISMOS ``jobs/abc_xyz_job`` y ``jobs/excess_obsolete_job``
    que comen un CSV: los motores no se enteran de donde vinieron las filas.

    Autenticada y con rate limit por la misma razon que ``/api/odoo-lead-time``:
    un token del comercio de un cliente no se pide en un formulario anonimo, por
    mas que el alcance sea de solo lectura.

    ``def`` y no ``async def`` a proposito: la lectura de Shopify es I/O de red
    sincrona (httpx con timeout de 30 s), y FastAPI corre los handlers sincronos
    en su threadpool. Declararlo ``async`` bloquearia el event loop entero
    mientras una tienda lenta contesta.

    **NO devuelve plazo de proveedor, y lo dice.** Shopify no tiene ordenes de
    compra ni recepciones: el objeto no existe en su Admin API, asi que la salida
    #1 del embudo es imposible por esta puerta. La clave ``lead_time`` viaja
    SIEMPRE con el motivo -- una respuesta que simplemente omitiera el plazo es
    indistinguible de una que lo midio y le dio cero.

    Tres cosas que NO hace, cada una deliberada:

    * **No escribe en Shopify.** Ni con aprobacion. ``shopify_connect`` no toca
      ``nosilo_core.writeback`` ni el lado de escritura del conector -- hay un
      test que lo comprueba por el AST y otro por las llamadas hechas. Si el
      comerciante concedio scopes de escritura igual, se los reporta en
      ``connection.write_scopes`` para que pueda desmarcarlos.
    * **No persiste el token ni lo registra en el archivo de leads.** Se usa para
      esta lectura y se descarta con el request.
    * **No emite el .xlsx por el arbol publico de /demo-output.** Ese arbol se
      sirve sin autenticacion contra un token efimero, que es un escalon menos
      que la puerta que esta ruta acaba de poner. Los numeros van en el JSON.
    """
    creds = shopify_connect.ShopifyCredentials(
        shop_domain=shop_domain, access_token=access_token
    )
    _solo_hosts_publicos(
        creds.base_url, reason=shopify_connect.DOMINIO, scopes_missing=[], scopes_help=[],
        setup_url="/api/shopify-scan/setup",
    )
    entrada = shopify_connect.scan_input(
        creds,
        since=since.strip() or None,
        until=until.strip() or None,
        required_days=_entero_opcional(required_days, "required_days"),
        min_periods=_entero_opcional(min_periods, "min_periods"),
        orders_mode=_modo_de_ordenes(orders_mode),
        bulk_id=bulk_id.strip(),
        # Acotado al request: una lectura masiva puede tardar minutos, y este
        # handler corre en el threadpool de FastAPI. Si no termina a tiempo se
        # responde `in_progress` con el id y el llamador vuelve -- que es mas
        # barato que un hilo tomado y un cliente esperando un timeout.
        max_wait=_BULK_MAX_WAIT_SEGUNDOS,
    )

    ausencia = {"status": "ausente", "reason": shopify_connect.PLAZO_AUSENTE}

    if entrada.in_progress:
        # La lectura masiva arranco y sigue. NO es una falla y no lleva
        # resultados: un parcial presentado como final no se distingue de uno
        # completo. El llamador vuelve con `bulk_id` y no paga el arranque otra vez.
        return {
            "status": "in_progress",
            "bulk_id": entrada.bulk.id,
            "bulk_status": entrada.bulk.status,
            "retry_after_seconds": _BULK_MAX_WAIT_SEGUNDOS,
            "lead_time": ausencia,
        }

    if not entrada.check.ok:
        # 400 y no 500: lo que esta mal son los datos que mando el llamador, y el
        # mensaje ya viene escrito en el idioma del comerciante con la pantalla
        # de SU admin donde se arregla. `reason` es para que la UI ramifique sin
        # parsear texto.
        raise HTTPException(
            status_code=400,
            detail={
                "reason": entrada.check.reason,
                "message": entrada.check.message,
                "scopes_missing": list(entrada.check.scopes_missing),
                # Con el para-que de cada uno: un handle suelto no le dice al
                # comerciante que se pierde si no lo marca.
                "scopes_help": [
                    {"handle": h, "para_que": shopify_connect.SCOPE_COPY.get(h, "")}
                    for h in entrada.check.scopes_missing
                ],
                "setup_url": "/api/shopify-scan/setup",
            },
        )

    pre = entrada.preflight
    resumen = {
        "n_orders": pre.n_orders,
        "n_skus": pre.n_skus,
        "n_locations": pre.n_locations,
        "first_order": pre.first_order,
        "last_order": pre.last_order,
        "span_days": pre.span_days,
        "n_periods": pre.n_periods,
        "cost_basis": pre.cost_basis,
        "dropped": pre.dropped,
        "warnings": list(pre.warnings),
    }
    conexion = {
        "shop": entrada.check.shop_name,
        "shop_domain": creds.shop_domain,
        "api_version": entrada.check.api_version_served or entrada.check.api_version_requested,
        "scopes": list(entrada.check.scopes_granted),
        "write_scopes": list(entrada.check.write_scopes),
        "all_orders": entrada.check.all_orders,
        "orders_mode": orders_mode,
    }

    if not pre.ok:
        # La conexion sirve y la tienda no tiene con que correr las tareas.
        # `needs_data` es el mismo vocabulario de estados del orquestador, y
        # `missing` nombra lo que falta: nunca se completa una ventana corta ni
        # se rellena un costo ausente.
        return {
            "status": "needs_data",
            "connection": conexion,
            "preflight": resumen,
            "missing": list(pre.missing),
            "lead_time": ausencia,
        }

    abc = abc_xyz_job.run(
        abc_xyz_job.aggregate_skus(
            pd.DataFrame(list(entrada.demand_rows)),
            product_col="product_id",
            demand_col="quantity",
            cost_col="unit_cost",
        )
    )
    eo = excess_obsolete_job.run(
        excess_obsolete_job.prepare_records(pd.DataFrame(list(entrada.eo_rows)))
    )
    # Las compuertas de QA de cada job, no una segunda copia de su criterio aqui:
    # la segunda copia de un guardia es como se reintroduce el defecto que el
    # primero atajaba.
    qa = abc_xyz_job.verify(abc) + excess_obsolete_job.verify(eo)
    if qa:
        return {
            "status": "qa_failed",
            "connection": conexion,
            "preflight": resumen,
            "qa_issues": qa,
            "lead_time": ausencia,
        }

    return {
        "status": "ok",
        "connection": conexion,
        "preflight": resumen,
        "lead_time": ausencia,
        "abc_xyz": {
            "n_skus": abc.n_skus,
            "n_a": abc.n_a,
            "n_cz": abc.n_cz,
            "a_value_share": round(abc.a_value_share, 4),
            # El corte viaja con las letras: una clase sin su criterio no es
            # falsable, y un lector que no puede ver el corte no puede estar en
            # desacuerdo con la segmentacion.
            "cut_criterion": abc.cut_criterion or "",
            "ranks_on_value": abc.value_basis.discriminates,
            "cells": abc.summary,
        },
        "excess_obsolete": {
            "n_skus": eo.n_skus,
            "n_dead": eo.n_dead,
            "n_excess": eo.n_excess,
            "dead_value": round(eo.dead_value, 2),
            "excess_value": round(eo.excess_value, 2),
            "eo_value": round(eo.eo_value, 2),
            "eo_pct_of_value": round(eo.eo_pct_of_value, 4),
            "total_on_hand_value": round(eo.total_on_hand_value, 2),
            "summary": eo.summary,
        },
        **_pooling(entrada.stock_rows),
        "source_notes": list(entrada.source_notes),
    }


@app.post("/api/demo-disruption", dependencies=[Depends(security.rate_limit)])
async def api_demo_disruption(
    email: str = Form(...),
    consentimiento: bool = Form(False),
    use_sample: bool = Form(False),
    file: UploadFile | None = File(None),
    vertical: str = Form(""),
) -> dict:
    """El /demo funnel, salida #6: exposicion a disrupcion por proveedor.

    Sale del MISMO archivo de recepciones que la salida #1: ese export ya trae la
    columna de proveedor, asi que el visitante no sube nada nuevo.

    ``consentimiento`` es OPT-IN y su default es ``False`` A PROPOSITO. Un cliente
    que se olvide del campo recibe la negativa, no el escaneo: buscar noticias
    manda el NOMBRE de cada proveedor a un servicio externo, y esa es la lista de
    proveedores del visitante. El default tiene que fallar hacia no-enviar.

    Sin consentimiento devuelve 200 con ``status: "omitido"`` y el motivo -- no un
    4xx: no se rompio nada, el visitante ejercio una opcion legitima y el resto
    del diagnostico corre igual.
    """
    addr = email.strip().lower()
    if len(addr) > 254 or not EMAIL_RE.match(addr):
        raise HTTPException(status_code=400, detail="invalid email")

    # La negativa se resuelve ANTES de leer el archivo: sin consentimiento no hay
    # nada que parsear, nada que agrupar y nada que pueda salir por accidente.
    if not consentimiento:
        return {
            "status": "omitido",
            "motivo": demo_disruption.SIN_CONSENTIMIENTO,
            "consent_text": demo_disruption.CONSENT_TEXT,
        }

    _prune_old_jobs()

    if file is not None and file.filename:
        data_path, dataset_label = await _stage_table_upload(file)
    elif use_sample:
        data_path, dataset_label = SAMPLE_RECEIPTS_FILE, "sample_receipts.csv"
    else:
        raise HTTPException(
            status_code=400, detail="sube un CSV o Excel de recepciones o marca use_sample"
        )

    try:
        df = load_table(data_path)
    except Exception as exc:  # pandas raises several parse/encoding error types
        raise HTTPException(status_code=400, detail=f"no se pudo leer el archivo: {exc}") from exc

    try:
        # El MISMO agrupador que la salida #1: las claves son los proveedores.
        grouped, _dropped = demo_lead_time_scan.to_deliveries(
            df, aliases=demo_verticals.aliases_for(vertical)
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"columnas requeridas: {demo_lead_time_scan.REQUIRED_COLUMNS_HINT} ({exc})",
        ) from exc

    scan = demo_disruption.run_disruption_scan(grouped, consentimiento=True)
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    if scan.corrio:
        lead_dir = _lead_dir_for(addr)
        (lead_dir / "disrupcion_proveedores.md").write_text(
            demo_disruption.render_mini_report(scan, ts=ts), encoding="utf-8"
        )

    record = {
        "email": addr,
        "source": "demo-disruption",
        "ts": ts,
        "dataset": dataset_label,
        "status": "ok" if scan.corrio else "omitido",
        "n_consultados": scan.n_consultados,
        "n_omitidos": scan.n_omitidos,
    }
    with LEADS_FILE.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    if not scan.corrio:
        return {"status": "omitido", "motivo": scan.motivo, "dataset": dataset_label}

    rep = scan.report
    return {
        "status": "ok",
        "dataset": dataset_label,
        "summary": rep.summary,
        "n_suppliers": scan.n_consultados,
        "n_signalled": rep.n_signalled,
        "n_failed": rep.n_failed,
        # El tope NUNCA es silencioso: un lector que ve 25 proveedores y no sabe
        # que habia 300 lee cobertura completa.
        "n_omitidos": scan.n_omitidos,
        "window": rep.window,
        "caveat": demo_disruption.CAVEAT_TAMIZAJE,
        "signals": [
            {
                "supplier": sig.supplier,
                "articles": sig.article_count,
                "sources": sig.distinct_sources,
                "exposure": round(sig.exposure_score, 3),
                "category": sig.dominant_category,
                "fetch_failed": sig.fetch_failed,
            }
            for sig in rep.signals
        ],
        "cta_url": demo_lead_time_scan.CTA_PATH,
    }


@app.get("/demo-output/{token}/{name}")
async def demo_output(token: str, name: str) -> FileResponse:
    """Serve a generated /demo workbook to the anonymous visitor who produced it.

    An explicit route rather than `app.mount(StaticFiles(...))`, and the media type
    is hardcoded rather than sniffed: Python's `mimetypes` has no entry for `.xlsx`
    and the `python:3.12-slim` base image ships no `/etc/mime.types`, so Starlette
    would guess `text/plain` and the browser would show XML soup instead of opening
    Excel. The one thing this file exists to do would fail on the deploy and work
    on every developer's laptop.

    Containment: `token` and `name` are both re-checked against the resolved path,
    and `name` must be one of the known artifacts - this is a download endpoint for
    three known files, never a reader of arbitrary paths.
    """
    if name not in DEMO_DOWNLOADS:
        raise HTTPException(status_code=404, detail="not found")
    candidate = DEMO_OUTPUT_DIR / token / name
    try:
        resolved = candidate.resolve()
        resolved.relative_to(DEMO_OUTPUT_DIR.resolve())
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=404, detail="not found") from exc
    if not resolved.is_file():
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(resolved, media_type=XLSX_MEDIA_TYPE, filename=name)


@app.post("/api/demo-gap-value", dependencies=[Depends(security.rate_limit)])
async def api_demo_gap_value(
    email: str = Form(...),
    use_sample: bool = Form(False),
    receipts: UploadFile | None = File(None),
    demand: UploadFile | None = File(None),
) -> dict:
    """The /demo funnel, la conversion a plata: recepciones + movimientos -> las dos monedas.

    Corre el mismo motor de inventario dos veces -- con el plazo declarado y sigma_L
    cero (lo que hace un ERP) y con el plazo y la dispersion observados -- y pone la
    diferencia en dinero. Es el puente al Diagnostico pago. Solo lectura, como los
    otros dos embudos: nada se escribe en los sistemas del cliente.

    Los dos archivos van juntos o ninguno: valorizar necesita el plazo (recepciones)
    y la variabilidad de demanda con su costo (movimientos), y con uno solo el
    numero no existe.
    """
    addr = email.strip().lower()
    if len(addr) > 254 or not EMAIL_RE.match(addr):
        raise HTTPException(status_code=400, detail="invalid email")

    _prune_old_jobs()

    if receipts is not None and receipts.filename and demand is not None and demand.filename:
        receipts_path, receipts_label = await _stage_table_upload(receipts)
        demand_path, demand_label = await _stage_table_upload(demand)
        dataset_label = f"{receipts_label} + {demand_label}"
    elif use_sample:
        receipts_path = SAMPLE_RECEIPTS_PORTFOLIO_FILE
        demand_path = SAMPLE_DEMAND_PORTFOLIO_FILE
        dataset_label = "sample_receipts_portfolio.csv + sample_demand_portfolio.csv"
    else:
        raise HTTPException(
            status_code=400,
            detail=(
                "sube LOS DOS archivos (recepciones y movimientos de demanda con costo "
                "unitario) o marca use_sample: con uno solo no hay cifra de plata"
            ),
        )

    try:
        receipts_df = load_table(receipts_path)
        demand_df = load_table(demand_path)
    except Exception as exc:  # pandas raises several parse/encoding error types
        raise HTTPException(status_code=400, detail=f"no se pudo leer el archivo: {exc}") from exc
    try:
        result = demo_gap_value.run_gap_value(receipts_df, demand_df)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    workbook_url: str | None = None
    if result.ok:
        lead_dir = _lead_dir_for(addr)
        (lead_dir / "gap_value_report.md").write_text(
            demo_gap_value.render_mini_report(result, dataset_label=dataset_label, ts=ts),
            encoding="utf-8",
        )
        (lead_dir / "gap_value_followup_draft.md").write_text(
            demo_gap_value.render_followup_email(
                result, email=addr, dataset_label=dataset_label
            ),
            encoding="utf-8",
        )
        _prune_old_demo_outputs()
        DEMO_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        book_dir = Path(tempfile.mkdtemp(dir=DEMO_OUTPUT_DIR))
        book = demo_gap_workbook.write_gap_value_workbook(
            result, book_dir / "brecha_en_plata.xlsx", dataset_label=dataset_label, ts=ts
        )
        shutil.copyfile(book, lead_dir / "brecha_en_plata.xlsx")
        workbook_url = _demo_download_url(book)


    # Telemetry line ALWAYS (feeds funnel metrics); artifacts only on QA pass.
    record = {
        "email": addr,
        "source": "demo-gap-value",
        "ts": ts,
        "dataset": dataset_label,
        "status": "ok" if result.ok else "qa_failed",
        "result": result.headline if result.ok else None,
    }
    with LEADS_FILE.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    if not result.ok:
        return {
            "status": "qa_failed",
            "qa_issues": list(result.qa_issues),
            "dataset": dataset_label,
        }
    payload = {
        "status": "ok",
        "headline": result.headline,
        "findings": list(result.findings),
        "cta_url": demo_gap_value.CTA_PATH,
        "dataset": dataset_label,
    }
    # Se omite la clave entera si el minteo fallo: mejor sin boton que con uno roto.
    if workbook_url:
        payload["workbook_url"] = workbook_url
    return payload


@app.post("/api/demo-price-scan", dependencies=[Depends(security.rate_limit)])
async def api_demo_price_scan(
    email: str = Form(...),
    urls: str = Form(...),
    product_id: str = Form("Product"),
    our_price: float | None = Form(None),
) -> dict:
    """The /demo Pricing funnel: N competitor URLs -> a teaser (non-
    quarantined, partial) price-position matrix (plan section 9's lead
    magnet). Public like /api/demo-scan (the demo IS the lead magnet),
    rate-limited. SSRF-safe by construction: every URL routes through
    jobs.price_intelligence's own require_approved_site allowlist gate
    (see webapp/demo_price_scan.py's module docstring) -- an unapproved
    domain is skipped, never fetched. A fresh, isolated ledger is used per
    request (webapp/demo_price_scan.run_demo_price_scan's own contract),
    never the production one."""
    addr = email.strip().lower()
    if len(addr) > 254 or not EMAIL_RE.match(addr):
        raise HTTPException(status_code=400, detail="invalid email")

    url_list = [u for u in re.split(r"[\s,]+", urls.strip()) if u]
    if not url_list:
        raise HTTPException(status_code=400, detail="submit at least one competitor URL")

    _prune_old_jobs()
    scan_ledger_dir = Path(tempfile.mkdtemp(dir=JOBS_OUTPUT_DIR))
    try:
        result = demo_price_scan.run_demo_price_scan(
            url_list, product_id=product_id.strip() or "Product", our_price=our_price,
            ledger_base_path=scan_ledger_dir,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        shutil.rmtree(scan_ledger_dir, ignore_errors=True)

    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if result.ok:
        _prune_excess_lead_dirs()
        lead_dir = LEAD_REPORTS_DIR / demo_scan.safe_lead_dirname(addr)
        if lead_dir.resolve().parent != LEAD_REPORTS_DIR.resolve():
            raise HTTPException(status_code=400, detail="invalid email")
        lead_dir.mkdir(parents=True, exist_ok=True)
        (lead_dir / "price_scan_mini_report.md").write_text(
            demo_price_scan.render_mini_report(result, email=addr, product_id=product_id, ts=ts),
            encoding="utf-8",
        )
        (lead_dir / "price_scan_followup_email_draft.md").write_text(
            demo_price_scan.render_followup_email(result, email=addr, product_id=product_id),
            encoding="utf-8",
        )

    record = {
        "email": addr, "source": "demo-price-scan", "ts": ts, "dataset": product_id,
        "status": "ok" if result.ok else "qa_failed",
        "result": result.headline,
    }
    with LEADS_FILE.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    if not result.ok:
        return {"status": "qa_failed", "headline": result.headline}
    return {
        "status": "ok",
        "headline": result.headline,
        "teaser_rows": result.teaser_rows,
        "cta_url": demo_price_scan.CTA_PATH,
    }


@app.post("/api/watch", dependencies=[Depends(security.rate_limit), Depends(security.require_api_key)])
async def api_watch(payload: dict = Body(...)) -> dict:
    """L2 acquisition receiver: a changedetection.io webhook POST (Linchpin
    3.0 PR-15, plan S6.1/S8) -- see
    ``src.pricing_intel.acquire.watcher``'s module docstring for the exact
    JSON body contract an operator configures on their own,
    separately-deployed changedetection.io instance's notification
    settings.

    Gated behind ``LINCHPIN_API_KEY`` (closed when unset since 2026-11-14, like
    every route outside webapp/rutas_publicas.py -- POST /api/jobs, POST /api/approvals/{id}):
    an operator adds an ``X-API-Key: <value>`` custom header to
    changedetection.io's notification URL so only their own instance can
    post here. Also rate-limited.

    Resolves ``matched_product_id`` via a ``sku_map`` reverse lookup
    (``SkuMap.latest_confirmed_for_competitor_ref``) BEFORE the sanity gate
    -- an observation for a competitor URL Kern has never confirmed a match
    for still gets sanity-gated and ledgered (``matched_product_id=None`` is
    a legitimate state, see ``watcher.py``'s docstring), just with no sku
    attached to the resulting Event(s).

    Runs the SAME sanity gate (``src.pricing_intel.sanity``) every other
    acquisition tier goes through before landing in the SAME production
    ``PriceLedger``, and emits price_move/competitor_oos/promo_detected/
    new_competitor_listing through the SAME ``scm_agent.events.EventLedger``
    the scheduled L0 cycle (``jobs.price_monitor.run_price_monitor_cycle``)
    uses -- one ledger, one event stream, regardless of acquisition tier.

    A malformed/incomplete payload is a 400 (``ChangeDetectionWebhookError``)
    -- loud and actionable for whoever is debugging their changedetection.io
    notification template, never a silent 200 that drops the observation.
    """
    try:
        candidate = parse_changedetection_webhook(payload)
    except ChangeDetectionWebhookError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    sku_map = _get_sku_map()
    try:
        match = sku_map.latest_confirmed_for_competitor_ref(candidate.competitor_sku_ref, candidate.site)
    finally:
        sku_map.close()
    if match is not None:
        candidate = replace(candidate, matched_product_id=match.our_product_id)

    ledger = _get_price_ledger()
    event_ledger = _get_event_ledger()
    try:
        outcome = accept_observation(candidate, ledger=ledger, event_ledger=event_ledger, detect_new_listing=True)
    finally:
        ledger.close()
        event_ledger.close()

    return {
        "status": outcome.status,
        "reason": outcome.reason,
        "site": candidate.site,
        "competitor_sku_ref": candidate.competitor_sku_ref,
        "matched_product_id": candidate.matched_product_id,
        "events": [e.type for e in outcome.events],
    }


@app.get(
    "/api/price-position/{sku}",
    dependencies=[Depends(security.rate_limit), Depends(security.require_api_key)],
)
async def api_price_position(
    sku: str,
    our_price: float | None = Query(default=None, gt=0.0),
) -> dict:
    """Where one of our SKUs sits against the competitor prices already
    observed for it (Linchpin 3.0 plan section 9's last unbuilt route).

    Reads the SAME production ``PriceLedger`` every acquisition tier writes
    to -- ``PRICE_LEDGER_PATH``, the one ``POST /api/watch`` and the
    scheduled L0 cycle land observations in -- via
    ``PriceLedger.latest_for_product``. It never acquires anything: no
    outbound HTTP, no scraping, no site-compliance surface. Purely a read of
    what is already ledgered, which is why it can be a plain synchronous
    handler instead of following ``POST /api/jobs``'s to_thread pattern.

    Gated behind ``LINCHPIN_API_KEY`` and rate-limited: a client's competitor
    panel is their commercial data, not a public teaser. The public teaser is
    ``POST /api/demo-price-scan``, which is deliberately a different surface
    with its own per-request isolated ledger.

    **``our_price`` is a query parameter on purpose, and that is a real
    constraint, not an oversight.** Kern persists competitor observations
    (``PriceLedger``) and product<->competitor matches (``SkuMap``), but it
    persists no catalogue of OUR prices anywhere -- ``PriceIntelReport.
    our_prices`` is built from the caller's input catalogue at job time. So
    the position index is only derivable when the caller supplies today's
    price. Omit it and the competitor panel still comes back in full, with
    ``position_index: null`` and ``competitor_read: "insufficient_signal"``.
    The index itself is ``jobs.price_intelligence._position_index`` used
    verbatim -- the SAME function behind ``price_position_matrix.xlsx`` and
    ``jobs.price_priority`` -- so the our_price/avg(competitor) math lives in
    exactly one place (golden rule 1) and keeps its refusal to invent a 1.0.

    **A SKU with no observations is 200, not 404, and that is deliberate.**
    The ledger indexes what has been observed; it holds no catalogue of valid
    SKUs, so it genuinely cannot tell "never watched" from "typo". Answering
    404 would assert a distinction the data does not support. It answers
    ``observed_offers: 0`` with ``insufficient_signal`` instead -- the gap
    declared, never a fabricated zero (golden rule 14).
    """
    from datetime import datetime, timezone
    from decimal import Decimal

    from jobs.price_intelligence import _position_index
    from jobs.price_priority import CONFIRMED, INSUFFICIENT_SIGNAL

    ledger = _get_price_ledger()
    try:
        records = ledger.latest_for_product(sku)
    finally:
        ledger.close()

    now = datetime.now(timezone.utc)
    offers = []
    normalized_prices: list[Decimal] = []
    for record in records:
        offer = record.offer
        observed_at = offer.observed_at
        if observed_at.tzinfo is None:
            observed_at = observed_at.replace(tzinfo=timezone.utc)
        normalized_prices.append(offer.price_normalized)
        offers.append({
            "site": offer.site,
            "competitor_sku_ref": offer.competitor_sku_ref,
            "price_normalized": float(offer.price_normalized),
            "currency": offer.currency,
            "availability": offer.availability,
            "promo_flag": offer.promo_flag,
            "observed_at": observed_at.isoformat(),
            "age_hours": round((now - observed_at).total_seconds() / 3600.0, 2),
            "acquisition_tier": offer.acquisition_tier,
            "extractor": offer.extractor,
            "match_confidence": offer.match_confidence,
        })

    panel = None
    if normalized_prices:
        panel = {
            "min": float(min(normalized_prices)),
            "avg": float(sum(normalized_prices) / Decimal(len(normalized_prices))),
            "max": float(max(normalized_prices)),
            "observations": len(normalized_prices),
        }

    index = _position_index(
        Decimal(str(our_price)) if our_price is not None else None,
        normalized_prices,
    )
    ages = [o["age_hours"] for o in offers]
    return {
        "product_id": sku,
        "observed_offers": len(offers),
        "our_price": our_price,
        "position_index": float(index) if index is not None else None,
        "competitor_read": CONFIRMED if index is not None else INSUFFICIENT_SIGNAL,
        "competitor_panel": panel,
        "freshest_age_hours": min(ages) if ages else None,
        "stalest_age_hours": max(ages) if ages else None,
        "offers": offers,
    }


# ---- POST /api/jobs/run-scheduled: cron-triggered scheduler wiring ----------
#
# jobs.scheduler.JobRegistry.run_once() is Golden Rule 9's ("todo componente
# continuo degrada a batch") batch-degradation entry point: PRICE_MONITOR_JOB
# and PRICE_WATCH_JOB were fully built and tested (jobs/price_monitor.py,
# jobs/price_watch.py) but nothing in production ever called them --
# jobs.scheduler.default_registry() ships empty, and a real
# BackgroundScheduler (the "tower" extra) was explicitly rejected for this
# deploy (fly.toml's WEB_CONCURRENCY=1 on a 512MB VM already OOM-killed once
# at 2 workers; a persistent background thread doing periodic network
# scraping inside the same process serving all web/API/MCP traffic is too
# risky). This endpoint is the other half of Golden Rule 9: an EXTERNAL cron
# (a GitHub Actions scheduled workflow, added separately) POSTs here, and
# each call runs both jobs synchronously, once, then returns -- no scheduler
# loop, no background thread, no sleeping, ever started by this process.


def _cycle_report_summary(report: object) -> dict:
    """Duck-typed summary shared by ``jobs.price_monitor.PriceMonitorCycleReport``
    and ``jobs.price_watch.PriceWatchCycleReport`` -- both expose the
    identical ``outcomes``/``pairs_checked``/``summary`` contract (see
    ``PriceWatchCycleReport``'s own docstring: "Mirrors
    jobs.price_monitor.PriceMonitorCycleReport's exact shape"), so one small
    helper serves both instead of two near-identical copies."""
    by_status: dict[str, int] = {}
    for outcome in report.outcomes:
        by_status[outcome.status] = by_status.get(outcome.status, 0) + 1
    return {"pairs_checked": report.pairs_checked, "by_status": by_status, "summary": report.summary}


def _run_scheduled_jobs_sync() -> dict:
    """The blocking half of POST /api/jobs/run-scheduled -- offloaded via
    asyncio.to_thread by the async handler below (same reasoning as
    _run_job_sync: this makes REAL outbound HTTP calls, MercadoLibre's API
    plus competitor PDP fetches, which must never block the single
    WEB_CONCURRENCY=1 event loop for the run's duration).

    Runs PRICE_MONITOR_JOB and PRICE_WATCH_JOB via
    ``production_registry().run_once(job_id)`` -- ONE call per job id (not a
    single ``run_once()`` covering both), so one job's own failure (a
    network error, a site compliance refusal raised as an exception) is
    caught and reported back without ever hiding or aborting the other
    job's result -- golden rule 14, "ningun cap silencioso", applied to
    endpoint-level failures too.

    Every price_move/competitor_oos/promo_detected Event either cycle
    emitted (``report.events`` -- see ``PriceMonitorCycleReport``/
    ``PriceWatchCycleReport``'s own ``events`` property) is collected and
    fed into ``scm_agent.monitors.run_all_monitors(price_signal_events=...)``
    -- previously this parameter was never populated by any production
    caller, so ``competitor_price_move_monitor`` never actually ran outside
    a test. ``ledger=_get_event_ledger()`` is the SAME production
    EventLedger POST /api/watch and GET /api/events already read/write (see
    that getter's docstring) -- a promoted ``competitor_price_move`` Tower
    event lands there immediately, never a second, invented event store.

    A job's own exception is reported back only as ``type(exc).__name__``
    (fix round 1) -- never ``str(exc)``. Unlike ``/api/watch``'s
    ``ChangeDetectionWebhookError`` (a controlled, caller-facing validation
    message), an exception raised here can be a raw network/infra/library
    error whose message may embed a local filesystem path
    (``data/*.sqlite3``), a competitor URL, or other internal detail --
    reflecting it verbatim into a 200 body would leak that to any caller
    (with the app open without a key, ANY unauthenticated caller; even when
    gated, it lands in the external cron's own logs). The full exception
    (message + traceback) is still logged server-side via ``logging`` for
    whoever operates the deploy to actually debug it -- this only stops it
    from being echoed back over HTTP, matching this file's own
    ``/api/jobs``-generic-500 / ``/api/watch``-controlled-400-only
    convention for what is safe to reflect.
    """
    registry = production_registry()
    jobs_summary: dict[str, dict] = {}
    price_signal_events: list[Event] = []

    for job_id in PRODUCTION_JOB_IDS:
        try:
            report = registry.run_once(job_id)[job_id]
        except Exception as exc:  # a job's own failure must never hide the other job's result
            logging.getLogger("linchpin.jobs").exception("scheduled job %r failed", job_id)
            jobs_summary[job_id] = {"status": "error", "error": type(exc).__name__}
            continue
        jobs_summary[job_id] = {"status": "ok", **_cycle_report_summary(report)}
        price_signal_events.extend(report.events)

    event_ledger = _get_event_ledger()
    state_store = _get_state_store()
    try:
        promoted = run_all_monitors(ledger=event_ledger, store=state_store, price_signal_events=price_signal_events)
    finally:
        event_ledger.close()
        state_store.close()

    competitor_price_move_count = sum(1 for e in promoted if e.type == EVENT_COMPETITOR_PRICE_MOVE)
    any_job_error = any(v["status"] == "error" for v in jobs_summary.values())
    return {
        "status": "error" if any_job_error else "ok",
        "jobs": jobs_summary,
        "tower_events_promoted": len(promoted),
        "competitor_price_move_events_promoted": competitor_price_move_count,
    }


# ---- run-scheduled throttle / concurrency guard / dedicated executor --------
#
# Fix round 1 (adversarial + spec review). Before this, the endpoint offloaded
# straight onto asyncio.to_thread's SHARED default executor with NO guard at
# all: in the then-shipped default config (LINCHPIN_API_KEY and LINCHPIN_RATE_LIMIT
# both unset; the app is closed without a key since 2026-11-14) ANY unauthenticated caller could loop POST /api/jobs/run-scheduled
# to drive unbounded REAL outbound crawling of MercadoLibre + approved
# competitor sites -- server-IP/UA bans, thread-pool + CPU exhaustion on the
# single WEB_CONCURRENCY=1 512MB worker. Two overlapping calls (a retried cron
# tick, a monitoring probe double-firing) could also land on two DIFFERENT
# shared-pool worker threads and hit default_ledger()/default_sku_map()'s
# cached sqlite3 connections (opened WITHOUT check_same_thread=False -- see
# src/pricing_intel/ledger.py / src/pricing_intel/match/sku_map.py) from a
# thread that never opened them, raising sqlite3.ProgrammingError that this
# file's own per-job try/except then silently turned into a job "error" (the
# cycle looked like it ran, actually did nothing).
#
# Three cooperating, entirely in-process guards close this -- none of them
# depend on the external cron's own cadence being correctly configured:
#
# 1. SCHEDULED_JOBS_MIN_INTERVAL_SECONDS -- a hard floor between the START of
#    one real run and the next. A caller (or attacker) looping this endpoint
#    gets a cheap 429 with Retry-After, checked on the event loop BEFORE the
#    lock/executor/any network I/O are ever touched.
# 2. _SCHEDULED_JOBS_LOCK -- a plain, non-reentrant threading.Lock, acquired
#    non-blocking. A second call that arrives while a run is still in flight
#    (an overlapping retry, a double-firing probe) gets an immediate 409,
#    never queued -- there is NEVER more than one real cycle running at a
#    time, so production_registry()'s lazy-singleton init (independently
#    hardened with its own lock too, see jobs/scheduled_jobs.py) can't race
#    either. The lock is released by the WORKER thread itself once
#    _run_scheduled_jobs_sync actually returns (success OR exception) -- NOT
#    by the async handler on a timeout -- so a genuinely wedged run (e.g. a
#    hung socket read with no library-level timeout) keeps rejecting new
#    calls with 409 instead of ever dispatching a second, overlapping real
#    run. Honest trade-off: Python cannot forcibly cancel a running thread,
#    so a truly stuck job stays stuck until the process restarts, but it can
#    never double the outbound traffic while stuck.
# 3. _SCHEDULED_JOBS_EXECUTOR -- a DEDICATED ThreadPoolExecutor with exactly
#    one worker (NOT asyncio.to_thread's shared default pool, which also
#    backs /api/jobs and /api/demo-scan). Every real run of this endpoint
#    therefore always executes on the SAME OS thread for the life of the
#    process -- default_ledger()/default_sku_map()'s cached sqlite3
#    connections get bound once, by this endpoint, to that one thread, and
#    are never touched from a second thread by a LATER call to this same
#    endpoint. It also means a slow run-scheduled call can never starve
#    /api/jobs or /api/demo-scan's shared pool of workers.
#    SCHEDULED_JOBS_TIMEOUT_SECONDS bounds how long the CALLER waits (via
#    asyncio.wait_for) -- the caller always gets an answer within that
#    window, even when the underlying thread does not.


def _positive_int_env(name: str, default: int) -> int:
    """Same convention as ``webapp.security._int_env``, duplicated locally so
    this module doesn't reach into that module's private helper. Falls back
    to ``default`` on anything unparsable or <= 0 -- a zero/negative interval
    or timeout would silently defeat the guard it configures."""
    try:
        value = int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


SCHEDULED_JOBS_MIN_INTERVAL_SECONDS = _positive_int_env("LINCHPIN_SCHEDULED_MIN_INTERVAL_SECONDS", 300)
SCHEDULED_JOBS_TIMEOUT_SECONDS = _positive_int_env("LINCHPIN_SCHEDULED_JOB_TIMEOUT_SECONDS", 900)

_SCHEDULED_JOBS_LOCK = threading.Lock()
_SCHEDULED_JOBS_LAST_STARTED_AT: float | None = None  # time.monotonic() of the last ACCEPTED run's start
_SCHEDULED_JOBS_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="scheduled-jobs")


@app.post(
    "/api/jobs/run-scheduled",
    dependencies=[Depends(security.rate_limit), Depends(security.require_api_key)],
)
async def api_run_scheduled_jobs() -> dict:
    """The cron-triggered entry point for ``jobs.scheduler.JobRegistry`` (F0,
    PR-3) -- see ``jobs/scheduled_jobs.py``'s module docstring for the full
    "why an HTTP endpoint, not a BackgroundScheduler" rationale. An external
    scheduler (a GitHub Actions cron workflow, added separately) is expected
    to POST here on a cadence -- see ``jobs.price_monitor.DEFAULT_CADENCE_HOURS``
    / ``jobs.price_watch.DEFAULT_CADENCE_HOURS`` (4h each) for the intended
    pace.

    Gated the same as every other mutating endpoint in this file
    (require_api_key + rate_limit, as FastAPI ``dependencies=`` -- both run
    BEFORE this handler's body, so an unauthenticated caller who
    guesses/brute-forces this path never triggers any network activity or
    cost). On top of that, this endpoint is ALSO self-throttling in-process
    (fix round 1, see the comment block above): a minimum-interval floor
    (429 + Retry-After) and a non-blocking concurrency lock (409) reject a
    looping/overlapping caller before any outbound HTTP or job work happens
    -- safety no longer depends entirely on the external cron's own cadence
    being correctly configured.

    See :func:`_run_scheduled_jobs_sync` for the actual work; this handler
    offloads it to a DEDICATED single-worker executor (never the shared
    ``asyncio.to_thread`` pool /api/jobs and /api/demo-scan use) so a real
    run's outbound HTTP calls never block the single WEB_CONCURRENCY=1 event
    loop, never starve those other endpoints' shared pool, and always land
    on the same OS thread run after run.
    """
    global _SCHEDULED_JOBS_LAST_STARTED_AT

    now = time.monotonic()
    last_started_at = _SCHEDULED_JOBS_LAST_STARTED_AT
    if last_started_at is not None:
        elapsed = now - last_started_at
        if elapsed < SCHEDULED_JOBS_MIN_INTERVAL_SECONDS:
            retry_after = max(1, int(SCHEDULED_JOBS_MIN_INTERVAL_SECONDS - elapsed))
            raise HTTPException(
                status_code=429,
                detail=(
                    f"run-scheduled called too soon; minimum interval is "
                    f"{SCHEDULED_JOBS_MIN_INTERVAL_SECONDS}s between runs"
                ),
                headers={"Retry-After": str(retry_after)},
            )

    if not _SCHEDULED_JOBS_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="a scheduled job run is already in progress")

    _SCHEDULED_JOBS_LAST_STARTED_AT = now  # only accepted (lock-held) runs count toward the interval floor

    def _run_and_release() -> dict:
        try:
            return _run_scheduled_jobs_sync()
        finally:
            _SCHEDULED_JOBS_LOCK.release()

    loop = asyncio.get_running_loop()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(_SCHEDULED_JOBS_EXECUTOR, _run_and_release),
            timeout=SCHEDULED_JOBS_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        # The lock is intentionally NOT released here -- see guard #2 above.
        raise HTTPException(
            status_code=504,
            detail=(
                f"scheduled job run exceeded the {SCHEDULED_JOBS_TIMEOUT_SECONDS}s timeout; "
                "it continues running in the background and will release its lock when it finishes"
            ),
        ) from None


_METRICS_LABEL_RE = re.compile(r"[^\w.\- ]")
_METRICS_LABEL_MAX_LEN = 60
_METRICS_MAX_BUCKETS = 25  # beyond this many distinct labels, fold the rest into "other"


def _metrics_label(value: object) -> str:
    """A caller-controlled field (source/status/dataset) reduced to a safe,
    length-capped bucket label - never a non-string/unhashable value (which
    would crash a dict-keying aggregation), and never PII-shaped text
    surviving verbatim (an uploaded filename that happens to be an email
    address, e.g., loses its '@' and most punctuation here), unlike a plain
    `.get(...) or "unknown"` on unvalidated JSONL content."""
    if not isinstance(value, str) or not value.strip():
        return "unknown"
    cleaned = _METRICS_LABEL_RE.sub("", value).strip()
    return (cleaned or "unknown")[:_METRICS_LABEL_MAX_LEN]


def _metrics_bump(bucket: dict[str, int], label: str) -> None:
    """Increment ``bucket[label]``, folding a label beyond ``_METRICS_MAX_BUCKETS``
    distinct keys into "other" - caller-controlled labels (an arbitrary
    upload filename or a scripted /api/leads "source" value) must not let an
    attacker inflate the response with unbounded, ever-growing keys."""
    if label not in bucket and len(bucket) >= _METRICS_MAX_BUCKETS:
        label = "other"
    bucket[label] = bucket.get(label, 0) + 1


@app.get("/api/metrics", dependencies=[Depends(security.rate_limit), Depends(security.require_api_key)])
def api_metrics() -> dict:
    """Aggregate, PII-free counts from the lead-capture telemetry (leads.jsonl) -
    internal tooling for the operator (E8), not for public consumption: gated
    behind LINCHPIN_API_KEY, same as POST /api/jobs (closed when unset since
    2026-11-14; LINCHPIN_ALLOW_OPEN_API opens it for local/dev use). Never returns a raw email or any other
    per-lead identifying value - only counts and small, sanitized, count-capped
    labeled buckets (see _metrics_label/_metrics_bump) - leads.jsonl's "source"
    and "dataset" fields are caller-controlled (a scripted /api/leads POST, or
    an uploaded file's own name on /api/demo-scan) and must never be trusted to
    already be safe, short, or non-PII-shaped by the time they reach this
    endpoint. leads.jsonl is the only operational telemetry stream in the
    codebase; there is nothing (yet) to report about commercial-package runs,
    which aren't logged anywhere. A line that is malformed JSON, or valid JSON
    that isn't an object, is skipped rather than crashing the request."""
    total = 0
    emails: set[str] = set()
    by_source: dict[str, int] = {}
    demo_scan_status: dict[str, int] = {}
    demo_scan_dataset: dict[str, int] = {}
    if LEADS_FILE.exists():
        for line in LEADS_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            total += 1
            email = rec.get("email")
            if isinstance(email, str) and email.strip():
                emails.add(email.strip().lower())
            source = _metrics_label(rec.get("source"))
            _metrics_bump(by_source, source)
            if source == "demo-scan":
                _metrics_bump(demo_scan_status, _metrics_label(rec.get("status")))
                _metrics_bump(demo_scan_dataset, _metrics_label(rec.get("dataset")))
    return {
        "leads": {
            "total_captures": total,
            "unique_emails": len(emails),
            "by_source": by_source,
        },
        "demo_scan": {
            "total_runs": by_source.get("demo-scan", 0),
            "by_status": demo_scan_status,
            "by_dataset": demo_scan_dataset,
        },
        # Capability runs (scm_agent/metrics.py). Answers the question leads.jsonl
        # cannot: which tool ran, how it ended, how long it took. In particular
        # `qa_failed` -- the gate that vetoes deliverables was previously uncounted,
        # so it going quiet was indistinguishable from it never being needed.
        # Volatile and per-worker; the payload says so in its own `scope` field.
        "capabilities": metrics.snapshot(),
    }


# ---- Control Tower (Linchpin 3.0 PR-7, plan S5): GET /api/events + ----------
# ---- POST /api/approvals/{id} + GET /tower ----------------------------------

_EVENTS_DEFAULT_LIMIT = 100
_EVENTS_MAX_LIMIT = 500
_APPROVED_BY_RE = re.compile(r"[^\w\s.,@\-]")
_APPROVED_BY_MAX_LEN = 80
APPROVAL_CLOCK: Callable[[], float] = time.time


def _approval_signing_ready() -> bool:
    return bool(os.environ.get("LINCHPIN_APPROVAL_SECRET", "").strip()) or unsigned_approvals_allowed()


def _record_lifecycle_dict(
    record: AutonomyRecord | None,
    now: float,
    person: Principal | None,
) -> dict | None:
    if record is None:
        return None
    target = (record.payload or {}).get("changeset", {}).get("target") if record.is_writeback else None
    store = WRITEBACK_STORES.get(target) if target else None
    signing_ok = _approval_signing_ready() if record.is_writeback else None
    return record.review_snapshot(
        now,
        store=store,
        signer=person if record.is_writeback else None,
        signing_configured=signing_ok,
    ).to_dict()


def _event_to_dict(event: Event) -> dict:
    d = asdict(event)
    d["ts"] = event.ts.isoformat()
    return d


def _autonomy_record_to_dict(record: AutonomyRecord) -> dict:
    d = asdict(record)
    d["created_at"] = record.created_at.isoformat()
    d["acknowledged_at"] = record.acknowledged_at.isoformat() if record.acknowledged_at else None
    d["expires_at"] = record.expires_at.isoformat() if record.expires_at else None
    return d


def _promotion_record_to_dict(record: PromotionRecord) -> dict:
    d = asdict(record)
    d["created_at"] = record.created_at.isoformat()
    d["resolved_at"] = record.resolved_at.isoformat() if record.resolved_at else None
    return d


_NAMED_PERSON_REQUIRED = (
    "firmar una escritura exige una persona autenticada (cabeceras de identidad de un proxy que ya hizo "
    "OIDC, LINCHPIN_TRUSTED_IDENTITY_HEADERS=1); la clave API identifica un despliegue, no a una persona"
)


def register_writeback_store(target: str, store: object) -> None:
    """Registra el conector con el que la web aplica los pendientes firmados de ``target``."""
    WRITEBACK_STORES[target] = store


#: Lo que se acepta como id de una persona: usuarios, correos y ``sub`` de OIDC (``auth0|123``).
#: Un id con marcado, espacios o de largo arbitrario no se corrige: no es una persona nombrada.
_PERSON_ID_RE = re.compile(r"[\w.@+|:\-]{1,128}")


def _named_person(request: Request) -> Principal | None:
    """La persona autenticada de la request, o None. Solo cuenta la identidad que trajo el proxy de
    identidad (cabeceras de confianza): un servicio (la clave API) o un anonimo no son una persona
    nombrada. ``webapp/principal.py`` es el unico lugar que decide quien es alguien."""
    who = getattr(request.state, "principal", None)
    if who is None or who.kind != PRINCIPAL_HUMAN or who.id == principal_identity.ANONYMOUS_ID:
        return None
    if (who.attributes or {}).get("source") != "trusted_headers":
        return None
    return who if _PERSON_ID_RE.fullmatch(who.id) else None


def _refuse_cross_site(request: Request) -> None:
    """403 si el navegador dice que el pedido viene de otro sitio (``Sec-Fetch-Site``). Detras de un
    proxy de identidad, una pagina ajena podria hacer que el navegador de alguien firme o vete con la
    identidad de esa persona: el proxy le pone las cabeceras a todo lo que pasa. Un cliente que no es
    navegador no manda la cabecera y no se ve afectado."""
    if request.headers.get("sec-fetch-site", "").strip().lower() in ("cross-site", "same-site"):
        raise HTTPException(status_code=403, detail="pedido desde otro sitio: firmar o vetar se hace desde Kern")


def _clean_name(declared: str) -> str:
    return _APPROVED_BY_RE.sub("", declared)[:_APPROVED_BY_MAX_LEN].strip() or "operator"


def _approve_writeback(
    ledger: AutonomyLedger,
    approval_id: str,
    record: AutonomyRecord,
    person: Principal | None,
    *,
    now: float,
):
    if person is None:
        raise HTTPException(
            status_code=403,
            detail=_NAMED_PERSON_REQUIRED,
            headers={"X-Kern-Reason-Code": "named_person_required"},
        )
    if record.status not in (STATUS_PENDING, STATUS_APPLYING):
        raise HTTPException(
            status_code=409,
            detail=f"approval {approval_id} no esta pendiente (status={record.status})",
            headers={"X-Kern-Reason-Code": "not_pending"},
        )
    target = record.payload["changeset"]["target"]
    store = WRITEBACK_STORES.get(target)
    if store is None:
        raise HTTPException(
            status_code=503,
            detail=f"no hay conector de escritura registrado para {target!r}: registrarlo es parte del "
            "despliegue (webapp.app.register_writeback_store)",
            headers={"X-Kern-Reason-Code": "connector_not_registered"},
        )
    try:
        return approve_pending_writeback(ledger, approval_id, store, signer=person, now=now)
    except KeyError as exc:
        raise HTTPException(
            status_code=404,
            detail=f"unknown approval id: {approval_id}",
            headers={"X-Kern-Reason-Code": "not_found"},
        ) from exc
    except ApprovalSecretNotConfigured as exc:
        raise HTTPException(
            status_code=503,
            detail=str(exc),
            headers={"X-Kern-Reason-Code": "secret_not_configured"},
        ) from exc
    except (WritebackRefused, ValueError) as exc:
        code = getattr(exc, "reason_code", "precondition_failed")
        raise HTTPException(
            status_code=409,
            detail=str(exc),
            headers={"X-Kern-Reason-Code": str(code)},
        ) from exc


@app.get("/api/events", dependencies=[Depends(security.rate_limit)])
def api_events(
    limit: int = Query(_EVENTS_DEFAULT_LIMIT, ge=1, le=_EVENTS_MAX_LIMIT),
    event_type: str | None = Query(None, description="Filter to one Event.type, e.g. stock_below_rop"),
) -> dict:
    """Recent Control Tower events (scm_agent.events.EventLedger) -- the most
    recent `limit` rows (optionally filtered to one type), oldest-first.
    Windowed (EventLedger.list_recent), never an unbounded dump of an
    ever-growing table. Powers the /tower page's "eventos de hoy" feed
    (client-side fetch) and is read-only, same auth level as /api/portfolio."""
    ledger = _get_event_ledger()
    try:
        recent = ledger.list_recent(event_type=event_type, limit=limit)
    finally:
        ledger.close()
    return {"events": [_event_to_dict(e) for e in recent], "count": len(recent)}


@app.get(
    "/api/approvals/{approval_id}",
    dependencies=[Depends(security.rate_limit), Depends(security.require_api_key)],
)
def api_get_approval(approval_id: str, request: Request) -> dict:
    """Authoritative T2 approval state and exact guard-evaluated lifecycle projection."""
    now = APPROVAL_CLOCK()
    person = _named_person(request)
    ledger = _get_autonomy_ledger()
    try:
        record = ledger.get(approval_id)
        if record is None:
            raise HTTPException(
                status_code=404,
                detail=f"unknown approval id: {approval_id}",
                headers={"X-Kern-Reason-Code": "not_found"},
            )
    finally:
        ledger.close()
    return {
        "record": _autonomy_record_to_dict(record),
        "lifecycle": _record_lifecycle_dict(record, now, person),
    }


@app.post(
    "/api/approvals/{approval_id}",
    dependencies=[Depends(security.rate_limit), Depends(security.require_api_key)],
)
def api_approve_pending(
    approval_id: str,
    request: Request,
    approved_by: str = Query(
        "operator",
        description="Who is completing an ANALYSIS approval (audit trail). Ignored when the request carries "
        "an authenticated person, and never accepted as the signature on a write.",
    ),
) -> dict:
    """The one-click T2 approval endpoint."""
    _refuse_cross_site(request)
    now = APPROVAL_CLOCK()
    moment = datetime.fromtimestamp(now, tz=timezone.utc)
    person = _named_person(request)
    ledger = _get_autonomy_ledger()
    try:
        existing = ledger.get(approval_id)
        if existing is None:
            raise HTTPException(
                status_code=404,
                detail=f"unknown approval id: {approval_id}",
                headers={"X-Kern-Reason-Code": "not_found"},
            )
        if existing.is_writeback:
            outcome = _approve_writeback(ledger, approval_id, existing, person, now=now)
        else:
            clean_by = person.id if person else _clean_name(approved_by)
            try:
                outcome = acknowledge_pending(ledger, approval_id, clean_by, now=moment)
            except KeyError as exc:
                raise HTTPException(
                    status_code=404,
                    detail=f"unknown approval id: {approval_id}",
                    headers={"X-Kern-Reason-Code": "not_found"},
                ) from exc
            except ValueError as exc:
                raise HTTPException(
                    status_code=409,
                    detail=str(exc),
                    headers={"X-Kern-Reason-Code": "precondition_failed"},
                ) from exc
        record = ledger.get(approval_id)
    finally:
        ledger.close()
    return {
        "status": outcome.status,
        "summary": outcome.summary,
        "record": _autonomy_record_to_dict(record) if record is not None else None,
        "lifecycle": _record_lifecycle_dict(record, now, person),
    }


@app.post(
    "/api/approvals/{approval_id}/open",
    dependencies=[Depends(security.rate_limit), Depends(security.require_api_key)],
)
def api_open_pending(approval_id: str, request: Request) -> dict:
    """The authenticated person opens a pending WRITE to review it."""
    _refuse_cross_site(request)
    now = APPROVAL_CLOCK()
    person = _named_person(request)
    if person is None:
        raise HTTPException(
            status_code=403,
            detail=_NAMED_PERSON_REQUIRED,
            headers={"X-Kern-Reason-Code": "named_person_required"},
        )
    ledger = _get_autonomy_ledger()
    try:
        try:
            record = open_pending_writeback(ledger, approval_id, person.id, now=now)
        except KeyError as exc:
            raise HTTPException(
                status_code=404,
                detail=f"unknown approval id: {approval_id}",
                headers={"X-Kern-Reason-Code": "not_found"},
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=409,
                detail=str(exc),
                headers={"X-Kern-Reason-Code": "precondition_failed"},
            ) from exc
    finally:
        ledger.close()
    return {
        "opened_by": person.id,
        "min_review_seconds": record.payload.get("min_review_seconds", 0.0),
        "record": _autonomy_record_to_dict(record),
        "lifecycle": _record_lifecycle_dict(record, now, person),
    }


@app.post(
    "/api/approvals/{approval_id}/reject",
    dependencies=[Depends(security.rate_limit), Depends(security.require_api_key)],
)
def api_reject_pending(
    approval_id: str,
    request: Request,
    rejected_by: str = Query("operator", description="Who is stopping it, when no authenticated person is present"),
    reason: str = Query("", max_length=500, description="Why it was stopped (shown to whoever calibrates the band)"),
) -> dict:
    """Veto a pending item, analysis or write (scm_agent.autonomy.reject_pending)."""
    _refuse_cross_site(request)
    now = APPROVAL_CLOCK()
    person = _named_person(request)
    clean_by = person.id if person else f"sin autenticar: {_clean_name(rejected_by)}"
    ledger = _get_autonomy_ledger()
    try:
        try:
            record = reject_pending(ledger, approval_id, rejected_by=clean_by, reason=reason.strip(), now=now)
        except KeyError as exc:
            raise HTTPException(
                status_code=404,
                detail=f"unknown approval id: {approval_id}",
                headers={"X-Kern-Reason-Code": "not_found"},
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=409,
                detail=str(exc),
                headers={"X-Kern-Reason-Code": "precondition_failed"},
            ) from exc
    finally:
        ledger.close()
    return {
        "status": "rejected",
        "record": _autonomy_record_to_dict(record),
        "lifecycle": _record_lifecycle_dict(record, now, person),
    }


@app.post(
    "/api/promotions/{promotion_id}/approve",
    dependencies=[Depends(security.rate_limit), Depends(security.require_api_key)],
)
def api_approve_promotion(
    promotion_id: str,
    request: Request,
    approved_by: str = Query(
        "operator",
        description="Who is approving this promotion (audit trail). Ignored when the request carries an "
        "authenticated person.",
    ),
) -> dict:
    """The human sign-off Golden Rule 11 requires for a T2->T1 autonomy
    promotion (Linchpin 3.0 PR-9): complete a PENDING
    scm_agent.autonomy_promotion.PromotionRecord via approve_promotion() --
    the SAME function PR-9 built specifically for this endpoint, not a
    second, parallel approval mechanism. This is what actually mutates
    config/event_routing.yaml's autonomy_tier for subsequent events of that
    type.

    Gated the same as POST /api/approvals/{id} (require_api_key + rate_limit
    -- this mutates a config file on disk, not just an in-memory ledger row).
    An unknown id is a 404; an id that is not currently pending, OR whose
    proposal's expected from_tier no longer matches the file's current tier
    (config moved since the proposal was created), is a 409 -- all loud,
    actionable failures, never a silent no-op. A deployment with no
    LINCHPIN_APPROVAL_SECRET is a 503 naming the variable: nosilo_core.writeback
    refuses an approval it cannot sign, and the promotion stays pending.

    A promotion decides what later skips the signing queue, so the name on it
    is the authenticated person when the request carries one; the declared
    ``approved_by`` is kept only for deployments without an identity proxy.
    """
    _refuse_cross_site(request)
    now = APPROVAL_CLOCK()
    person = _named_person(request)
    clean_by = person.id if person else _clean_name(approved_by)
    ledger = _get_promotion_ledger()
    try:
        try:
            outcome = approve_promotion(ledger, promotion_id, clean_by, routing_path=EVENT_ROUTING_PATH, now=now)
        except KeyError as exc:
            raise HTTPException(
                status_code=404,
                detail=f"unknown promotion id: {promotion_id}",
                headers={"X-Kern-Reason-Code": "not_found"},
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=409,
                detail=str(exc),
                headers={"X-Kern-Reason-Code": "precondition_failed"},
            ) from exc
        except ApprovalSecretNotConfigured as exc:
            raise HTTPException(
                status_code=503,
                detail=str(exc),
                headers={"X-Kern-Reason-Code": "secret_not_configured"},
            ) from exc
        record = ledger.get(promotion_id)
    finally:
        ledger.close()
    return {
        "status": outcome.status,
        "summary": outcome.summary,
        "record": _promotion_record_to_dict(record) if record is not None else None,
        "lifecycle": record.lifecycle().to_dict() if record is not None else None,
    }


@app.post(
    "/api/promotions/{promotion_id}/reject",
    dependencies=[Depends(security.rate_limit), Depends(security.require_api_key)],
)
def api_reject_promotion(
    promotion_id: str,
    request: Request,
    rejected_by: str = Query("operator", description="Who is rejecting this promotion (audit trail)"),
) -> dict:
    """Reject a PENDING T2->T1 autonomy promotion (Linchpin 3.0 PR-9)."""
    _refuse_cross_site(request)
    now = APPROVAL_CLOCK()
    moment = datetime.fromtimestamp(now, tz=timezone.utc)
    person = _named_person(request)
    clean_by = person.id if person else _clean_name(rejected_by)
    ledger = _get_promotion_ledger()
    try:
        try:
            record = reject_promotion(ledger, promotion_id, clean_by, now=moment)
        except KeyError as exc:
            raise HTTPException(
                status_code=404,
                detail=f"unknown promotion id: {promotion_id}",
                headers={"X-Kern-Reason-Code": "not_found"},
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=409,
                detail=str(exc),
                headers={"X-Kern-Reason-Code": "precondition_failed"},
            ) from exc
    finally:
        ledger.close()
    return {
        "status": "rejected",
        "record": _promotion_record_to_dict(record),
        "lifecycle": record.lifecycle().to_dict(),
    }


@app.get("/tower")
def tower_page(request: Request) -> HTMLResponse:
    """The Control Tower dashboard tab (Linchpin 3.0 PR-7, plan S5)."""
    now = APPROVAL_CLOCK()
    moment = datetime.fromtimestamp(now, tz=timezone.utc)
    autonomy_ledger = _get_autonomy_ledger()
    try:
        records = autonomy_ledger.list_all()
    finally:
        autonomy_ledger.close()
    t1 = [r for r in records if r.status == STATUS_AUTO_EXECUTED][-T1_DISPLAY_LIMIT:]
    t2 = [r for r in records if r.status == STATUS_PENDING and not r.is_expired(moment)]

    promotion_ledger = _get_promotion_ledger()
    try:
        promotions = promotion_ledger.list_pending()
    finally:
        promotion_ledger.close()

    return HTMLResponse(render_tower_html(
        t1_records=t1, t2_records=t2, promotion_records=promotions,
        show_write_details=_named_person(request) is not None,
        now=now,
    ))


@app.get("/pricing")
def pricing_page() -> HTMLResponse:
    """The Pricing dashboard tab (Linchpin 3.0 PR-13, plan sections 6.11/9):
    position matrix summary, freshness and quarantine rate. No persisted
    "last run" store exists yet (a PriceIntelReport lives only for one
    jobs.price_intelligence.run() call, via the CLI or the registered agent
    tool) -- this route renders the honest empty state, the exact precedent
    /tower already sets for its own not-yet-wired A4 section (webapp/
    pricing_page.py's own docstring). No number is ever fabricated here."""
    return HTMLResponse(render_pricing_html())


def _warehouse_params(
    building_w: float, building_d: float, height: float, levels: int,
    modules: int, aisle_width: float, docks: int, gates: int, yard_depth: float,
) -> dict:
    return {
        "building": {"width_m": building_w, "depth_m": building_d, "height_m": height, "levels": levels},
        "racks": {"modules": modules, "aisle_width_m": aisle_width},
        "docks": {"count": docks, "face": "south"},
        "gates": {"count": gates},
        "yard_depth_m": yard_depth,
    }


@app.get("/api/warehouse")
def api_warehouse(
    building_w: float = Query(80.0, gt=0, le=1000),
    building_d: float = Query(80.0, gt=0, le=1000),
    height: float = Query(12.0, gt=0, le=100),
    levels: int = Query(4, ge=1, le=20),
    modules: int = Query(6, ge=1, le=500),
    aisle_width: float = Query(3.5, gt=0, le=20),
    docks: int = Query(8, ge=1, le=500),
    gates: int = Query(2, ge=1, le=100),
    yard_depth: float = Query(40.0, ge=0, le=500),
) -> dict:
    params = _warehouse_params(building_w, building_d, height, levels, modules, aisle_width, docks, gates, yard_depth)
    layout = generate_layout(params)
    issues = validate_layout(layout)
    if issues:
        raise HTTPException(status_code=400, detail={"qa_issues": issues})
    return layout.to_dict()


@app.get("/warehouse")
def warehouse_page(
    building_w: float = Query(80.0, gt=0, le=1000),
    building_d: float = Query(80.0, gt=0, le=1000),
    height: float = Query(12.0, gt=0, le=100),
    levels: int = Query(4, ge=1, le=20),
    modules: int = Query(6, ge=1, le=500),
    aisle_width: float = Query(3.5, gt=0, le=20),
    docks: int = Query(8, ge=1, le=500),
    gates: int = Query(2, ge=1, le=100),
    yard_depth: float = Query(40.0, ge=0, le=500),
) -> HTMLResponse:
    params = _warehouse_params(building_w, building_d, height, levels, modules, aisle_width, docks, gates, yard_depth)
    return HTMLResponse(to_html(generate_layout(params)))


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/console")
def console() -> FileResponse:
    """The live agent console — a thin UI over POST /api/jobs."""
    return FileResponse(STATIC_DIR / "prototype" / "index.html")


@app.get("/demo")
def demo_page() -> FileResponse:
    """Lead-gated self-serve demo: capture an email, then upload data or use the
    bundled sample dataset and see what the engine recommends."""
    return FileResponse(STATIC_DIR / "demo" / "index.html")


@app.get("/demo/en")
def demo_page_en() -> FileResponse:
    """English locale of /demo. Same HTML; the page reads the path and switches copy."""
    return FileResponse(STATIC_DIR / "demo" / "index.html")


@app.get("/operator")
def operator_portfolio() -> FileResponse:
    """The Operator Portfolio — renders documentation/operator/*.md as a web page."""
    return FileResponse(STATIC_DIR / "operator" / "index.html")


@app.get("/decisiones")
def decisiones_page() -> FileResponse:
    """The decision-support page — friendly guardrail calculators for the operator."""
    return FileResponse(STATIC_DIR / "decisiones" / "index.html")


@app.get("/cockpit")
def cockpit_page() -> FileResponse:
    """The Decision Cockpit page - a thin UI over /api/cockpit/* (webapp/cockpit.py)."""
    return FileResponse(STATIC_DIR / "cockpit" / "index.html")


@app.get("/paquetes")
def paquetes_index() -> HTMLResponse:
    """The 7-package sales grid — structured data from webapp/offers.py, CTAs
    degrade to mailto when Stripe/Calendly env vars are not configured."""
    return HTMLResponse(render_index_html(OFFERS, get_operator_profile()))


@app.get("/paquetes/{slug}")
def paquetes_offer(slug: str) -> HTMLResponse:
    """One-pager for a single package: fetches its real documentation/paquetes/*.md
    client-side (mounted at /paquetes-docs) and renders it with marked.js — same
    proven pattern as /operator, no server-side markdown dependency needed."""
    offer = get_offer(slug)
    if offer is None:
        raise HTTPException(status_code=404, detail="unknown package")
    return HTMLResponse(render_offer_html(offer, get_operator_profile()))


@app.get("/stocky-alternative")
def stocky_alternative_page() -> HTMLResponse:
    """SEO/conversion landing page for the "stocky alternative" search wave --
    Shopify delisted Stocky from the App Store Feb 2026 and shuts it down
    2026-08-31. Points at the two packages that actually replace Stocky's
    forecasting/reorder-point/PO-suggestion job (see
    webapp/stocky_alternative_page.py's module docstring)."""
    offer_starter = get_offer("starter-fundamentos")
    offer_diagnostico = get_offer("diagnostico-arranque")
    assert offer_starter is not None and offer_diagnostico is not None, (
        "starter-fundamentos/diagnostico-arranque must exist in webapp.offers.OFFERS"
    )
    return HTMLResponse(render_stocky_alternative_html(offer_starter, offer_diagnostico))


# --------------------------------------------------------------------------- #
# GEO blog. Spec: docs/superpowers/specs/2026-08-25-blog-geo-i18n-design.md
#
# Slugs are globally unique and language is a field on the post, never a path
# prefix -- that is what keeps this from being a site-wide i18n rewrite. The
# ".md" route exists for AI crawlers that would rather read the source than
# un-render our HTML.
# --------------------------------------------------------------------------- #

@app.get("/blog")
def blog_index_es() -> HTMLResponse:
    """Spanish index. Default human entry point, matching /paquetes."""
    return HTMLResponse(render_blog_index_html("es", posts_for_lang("es")))


@app.get("/blog/en")
def blog_index_en() -> HTMLResponse:
    """English index. Matches the Stocky / one-plan ICP."""
    return HTMLResponse(render_blog_index_html("en", posts_for_lang("en")))


@app.get("/blog/{slug}.md")
def blog_article_markdown(slug: str) -> Response:
    """Raw source for AI crawlers. The slug is matched against the loaded set,
    so a traversal string simply fails to match: no caller-supplied text ever
    reaches the filesystem."""
    post = post_by_slug(slug)
    if post is None:
        raise HTTPException(status_code=404, detail="not found")
    return Response(
        content=post.path.read_bytes(),
        media_type="text/markdown; charset=utf-8",
    )


@app.get("/blog/{slug}")
def blog_article(slug: str) -> HTMLResponse:
    """SSR article: answer block first, JSON-LD, hreflang pair, one CTA."""
    post = post_by_slug(slug)
    if post is None:
        raise HTTPException(status_code=404, detail="not found")
    return HTMLResponse(render_blog_article_html(post))


@app.get("/robots.txt")
def robots_txt() -> PlainTextResponse:
    return PlainTextResponse(build_robots_txt())


@app.get("/sitemap.xml")
def sitemap_xml() -> Response:
    return Response(content=build_sitemap_xml(), media_type="application/xml")


@app.get("/llms.txt")
def llms_txt() -> PlainTextResponse:
    """English machine index -- the AI default, same reason x-default is EN."""
    return PlainTextResponse(build_llms_txt("en"))


@app.get("/llms.es.txt")
def llms_txt_es() -> PlainTextResponse:
    return PlainTextResponse(build_llms_txt("es"))


@app.get("/one-plan")
def one_plan_page() -> HTMLResponse:
    """English AU/NZ agency landing page. Positions Kern as a fractional
    planning team that works demand, stock, purchasing and pricing as a single
    plan. CTAs into the SAME two real offers the stocky page uses -- no new
    pricing is authored on the page (see webapp/one_plan_page.py's docstring for
    the banned-words + fractional-team-economics guardrails)."""
    offer_starter = get_offer("starter-fundamentos")
    offer_diagnostico = get_offer("diagnostico-arranque")
    assert offer_starter is not None and offer_diagnostico is not None, (
        "starter-fundamentos/diagnostico-arranque must exist in webapp.offers.OFFERS"
    )
    return HTMLResponse(render_one_plan_html(offer_starter, offer_diagnostico))


@app.get("/how-it-works")
def how_it_works_page() -> HTMLResponse:
    """Internal/onboarding page explaining how Kern works -- see
    webapp/how_it_works_page.py's module docstring. Fully static (no request
    params): every number it shows is curated at write time against the
    actual code, not computed per-request."""
    return HTMLResponse(render_how_it_works_html())


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
# Read-only markdown source for the Operator Portfolio page (single source of truth).
app.mount("/operator-docs", StaticFiles(directory=str(OPERATOR_DOCS_DIR), check_dir=False), name="operator-docs")
# Read-only markdown source for the sales one-pagers (single source of truth).
app.mount("/paquetes-docs", StaticFiles(directory=str(PAQUETES_DOCS_DIR), check_dir=False), name="paquetes-docs")
app.mount("/jobs-output", StaticFiles(directory=str(JOBS_OUTPUT_DIR)), name="jobs-output")
