"""Pure offline PDF page intake for Comex documents (0 LLM, 0 network).

Extracts native text page-by-page using ``pypdf`` (optional extra ``[comex]``)
and classifies scanned/image PDFs by non-whitespace character density per page
so callers can route scanned files to ``pdf_vision`` without pretending empty
text is clean extraction.
"""

from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass
from pathlib import Path


class PdfBackendUnavailableError(RuntimeError):
    """Raised when ``pypdf`` is not installed in the active environment."""


@dataclass(frozen=True)
class PdfIntakeResult:
    """Structured output from reading raw PDF bytes offline."""

    sha256: str
    page_count: int
    page_texts: tuple[str, ...]
    full_text: str
    is_scanned: bool
    backend: str = "pypdf"


def extract_pdf_pages(
    source: Path | str | bytes,
    *,
    scanned_chars_per_page_threshold: int = 40,
) -> PdfIntakeResult:
    """Extract per-page text and detect scanned PDFs deterministically."""
    if isinstance(source, (bytes, bytearray)):
        raw_bytes = bytes(source)
    else:
        raw_bytes = Path(source).read_bytes()

    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    try:
        from pypdf import PdfReader  # lazy optional dependency ([comex] extra)
    except ImportError as exc:
        raise PdfBackendUnavailableError(
            "pypdf is required to read PDF files offline; install with `pip install .[comex]`"
        ) from exc

    reader = PdfReader(io.BytesIO(raw_bytes))
    pages: list[str] = []
    non_ws_chars = 0
    for idx, page in enumerate(reader.pages, start=1):
        txt = (page.extract_text() or "").strip()
        non_ws_chars += len("".join(txt.split()))
        pages.append(f"[Page {idx}]\n{txt}" if txt else f"[Page {idx}]")

    page_count = len(pages)
    avg_chars = (non_ws_chars / page_count) if page_count > 0 else 0.0
    is_scanned = page_count == 0 or avg_chars < scanned_chars_per_page_threshold
    return PdfIntakeResult(
        sha256=sha256,
        page_count=page_count,
        page_texts=tuple(pages),
        full_text="\n\n".join(pages),
        is_scanned=is_scanned,
        backend="pypdf",
    )
