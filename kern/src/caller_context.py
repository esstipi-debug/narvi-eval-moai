"""Whether this run was asked for by an anonymous caller, for code that must not act on its behalf.

Plan ``specs/003-frontera-determinista/plan.md``, pending P-16, closed by the user's decision on
2026-11-14 ("Negarlo sin clave"). With no API key configured, ``POST /api/jobs`` is anyone's;
P-15 already keeps such a run off the server's own connections. This keeps it from leaving a
persistent server-side approval behind -- today, a competitor site's approval in
``config/sites/`` (``src/pricing_intel/acquire/auto_approve.py``), which the scheduled watch
cycle then reads as the operator's own decision.

A context variable, not a parameter. A parameter has to be threaded by every path that
reaches the write, and the path that forgets it writes; this holds for whatever runs inside
the run. The orchestrator marks the run (``scm_agent/orchestrator.py``, ``server_writes``);
the write itself refuses (:func:`refuse_write_if_anonymous`), so the guard cannot be left
behind by a new caller. Like any ``ContextVar`` it does not follow a thread started inside the
run -- the writes it guards run in the run's own thread.

Since P-29 (2026-11-14, "Negarlo tambien") it also guards the operator's pricing state: a
homologation pair in the SKU map (``SkuMap.record``) and a price observation in the ledger
(``PriceLedger.append``), which the scheduled cycle and later runs read as the operator's own.
There the tools do not stop: an anonymous price run gets stores of its own
(``for_this_run()``), which these guards let through, and the guards are what catch a path
that still reaches the server's.

Stdlib only, and in ``src``: the write lives here, and ``src`` cannot import upward.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_ANONIMO: ContextVar[bool] = ContextVar("kern_anonymous_caller", default=False)

#: What lets the write through, in the refusal's words. Names the variables, never a value.
_CON_CLAVE = (
    "Set LINCHPIN_API_KEY (or KERN_API_KEY) on the server and send it in the X-API-Key header"
)


class AnonymousWriteRefused(Exception):
    """A persistent server-side write an anonymous run asked for, refused.

    Deliberately not a ``ValueError`` or an ``OSError``: callers on the way turn those into
    ``needs_data`` or swallow them, and this has to reach the orchestrator, which answers it
    with the same shape as an industry pack's veto (``reason`` / ``instead``).
    """

    def __init__(self, reason: str, instead: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.instead = instead


def is_anonymous() -> bool:
    """True inside a run that no API key vouched for."""
    return _ANONIMO.get()


@contextmanager
def anonymous_caller() -> Iterator[None]:
    """Mark everything that runs inside as asked for by an anonymous caller."""
    token = _ANONIMO.set(True)
    try:
        yield
    finally:
        _ANONIMO.reset(token)


def refuse_write_if_anonymous(what: str, *, alternative: str = "") -> None:
    """Raise :class:`AnonymousWriteRefused` when an anonymous run would persist ``what``.

    ``what`` says what would be written, for whom it would stay ("writing X's approval to this
    server's site registry"); ``alternative`` is the other way to get there, beyond the key.
    """
    if not is_anonymous():
        return
    instead = f"{_CON_CLAVE}, {alternative}." if alternative else f"{_CON_CLAVE}."
    raise AnonymousWriteRefused(
        reason=(
            f"{what}, and this server has no API key configured: an anonymous request cannot "
            "leave anything persistent on the server."
        ),
        instead=instead,
    )
