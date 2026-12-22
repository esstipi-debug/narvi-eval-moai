"""Tests for the refactored Kern /console (Mesa Fija por Capas, zero CDNs/eval)."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("fastapi")
try:
    import python_multipart  # noqa: F401
except ImportError:
    pytest.importorskip("multipart")

from fastapi.testclient import TestClient  # noqa: E402

from webapp.app import STATIC_DIR, app  # noqa: E402

client = TestClient(app)
PROTOTYPE_DIR = STATIC_DIR / "prototype"


def test_console_serves_guided_task_cards_and_collapsed_brief_drawer():
    resp = client.get("/console")
    assert resp.status_code == 200
    html = resp.text

    assert "Kern" in html
    assert '<main id="main-content"' in html
    assert 'id="console-form"' in html
    assert 'data-apoyo="cerrado"' in html
    assert 'id="brief-toggle"' in html and 'aria-expanded="false"' in html
    assert 'id="brief-drawer"' in html and "hidden" in html
    assert 'id="branch-new"' in html and 'id="branch-return"' in html
    assert 'aria-live="polite"' in html

    for task_key in (
        "inventory_optimization",
        "abc_xyz",
        "pricing",
        "financial_kpis",
        "leadership_chain",
    ):
        assert f'value="{task_key}"' in html


def test_console_has_zero_external_cdns_eval_or_legacy_prototype_hooks():
    html = client.get("/console").text
    for forbidden in (
        "https://unpkg.com",
        "fonts.googleapis.com",
        "fonts.gstatic.com",
        "support.js",
        "/static/theme.css",
        "<x-dc",
        "DCLogic",
        "onclick=",
        "oninput=",
    ):
        assert forbidden not in html, forbidden


def test_console_static_modules_served_and_support_js_removed():
    for asset in ("console.css", "tasks.js", "console.js"):
        r = client.get(f"/static/prototype/{asset}")
        assert r.status_code == 200, asset
    assert client.get("/static/prototype/support.js").status_code == 404


def test_console_source_files_stay_under_800_lines_and_clean():
    files = sorted(p for p in PROTOTYPE_DIR.iterdir() if p.is_file())
    assert {p.name for p in files} == {"index.html", "console.css", "tasks.js", "console.js"}
    for path in files:
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        assert len(lines) <= 800, f"{path.name} has {len(lines)} lines (> 800)"
        for bad in ("unpkg.com", "fonts.googleapis.com", "fonts.gstatic.com", "new Function", "eval("):
            assert bad not in text, f"{path.name} contains {bad!r}"
        if path.suffix == ".js":
            assert "innerHTML" not in text, f"{path.name} must not assign innerHTML"
