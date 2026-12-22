"""The HTTP seam a connector talks through, and what a failure of that seam means.

A connector never builds its own client: it is handed a `Transport` that is already pointed at the
ERP and already authenticated (OAuth, token-based auth, whatever the ERP uses). Tests hand it a
fake; production hands it `HttpxTransport` or anything else with `send`.

`TransportError.request_sent` is what the coordinator's safety hangs on:
  - False: the request never left (no connection was made). Nothing can have been written.
  - True: it may have reached the ERP (a timeout while waiting, a connection dropped mid-way).
    Whether the write landed is unknown.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class HttpRequest:
    method: str
    path: str
    params: Mapping[str, str] = field(default_factory=dict)
    headers: Mapping[str, str] = field(default_factory=dict)
    body: str | None = None


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str] = field(default_factory=dict)
    body: str = ""

    def header(self, name: str) -> str | None:
        wanted = name.lower()
        return next((value for key, value in self.headers.items() if key.lower() == wanted), None)


class TransportError(Exception):
    def __init__(self, detail: str, *, request_sent: bool) -> None:
        super().__init__(detail)
        self.detail = detail
        self.request_sent = request_sent


class Transport(Protocol):
    def send(self, request: HttpRequest) -> HttpResponse: ...
