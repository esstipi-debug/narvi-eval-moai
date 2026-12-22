"""Security-layer tests for the FastAPI backend.

Covers the always-on security headers + path-aware CSP, and the opt-in
rate limiter and API-key gate (both default-off so local/dev use is unchanged).
"""

import pytest

pytest.importorskip("fastapi")
# /api/jobs is a multipart route, so importing webapp.app needs python-multipart.
try:
    import python_multipart  # noqa: F401  (canonical name)
except ImportError:
    pytest.importorskip("multipart")  # legacy name

from fastapi.testclient import TestClient  # noqa: E402

from webapp import security  # noqa: E402
from webapp.app import app  # noqa: E402

client = TestClient(app)

# A leadership brief runs with no uploaded file, so it exercises POST /api/jobs
# end to end without needing a data fixture.
LEADERSHIP = {"brief": "evaluate our SC leadership", "params": '{"scores": "3 2 3 1 1", "name": "T"}'}


@pytest.fixture(autouse=True)
def _open_defaults(monkeypatch):
    """Every test starts from the shipped default: no throttle, no API key."""
    security.reset_rate_limit()
    monkeypatch.setattr(security, "RATE_LIMIT", 0)
    monkeypatch.setattr(security, "API_KEY", "")
    yield


def test_security_headers_present_on_dashboard():
    r = client.get("/")
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["X-Frame-Options"] == "DENY"
    assert "strict-origin" in r.headers["Referrer-Policy"]
    csp = r.headers["Content-Security-Policy"]
    assert "default-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    # The dashboard must NOT carry the loose console allowances.
    assert "unpkg.com" not in csp
    assert "unsafe-eval" not in csp


def test_console_csp_is_strict_without_cdn_or_eval():
    # /console now runs local vanilla JS modules without unpkg or runtime eval,
    # so both /console and /static/prototype/* receive the strict CSP.
    for path in ("/console", "/static/prototype/console.js"):
        csp = client.get(path).headers["Content-Security-Policy"]
        assert "default-src 'self'" in csp
        assert "unpkg.com" not in csp
        assert "unsafe-eval" not in csp


def test_api_key_enforced_when_configured(monkeypatch):
    monkeypatch.setattr(security, "API_KEY", "s3cret")
    assert client.post("/api/jobs", data=LEADERSHIP).status_code == 401
    assert client.post("/api/jobs", data=LEADERSHIP, headers={"X-API-Key": "nope"}).status_code == 401
    # Correct key: never an auth failure (job outcome may vary, but never 401).
    assert client.post("/api/jobs", data=LEADERSHIP, headers={"X-API-Key": "s3cret"}).status_code != 401


def test_api_open_when_no_key_set_and_the_dev_switch_is_on(monkeypatch):
    """The suite runs with LINCHPIN_ALLOW_OPEN_API=1 (tests/conftest.py). Without it -- the
    shipped default since 2026-11-14 -- the same request is a 401: see
    tests/test_app_cerrada_por_defecto.py."""
    monkeypatch.setenv("LINCHPIN_ALLOW_OPEN_API", "1")
    assert client.post("/api/jobs", data=LEADERSHIP).status_code != 401
    monkeypatch.delenv("LINCHPIN_ALLOW_OPEN_API")
    assert client.post("/api/jobs", data=LEADERSHIP).status_code == 401


def test_rate_limit_trips_after_threshold(monkeypatch):
    security.reset_rate_limit()
    monkeypatch.setattr(security, "RATE_LIMIT", 2)
    monkeypatch.setattr(security, "RATE_WINDOW", 60)
    assert client.get("/api/portfolio").status_code == 200
    assert client.get("/api/portfolio").status_code == 200
    blocked = client.get("/api/portfolio")
    assert blocked.status_code == 429
    assert "Retry-After" in blocked.headers


def test_rate_limit_disabled_by_default():
    # RATE_LIMIT=0 (the shipped default) -> never throttled.
    for _ in range(12):
        assert client.get("/api/portfolio").status_code == 200


def test_no_cors_header_by_default():
    r = client.get("/api/portfolio", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in {k.lower() for k in r.headers}


def _make_job_output(name: str) -> tuple:
    from webapp.app import JOBS_OUTPUT_DIR

    job_dir = JOBS_OUTPUT_DIR / name
    job_dir.mkdir(parents=True, exist_ok=True)
    deliverable = job_dir / "report.csv"
    deliverable.write_text("a,b\n1,2\n", encoding="utf-8")
    return job_dir, deliverable


def test_jobs_output_requires_api_key_when_configured(monkeypatch):
    """A deliverable's download URL is only as safe as an unguessable tempfile
    dir name today - when an operator DOES configure LINCHPIN_API_KEY, that same
    key (required to run POST /api/jobs) must also gate fetching the result."""
    job_dir, deliverable = _make_job_output("auth_test_job_gated")
    try:
        monkeypatch.setattr(security, "API_KEY", "s3cret")
        url = "/jobs-output/auth_test_job_gated/report.csv"
        assert client.get(url).status_code == 401
        assert client.get(url, headers={"X-API-Key": "nope"}).status_code == 401
        assert client.get(url, headers={"X-API-Key": "s3cret"}).status_code == 200
    finally:
        deliverable.unlink(missing_ok=True)
        job_dir.rmdir()


def test_jobs_output_401_still_carries_security_headers(monkeypatch):
    """Regression guard: portero_middleware (which replaced jobs_output_auth_middleware
    on 2026-11-14) must be registered so that security_headers_middleware stays the
    outermost layer - otherwise its early 401 short-circuit bypasses the headers
    middleware entirely (caught in review: a reversed registration order let a 401
    through with zero hardening headers)."""
    job_dir, deliverable = _make_job_output("auth_test_job_headers")
    try:
        monkeypatch.setattr(security, "API_KEY", "s3cret")
        r = client.get("/jobs-output/auth_test_job_headers/report.csv")
        assert r.status_code == 401
        assert r.headers["X-Content-Type-Options"] == "nosniff"
        assert r.headers["X-Frame-Options"] == "DENY"
        assert "Content-Security-Policy" in r.headers
    finally:
        deliverable.unlink(missing_ok=True)
        job_dir.rmdir()


def test_jobs_output_without_a_key_needs_the_dev_switch(monkeypatch):
    """No LINCHPIN_API_KEY: open only under LINCHPIN_ALLOW_OPEN_API (the suite's default,
    tests/conftest.py). Until 2026-11-14 a missing key left the downloads open; now the
    shipped default answers 401, like every route outside webapp/rutas_publicas.py."""
    job_dir, deliverable = _make_job_output("auth_test_job_open")
    try:
        url = "/jobs-output/auth_test_job_open/report.csv"
        monkeypatch.setenv("LINCHPIN_ALLOW_OPEN_API", "1")
        assert client.get(url).status_code == 200
        monkeypatch.delenv("LINCHPIN_ALLOW_OPEN_API")
        assert client.get(url).status_code == 401
    finally:
        deliverable.unlink(missing_ok=True)
        job_dir.rmdir()
