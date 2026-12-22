"""End-to-end tests for "Corrida Unica Nivel 0" (USD 99 pay-per-run)."""

from __future__ import annotations

import hashlib
import hmac
import json
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
try:
    import python_multipart  # noqa: F401
except ImportError:
    pytest.importorskip("multipart")

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fastapi.testclient import TestClient  # noqa: E402

import webapp.app as app_module  # noqa: E402
from src.mcp_keys import McpKeyStore  # noqa: E402
from src.trunk.event_bridge import deserialize_envelope_jsonl, verify_envelope_stream  # noqa: E402
from webapp import corrida_nivel0, security  # noqa: E402

WEBHOOK_SECRET = "whsec_corrida_n0_test_secret"


def _sign_stripe(body: bytes, secret: str = WEBHOOK_SECRET, ts: int | None = None) -> str:
    stamp = int(time.time()) if ts is None else ts
    signed = str(stamp).encode("ascii") + b"." + body
    sig = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"t={stamp},v1={sig}"


def _stripe_event(
    *,
    session_id: str = "cs_corrida_1",
    email: str = "ops@cliente.com",
    payment_status: str = "paid",
    client_reference_id: str | None = None,
) -> bytes:
    session: dict = {
        "id": session_id,
        "payment_status": payment_status,
        "amount_total": 9900,
        "currency": "usd",
        "customer_details": {"email": email},
    }
    if client_reference_id is not None:
        session["client_reference_id"] = client_reference_id
    return json.dumps(
        {"id": "evt_corrida_1", "type": "checkout.session.completed", "data": {"object": session}}
    ).encode("utf-8")


@pytest.fixture(scope="module")
def client() -> TestClient:
    """Plain TestClient without lifespan (avoids double-entering MCP sub-app)."""
    return TestClient(app_module.app)


@pytest.fixture(autouse=True)
def _isolated_corrida_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    store = corrida_nivel0.CorridaNivel0Store(":memory:")
    mcp_store = McpKeyStore(":memory:")
    out_dir = tmp_path / "corrida_outputs"
    monkeypatch.setattr(corrida_nivel0, "_get_corrida_store", lambda: store)
    monkeypatch.setattr(app_module, "_get_corrida_store", lambda: store)
    monkeypatch.setattr(app_module, "_get_mcp_key_store", lambda: mcp_store)
    monkeypatch.setattr(corrida_nivel0, "CORRIDA_OUTPUT_DIR", out_dir)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setattr(app_module, "notify", lambda _msg: None)
    security.reset_rate_limit()
    monkeypatch.setattr(security, "RATE_LIMIT", 0)
    return store, mcp_store, out_dir


def test_corrida_page_renders_usd_99_and_form(client: TestClient) -> None:
    resp = client.get("/corrida-nivel-0")
    assert resp.status_code == 200
    assert "USD 99" in resp.text
    assert 'id="corrida-form"' in resp.text
    assert "/api/corrida-nivel-0/preview" in resp.text


def test_sample_preview_and_fail_closed_402_before_payment(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STRIPE_LINK_CORRIDA_UNICA_NIVEL_0", "https://buy.stripe.com/test_n0_99")
    resp = client.post(
        "/api/corrida-nivel-0/preview",
        data={"email": "ops@empresa.com", "use_sample": "true"},
    )
    assert resp.status_code == 200
    body = resp.json()
    run_id = body["run_id"]
    assert run_id.startswith("c0_")
    assert body["status"] == "preview_ready"
    assert body["preview_watermark"] is True
    assert body["downloads_unlocked"] is False
    assert body["downloads"] == {}
    assert body["n_skus"] >= 1
    assert len(body["summary"]["verdicts"]) == 7
    assert body["summary"]["negotiation_audit"]
    assert body["checkout"]["kind"] == "stripe"
    assert f"client_reference_id={run_id}" in body["checkout"]["url"]
    assert "prefilled_email=ops%40empresa.com" in body["checkout"]["url"]

    dl = client.get(f"/api/corrida-nivel-0/{run_id}/download/html")
    assert dl.status_code == 402
    assert "<!DOCTYPE html>" not in dl.text
    assert dl.json()["run_id"] == run_id


def test_cold_csv_preview_degrades_honestly_and_discards_raw_uploads(
    client: TestClient, _isolated_corrida_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("STRIPE_LINK_CORRIDA_UNICA_NIVEL_0", raising=False)
    monkeypatch.setenv("OPERATOR_EMAIL", "ventas@kern.example")
    _store, _mcp, out_dir = _isolated_corrida_env

    stock_bytes = b"product_id,on_hand,daily_demand,unit_cost\nSKU-CSV-1,180,6.0,10.0\n"
    demand_bytes = (
        b"date,product_id,quantity,price,unit_cost\n"
        b"2026-10-01,SKU-CSV-1,60,15.0,10.0\n"
        b"2026-10-11,SKU-CSV-1,60,15.0,10.0\n"
    )
    resp = client.post(
        "/api/corrida-nivel-0/preview",
        data={"email": "buyer@empresa.com", "use_sample": "false"},
        files={
            "stock": ("my_secret_stock.csv", stock_bytes, "text/csv"),
            "demand": ("my_secret_demand.csv", demand_bytes, "text/csv"),
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["checkout"]["kind"] == "mailto"
    assert body["run_id"] in body["checkout"]["url"]

    by_law = {v["law_id"]: v for v in body["summary"]["verdicts"]}
    for law_id in ("L1_MASA_FISICA", "L3_ESPACIO_M3", "L5_COLAS_BYPASS", "L6_CAJA_SEMANAL", "L7_INCENTIVOS_AUTORIDAD"):
        assert by_law[law_id]["status"] == "NOT_EVALUABLE"
        assert len(by_law[law_id]["missing_columns"]) > 0

    run_artifacts_dir = out_dir / body["run_id"]
    stored_files = {p.name for p in run_artifacts_dir.iterdir()}
    assert stored_files == {"trunk_demo.html", "trunk_demo.md", "trunk_demo.json", "events.jsonl"}


def test_input_validation_and_size_guards(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    bad_email = client.post(
        "/api/corrida-nivel-0/preview",
        data={"email": "not-an-email", "use_sample": "true"},
    )
    assert bad_email.status_code == 400

    missing_files = client.post(
        "/api/corrida-nivel-0/preview",
        data={"email": "ok@empresa.com", "use_sample": "false"},
    )
    assert missing_files.status_code == 400

    bad_ext = client.post(
        "/api/corrida-nivel-0/preview",
        data={"email": "ok@empresa.com", "use_sample": "false"},
        files={
            "stock": ("stock.xlsx", b"abc", "application/octet-stream"),
            "demand": ("demand.csv", b"date,product_id,quantity\n", "text/csv"),
        },
    )
    assert bad_ext.status_code == 400

    monkeypatch.setattr(corrida_nivel0, "MAX_UPLOAD_BYTES", 32)
    too_big = client.post(
        "/api/corrida-nivel-0/preview",
        data={"email": "ok@empresa.com", "use_sample": "false"},
        files={
            "stock": ("stock.csv", b"product_id,on_hand,daily_demand\n" + b"A,1,1\n" * 10, "text/csv"),
            "demand": ("demand.csv", b"date,product_id,quantity\n2026-01-01,A,1\n", "text/csv"),
        },
    )
    assert too_big.status_code == 413


def test_stripe_webhook_unlocks_corrida_and_never_issues_mcp_key(
    client: TestClient, _isolated_corrida_env
) -> None:
    _store, mcp_store, _out_dir = _isolated_corrida_env
    prev = client.post(
        "/api/corrida-nivel-0/preview",
        data={"email": "ops@empresa.com", "use_sample": "true"},
    )
    assert prev.status_code == 200
    run_id = prev.json()["run_id"]
    expected_sha = prev.json()["sha256_report"]

    # Unpaid checkout event must leave downloads locked (402).
    unpaid_body = _stripe_event(
        session_id="cs_unpaid", payment_status="unpaid", client_reference_id=run_id
    )
    r_unpaid = client.post(
        "/webhooks/stripe",
        content=unpaid_body,
        headers={"stripe-signature": _sign_stripe(unpaid_body)},
    )
    assert r_unpaid.status_code == 200
    assert client.get(f"/api/corrida-nivel-0/{run_id}/download/json").status_code == 402

    # Paid checkout event unlocks corrida_n0 without creating an MCP key.
    paid_body = _stripe_event(
        session_id="cs_paid_n0_1", payment_status="paid", client_reference_id=run_id
    )
    r_paid = client.post(
        "/webhooks/stripe",
        content=paid_body,
        headers={"stripe-signature": _sign_stripe(paid_body)},
    )
    assert r_paid.status_code == 200
    assert r_paid.json() == {"status": "unlocked_corrida_n0", "run_id": run_id}
    assert mcp_store.list_keys() == []

    # Idempotent Stripe retry returns already_unlocked.
    r_retry = client.post(
        "/webhooks/stripe",
        content=paid_body,
        headers={"stripe-signature": _sign_stripe(paid_body)},
    )
    assert r_retry.status_code == 200
    assert r_retry.json() == {"status": "already_unlocked", "run_id": run_id}

    # Status now reveals all 4 download links.
    status_resp = client.get(f"/api/corrida-nivel-0/{run_id}")
    assert status_resp.status_code == 200
    s_body = status_resp.json()
    assert s_body["status"] == "paid_unlocked"
    assert s_body["downloads_unlocked"] is True
    assert set(s_body["downloads"]) == {"html", "md", "json", "events"}

    # All 4 verified artifacts download cleanly.
    html_dl = client.get(s_body["downloads"]["html"])
    assert html_dl.status_code == 200
    assert "<!DOCTYPE html>" in html_dl.text
    assert "http://" not in html_dl.text
    assert "https://" not in html_dl.text

    md_dl = client.get(s_body["downloads"]["md"])
    assert md_dl.status_code == 200
    assert "Narvi Canonical Operational Trunk" in md_dl.text

    json_dl = client.get(s_body["downloads"]["json"])
    assert json_dl.status_code == 200
    assert json_dl.json()["sha256_report"] == expected_sha

    ev_dl = client.get(s_body["downloads"]["events"])
    assert ev_dl.status_code == 200
    envelopes = deserialize_envelope_jsonl(ev_dl.text)
    assert verify_envelope_stream(envelopes) == []

    assert client.get(f"/api/corrida-nivel-0/{run_id}/download/unknown").status_code == 404


def test_operator_unlock_requires_key_and_prevents_payment_ref_reuse(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    r1 = client.post(
        "/api/corrida-nivel-0/preview",
        data={"email": "a@empresa.com", "use_sample": "true"},
    ).json()["run_id"]
    r2 = client.post(
        "/api/corrida-nivel-0/preview",
        data={"email": "b@empresa.com", "use_sample": "true"},
    ).json()["run_id"]

    # Closed app refuses unlock without operator API key.
    monkeypatch.delenv("LINCHPIN_ALLOW_OPEN_API", raising=False)
    monkeypatch.setattr(security, "API_KEY", "op-secret-key")
    no_key = client.post(
        f"/api/corrida-nivel-0/{r1}/unlock",
        json={"payment_ref": "wire_ref_001"},
    )
    assert no_key.status_code == 401

    # Valid operator key unlocks r1.
    ok_unlock = client.post(
        f"/api/corrida-nivel-0/{r1}/unlock",
        json={"payment_ref": "wire_ref_001"},
        headers={"X-API-Key": "op-secret-key"},
    )
    assert ok_unlock.status_code == 200
    assert ok_unlock.json()["status"] == "unlocked"
    assert client.get(f"/api/corrida-nivel-0/{r1}/download/md").status_code == 200

    # Reusing the exact same payment_ref on r2 must fail closed with 409.
    reuse = client.post(
        f"/api/corrida-nivel-0/{r2}/unlock",
        json={"payment_ref": "wire_ref_001"},
        headers={"X-API-Key": "op-secret-key"},
    )
    assert reuse.status_code == 409


def test_expired_run_returns_404_and_stripe_does_not_issue_mcp_key_for_c0_missing(
    client: TestClient, _isolated_corrida_env
) -> None:
    store, mcp_store, _out_dir = _isolated_corrida_env
    run_id = client.post(
        "/api/corrida-nivel-0/preview",
        data={"email": "exp@empresa.com", "use_sample": "true"},
    ).json()["run_id"]

    # Force expiry in DB.
    with store._lock:
        store._conn.execute("UPDATE corridas SET expires_at = 1.0 WHERE run_id = ?", (run_id,))
        store._conn.commit()

    assert client.get(f"/api/corrida-nivel-0/{run_id}").status_code == 404
    assert client.get(f"/api/corrida-nivel-0/{run_id}/download/html").status_code == 404

    # Even if Stripe arrives late for an expired c0_* run_id, never mint an MCP key.
    late_body = _stripe_event(
        session_id="cs_late_c0", payment_status="paid", client_reference_id=run_id
    )
    r_late = client.post(
        "/webhooks/stripe",
        content=late_body,
        headers={"stripe-signature": _sign_stripe(late_body)},
    )
    assert r_late.status_code == 200
    assert r_late.json()["status"] == "ignored"
    assert mcp_store.list_keys() == []
