"""What a network can do to a connector's requests, played over a fake ERP server.

- `lose_next_write()`: the server applies the next write and its answer never arrives.
- `stall_next_write()`: the next write times out before the server applies it; `land_stalled()`
  applies it later, as a write that was still in flight does.
- `fail_next_read()`: the next read answers 503.
- `unreachable_next()`: the next request never leaves (no connection was made).
"""

from __future__ import annotations

from typing import Protocol

from erp_control_seam.adapters.live.transport import HttpRequest, HttpResponse, TransportError


class FakeServer(Protocol):
    def handle(self, request: HttpRequest) -> HttpResponse: ...

    def is_write(self, request: HttpRequest) -> bool: ...


class FaultyTransport:
    def __init__(self, server: FakeServer) -> None:
        self.server = server
        self.sent: list[HttpRequest] = []
        self.stalled: HttpRequest | None = None
        self._lose = self._stall = self._fail_read = self._unreachable = self._unreachable_write = 0
        self._fail_read_after_write = False

    def lose_next_write(self) -> None:
        self._lose += 1

    def stall_next_write(self) -> None:
        self._stall += 1

    def fail_next_read(self) -> None:
        self._fail_read += 1

    def unreachable_next(self) -> None:
        self._unreachable += 1

    def unreachable_next_write(self) -> None:
        self._unreachable_write += 1

    def fail_the_read_after_the_next_write(self) -> None:
        self._fail_read_after_write = True

    def send(self, request: HttpRequest) -> HttpResponse:
        if self._unreachable or (self._unreachable_write and self.server.is_write(request)):
            if self._unreachable:
                self._unreachable -= 1
            else:
                self._unreachable_write -= 1
            raise TransportError("connection refused", request_sent=False)
        self.sent.append(request)
        if self.server.is_write(request):
            if self._fail_read_after_write:
                self._fail_read_after_write = False
                self._fail_read += 1
            if self._stall:
                self._stall -= 1
                self.stalled = request
                raise TransportError("timed out before the ERP committed", request_sent=True)
            if self._lose:
                self._lose -= 1
                self.server.handle(request)
                raise TransportError("timed out after the ERP committed", request_sent=True)
        elif self._fail_read:
            self._fail_read -= 1
            return HttpResponse(503, {"Content-Type": "application/json"}, '{"title": "Service Unavailable"}')
        return self.server.handle(request)

    def land_stalled(self) -> HttpResponse:
        request, self.stalled = self.stalled, None
        if request is None:
            raise AssertionError("no write is stalled")
        return self.server.handle(request)

    def writes(self) -> list[HttpRequest]:
        return [request for request in self.sent if self.server.is_write(request)]
