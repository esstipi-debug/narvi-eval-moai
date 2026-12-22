"""What an anonymous run keeps for itself, and how it goes away (pending P-29).

Plan ``specs/003-frontera-determinista/plan.md``, P-29 ("Negarlo tambien"). A run that no API
key vouched for (``src/caller_context.py``) homologates, observes and crawls into places of its
own -- ``SkuMap.for_this_run``, ``PriceLedger.for_this_run``, the crawl file of
``jobs/price_watch.py`` -- so nothing it saw stays on the server and two such runs never read
each other's. These are the two halves every one of them shares: a private, fresh directory,
and its removal, which says so when it could not finish (on Windows, a handle still open on a
file keeps it) instead of leaving the caller's data behind in silence.

Stdlib only: the pricing stores are on the app's boot chain through the tools.
"""

from __future__ import annotations

import logging
import shutil
import tempfile
from pathlib import Path

_LOG = logging.getLogger(__name__)


def make_dir(prefix: str) -> Path:
    """A fresh directory only this run knows (``tempfile.mkdtemp``: private on POSIX)."""
    return Path(tempfile.mkdtemp(prefix=prefix))


def remove_dir(path: Path, what: str) -> None:
    """Remove ``path`` and warn if anything survived: that would be the caller's data."""
    shutil.rmtree(path, ignore_errors=True)
    if path.exists():
        _LOG.warning("could not remove %s at %s; it holds what one anonymous run saw", what, path)
