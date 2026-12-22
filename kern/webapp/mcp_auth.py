"""Per-client key auth for the mounted MCP server (``webapp/mcp_server.py``).

Distinct from ``webapp/security.py``'s ``require_api_key``: that gates the
operator's own dashboard/``POST /api/jobs`` with ONE shared secret
(``LINCHPIN_API_KEY``). The MCP surface sells access to multiple distinct
paying clients (Phase A go-to-market), each needing their own revocable
credential - so it is gated by ``src.mcp_keys.McpKeyStore`` instead.

Rate limiting is identity-aware, via ``security.rate_limit``'s existing
sliding-window logic (not a second limiter): a request with a VALID key is
throttled by its own resolved client_name (bucket key ``"mcp:" + client_name``),
never by source IP - so one paying client's usage can't throttle (or be
throttled by) an unrelated dashboard user or a different MCP client sharing an
egress IP (NAT, a corporate proxy, ...). Only requests that fail auth (missing
or invalid key) fall back to the default per-IP bucket, since there is no
client identity yet to key by. Sharing one IP-keyed bucket across every caller
on a paid, multi-tenant surface - the naive "always rate-limit before auth"
approach - was an audited gap: two legitimate, distinct, already-authenticated
clients behind the same IP would throttle each other.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from fastapi import HTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from src.mcp_keys import REASON_EXPIRED, REASON_QUOTA_EXCEEDED, McpKeyStore
from webapp import security


class McpKeyAuthMiddleware(BaseHTTPMiddleware):
    """Requires a valid, active ``X-API-Key`` (issued via ``McpKeyStore.issue``)
    on every request to the mounted MCP app. On success, stashes the resolved
    client name on ``request.state.mcp_client_name`` for downstream logging.

    Takes a zero-arg ``key_store_getter`` rather than a fixed ``McpKeyStore``
    instance - resolved fresh on every request, the same "module global read at
    call time" pattern ``webapp/security.py`` already uses, so tests can swap in
    an in-memory store via ``monkeypatch`` without rebuilding the whole app.
    """

    def __init__(
        self,
        app,
        key_store_getter: Callable[[], McpKeyStore],
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        super().__init__(app)
        self._key_store_getter = key_store_getter
        self._custom_clock = clock

    async def dispatch(self, request: Request, call_next):
        presented = request.headers.get("x-api-key", "")
        store = self._key_store_getter()
        now = self._custom_clock() if self._custom_clock is not None else time.time()
        # Evaluate peek_client and check at one unified instant `now` to prevent
        # mid-request clock-tear between rate-limit bucketing and key validation.
        peeked_client = store.peek_client(presented, now=now)
        rate_limit_key = f"mcp:{peeked_client}" if peeked_client is not None else None

        try:
            security.check_rate_limit(
                request,
                key=rate_limit_key,
                now=now if self._custom_clock is not None else None,
            )
        except HTTPException as exc:
            hdrs = {**dict(exc.headers or {}), "X-Kern-Reason-Code": "rate_limit"}
            return JSONResponse(
                {"error": exc.detail, "reason": "rate_limit"},
                status_code=exc.status_code,
                headers=hdrs,
            )

        result = store.check(presented, now=now)
        client_name = result.client_name if result.allowed else None

        if not result.allowed:
            if result.reason == REASON_QUOTA_EXCEEDED:
                return JSONResponse(
                    {
                        "error": "API key quota exhausted",
                        "reason": result.reason,
                        "quota_requests": result.quota_requests,
                        "requests_used": result.requests_used,
                    },
                    status_code=429,
                    headers={"X-Kern-Reason-Code": result.reason},
                )
            detail = "API key expired" if result.reason == REASON_EXPIRED else "invalid or missing API key"
            return JSONResponse(
                {"error": detail, "reason": result.reason},
                status_code=401,
                headers={"X-Kern-Reason-Code": result.reason},
            )

        request.state.mcp_client_name = client_name
        response = await call_next(request)
        if result.remaining is not None:
            response.headers["X-MCP-Quota-Remaining"] = str(result.remaining)
        return response
