"""Production-readiness: structured request logging + the prod fail-safe guard."""

import logging

import pytest

pytest.importorskip("fastapi")
try:
    import python_multipart  # noqa: F401
except ImportError:
    pytest.importorskip("multipart")

from fastapi.testclient import TestClient  # noqa: E402

from webapp import security  # noqa: E402
from webapp.app import app  # noqa: E402

client = TestClient(app)


# ---- structured request logging ----------------------------------------------

def test_response_carries_a_request_id():
    r = client.get("/api/health")
    assert r.headers.get("X-Request-ID")


def test_upstream_request_id_is_honoured():
    r = client.get("/api/health", headers={"X-Request-ID": "trace-abc-123"})
    assert r.headers["X-Request-ID"] == "trace-abc-123"


def test_request_is_logged_with_structured_fields(caplog):
    with caplog.at_level(logging.INFO, logger="linchpin.access"):
        client.get("/api/health")
    recs = [r for r in caplog.records if r.name == "linchpin.access"]
    assert recs, "expected an access log record"
    rec = recs[-1]
    assert rec.method == "GET"
    assert rec.path == "/api/health"
    assert rec.status == 200
    assert isinstance(rec.duration_ms, float)


# ---- production fail-safe guard ----------------------------------------------

def test_production_without_controls_warns(monkeypatch):
    monkeypatch.setattr(security, "ENV", "production")
    monkeypatch.setattr(security, "API_KEY", "")
    monkeypatch.setattr(security, "RATE_LIMIT", 0)
    monkeypatch.setattr(security, "APPROVAL_SECRET", "")
    warns = security.production_warnings()
    assert any("API_KEY" in w for w in warns)
    assert any("RATE_LIMIT" in w for w in warns)
    assert any("APPROVAL_SECRET" in w for w in warns)


def test_production_without_a_key_says_the_app_is_closed(monkeypatch):
    """Since 2026-11-14 a missing key closes the app instead of opening POST /api/jobs."""
    monkeypatch.setattr(security, "ENV", "production")
    monkeypatch.setattr(security, "API_KEY", "")
    monkeypatch.delenv("LINCHPIN_ALLOW_OPEN_API", raising=False)
    warns = security.production_warnings()
    assert any("closed" in w and "401" in w for w in warns)
    assert not any("unauthenticated" in w for w in warns)


def test_production_with_the_open_api_switch_says_it_is_ignored(monkeypatch):
    """The switch is for development: in production it opens nothing, and says so."""
    monkeypatch.setattr(security, "ENV", "production")
    monkeypatch.setattr(security, "API_KEY", "")
    monkeypatch.setenv("LINCHPIN_ALLOW_OPEN_API", "1")
    warns = security.production_warnings()
    assert any("closed" in w for w in warns)
    assert any("LINCHPIN_ALLOW_OPEN_API" in w and "IGNORED" in w for w in warns)
    assert security.api_abierta() is False


def test_development_has_no_production_warnings(monkeypatch):
    monkeypatch.setattr(security, "ENV", "development")
    monkeypatch.setattr(security, "API_KEY", "")
    monkeypatch.setattr(security, "RATE_LIMIT", 0)
    monkeypatch.setattr(security, "APPROVAL_SECRET", "")
    assert security.production_warnings() == []


def test_secured_production_has_no_warnings(monkeypatch):
    """What counts as "secured" now includes having an access policy.

    The three controls below were the whole list when this test was written, and
    they no longer are: a deployment with a shared API key and no PolicySet has
    no per-principal authorisation at all - every caller behind the key can do
    everything and no field classification is applied. That is a gap worth
    shouting about at boot, so it joins the list rather than being assumed away.
    """
    from nosilo_core.access import PolicySet

    monkeypatch.setattr(security, "ENV", "production")
    monkeypatch.setattr(security, "API_KEY", "a-real-key")
    monkeypatch.setattr(security, "RATE_LIMIT", 120)
    monkeypatch.setattr(security, "APPROVAL_SECRET", "a-real-secret")
    monkeypatch.setattr(security, "ALLOW_UNSIGNED_APPROVALS", False)
    monkeypatch.setattr(security, "POLICY", PolicySet(version="2026-08-01"))
    assert security.production_warnings() == []


def test_production_with_the_unsigned_approvals_opt_in_warns(monkeypatch):
    """The development switch left on in production is what LINCHPIN_REQUIRE_SECURE
    exists to refuse: without a secret, any code that can reach
    nosilo_core.writeback can sign an approval by hand and apply() takes it."""
    monkeypatch.setattr(security, "ENV", "production")
    monkeypatch.setattr(security, "APPROVAL_SECRET", "")
    monkeypatch.setattr(security, "ALLOW_UNSIGNED_APPROVALS", True)
    warns = security.production_warnings()
    assert any("LINCHPIN_ALLOW_UNSIGNED_APPROVALS" in w for w in warns)


def test_the_unsigned_approvals_opt_in_is_not_a_development_warning(monkeypatch):
    """Development is where the switch belongs. A non-empty list here would make
    LINCHPIN_REQUIRE_SECURE refuse to boot a developer's machine."""
    monkeypatch.setattr(security, "ENV", "development")
    monkeypatch.setattr(security, "APPROVAL_SECRET", "")
    monkeypatch.setattr(security, "ALLOW_UNSIGNED_APPROVALS", True)
    assert security.production_warnings() == []
