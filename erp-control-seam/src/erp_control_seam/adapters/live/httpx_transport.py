"""`Transport` over an `httpx.Client` the integrator configures (base URL, auth, timeouts).

Optional: install with `pip install erp-control-seam[live]`. The core never imports this module.

httpx failures are sorted by whether the request can have reached the ERP: a connection that was
never made (`ConnectError`, `ConnectTimeout`, `PoolTimeout`) is `request_sent=False`; anything after
the connection was made (`ReadTimeout`, `WriteTimeout`, a dropped connection) is `request_sent=True`.

Two settings are refused rather than trusted: a client that follows redirects (a write would be
repeated at another address, the token with it), and an answer longer than `max_response_bytes`,
which is read as a stream and cut off instead of being held whole in memory first.
"""

from __future__ import annotations

import httpx

from .jsonwire import MAX_JSON_CHARS
from .transport import HttpRequest, HttpResponse, TransportError

_NEVER_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
_MAYBE_SENT = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)
MAX_RESPONSE_BYTES = MAX_JSON_CHARS  # no answer the connectors read can be longer than the JSON they accept


class HttpxTransport:
    def __init__(self, client: httpx.Client, *, max_response_bytes: int = MAX_RESPONSE_BYTES) -> None:
        if client.follow_redirects:
            raise ValueError(
                "The httpx client must not follow redirects: a write would be sent again elsewhere, with its token."
            )
        self._client = client
        self._max_bytes = max_response_bytes

    def send(self, request: HttpRequest) -> HttpResponse:
        try:
            outgoing = self._client.build_request(
                request.method,
                request.path,
                params=dict(request.params),
                headers=dict(request.headers),
                content=request.body.encode("utf-8") if request.body is not None else None,
            )
            response = self._client.send(outgoing, stream=True)
            try:
                body = self._read_capped(response)
            finally:
                response.close()
            return HttpResponse(status=response.status_code, headers=dict(response.headers), body=body)
        except _NEVER_SENT as never:
            raise TransportError(f"{type(never).__name__}: {never}", request_sent=False) from never
        except (*_MAYBE_SENT, httpx.HTTPError) as maybe:  # anything else: it may have reached the ERP
            raise TransportError(f"{type(maybe).__name__}: {maybe}", request_sent=True) from maybe

    def _read_capped(self, response: httpx.Response) -> str:
        chunks: list[bytes] = []
        size = 0
        for chunk in response.iter_bytes():
            size += len(chunk)
            if size > self._max_bytes:
                raise TransportError(f"the answer is longer than {self._max_bytes} bytes; not read", request_sent=True)
            chunks.append(chunk)
        return b"".join(chunks).decode(response.encoding or "utf-8", errors="replace")
