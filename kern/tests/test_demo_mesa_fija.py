"""Compliance tests for Kern /demo under Norma UX (2026-12-14) and DESIGN.md."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
try:
    import python_multipart  # noqa: F401
except ImportError:
    pytest.importorskip("multipart")

from fastapi.testclient import TestClient  # noqa: E402

from webapp.app import app  # noqa: E402

DEMO_DIR = Path(__file__).resolve().parents[1] / "webapp" / "static" / "demo"
UI_FILES = ("index.html", "demo.css", "demo.js", "demo_branch.js")
client = TestClient(app)


@pytest.mark.parametrize("filename", UI_FILES)
def test_demo_source_files_stay_at_or_under_800_lines(filename: str) -> None:
    path = DEMO_DIR / filename
    assert path.is_file(), f"Missing {path}"
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 800, f"{filename} has {len(lines)} lines (> 800)"


@pytest.mark.parametrize("filename", UI_FILES)
def test_demo_source_files_have_zero_external_cdns_and_zero_dollar_symbols(filename: str) -> None:
    text = (DEMO_DIR / filename).read_text(encoding="utf-8")
    for forbidden in ("fonts.googleapis.com", "fonts.gstatic.com", "unpkg.com", "jsdelivr.net", "cdnjs."):
        assert forbidden not in text, f"{filename} references external CDN {forbidden}"
    assert "$" not in text, f"{filename} contains '$' currency symbol in UI layer"


def test_demo_html_has_no_inline_style_or_script_and_uses_external_assets() -> None:
    html = (DEMO_DIR / "index.html").read_text(encoding="utf-8")
    assert "<style" not in html.lower()
    assert not re.search(r"<script(?![^>]*\bsrc=)", html, re.IGNORECASE)
    assert not re.search(r'\sstyle\s*=', html, re.IGNORECASE)
    assert 'href="/static/demo/demo.css"' in html
    assert 'src="/static/demo/demo.js"' in html
    assert 'src="/static/demo/demo_branch.js"' in html


def test_demo_uses_design_md_dark_tokens_without_sepia_paper() -> None:
    css = (DEMO_DIR / "demo.css").read_text(encoding="utf-8")
    assert "color-scheme: dark;" in css
    for token in ("#08090d", "#11141c", "#0c0e14", "#7c8ba1", "#4f46e5"):
        assert token in css
    assert "#efe6d4" not in css


def test_demo_mesa_fija_collapsed_drawer_and_upfront_findings() -> None:
    html = client.get("/demo").text
    assert 'data-apoyo="cerrado"' in html
    assert 'id="findingsStrip"' in html
    assert 'id="apoyoToggle"' in html
    assert 'aria-expanded="false"' in html
    assert re.search(r'<aside[^>]*id="apoyoDrawer"[^>]*\bhidden\b', html)
    assert 'id="btnNuevaRama"' in html
    assert 'id="btnVolverBase"' in html
    assert 'id="btnCerrarApoyo"' in html

    branch_js = (DEMO_DIR / "demo_branch.js").read_text(encoding="utf-8")
    demo_js = (DEMO_DIR / "demo.js").read_text(encoding="utf-8")
    assert "chatWelcome" not in demo_js and "chatWelcome" not in branch_js
    assert "renderRouteInspector" in demo_js and "renderBoundedPaths" in demo_js


def test_demo_a11y_tabs_labels_and_heading_hierarchy() -> None:
    html = client.get("/demo").text
    assert 'href="#main-content"' in html
    assert 'role="tablist"' in html and 'aria-label="Simuladores y carga Nivel 0"' in html
    for tab_id, panel_id, selected in (
        ("tabCampana", "panelCampana", "true"),
        ("tabDescuento", "panelDescuento", "false"),
        ("tabArchivo", "panelArchivo", "false"),
    ):
        assert f'id="{tab_id}"' in html
        assert f'aria-labelledby="{tab_id}"' in html
        assert f'id="{panel_id}"' in html
        assert f'aria-selected="{selected}"' in html
    for control_id in ("fileAdvisor", "legacyEmail", "legacyMode", "legacyFile2", "chatInput"):
        assert f'for="{control_id}"' in html, f"Missing <label for={control_id}>"
    assert '<h2 id="doesH"' in html and '<h2 id="doesNotH"' in html


@pytest.mark.parametrize("asset", ["demo.css", "demo.js", "demo_branch.js"])
def test_demo_static_assets_are_publicly_served(asset: str) -> None:
    resp = client.get(f"/static/demo/{asset}")
    assert resp.status_code == 200
