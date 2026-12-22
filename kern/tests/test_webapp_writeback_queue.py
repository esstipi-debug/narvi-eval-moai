"""La cola de escrituras en la web: la firma sale de la identidad autenticada, nunca de un parametro.

- ``POST /api/approvals/{id}`` sobre un pendiente de ESCRITURA: sin persona autenticada es 403 (la clave
  API identifica un despliegue, no a una persona); sin conector registrado para el ``target`` es 503;
  sin ``LINCHPIN_APPROVAL_SECRET`` es 503; antes del tiempo minimo, 409.
- ``POST /api/approvals/{id}/open``: quien revisa lo abre y empieza su tiempo minimo.
- ``POST /api/approvals/{id}/reject``: vetar queda como calibracion.
- Sobre un pendiente de ANALISIS, la identidad autenticada reemplaza al nombre declarado; sin ella, lo
  de siempre (``tests/test_webapp_tower.py`` lo cubre).
- ``GET /tower`` muestra lo vigente y lo propuesto lado a lado, y "Aprobar" nace deshabilitado.

La identidad de prueba entra por las cabeceras de confianza (``LINCHPIN_TRUSTED_IDENTITY_HEADERS``),
el modo que ``webapp/principal.py`` documenta para un proxy que ya hizo OIDC.
"""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
try:
    import python_multipart  # noqa: F401  (canonical name, python-multipart >= 0.0.26)
except ImportError:
    pytest.importorskip("multipart")  # legacy name; skips the module if also absent
from fastapi.testclient import TestClient  # noqa: E402

import webapp.app as appmod  # noqa: E402
from nosilo_core import writeback  # noqa: E402
from nosilo_core.edge_policy import Charter, EdgePolicy, Envelope  # noqa: E402
from scm_agent.autonomy import (  # noqa: E402
    STATUS_APPLIED,
    STATUS_PENDING,
    STATUS_REJECTED,
    TIER_T1,
    TIER_T2,
    AutonomyLedger,
    enforce_writeback_tier,
)
from scm_agent.autonomy_promotion import KIND_PROMOTION, PROMOTION_STATUS_PENDING, PromotionLedger  # noqa: E402
from webapp import principal, security  # noqa: E402
from webapp.app import app  # noqa: E402

client = TestClient(app)
MORA = {"X-Auth-Subject": "c.mora"}


@pytest.fixture()
def isolated(tmp_path, monkeypatch):
    autonomy_path = tmp_path / "autonomy.sqlite3"
    monkeypatch.setattr(appmod, "AUTONOMY_LEDGER_PATH", str(autonomy_path))
    monkeypatch.setattr(appmod, "EVENTS_LEDGER_PATH", str(tmp_path / "events.sqlite3"))
    monkeypatch.setattr(appmod, "EVENT_ROUTING_PATH", str(tmp_path / "event_routing.yaml"))
    monkeypatch.setattr(appmod, "WRITEBACK_STORES", {})
    security.reset_rate_limit()
    monkeypatch.setattr(security, "RATE_LIMIT", 0)
    monkeypatch.setattr(security, "API_KEY", "")
    return autonomy_path


@pytest.fixture()
def trusted_identity(monkeypatch):
    monkeypatch.setattr(principal, "TRUSTED_IDENTITY_HEADERS", True)


def _queue_write(autonomy_path, *, min_review=0.0, after=150, register=None, monkeypatch=None):
    """Un pendiente de escritura real (fuera de banda) en el ledger aislado. Devuelve (id, store)."""
    store = writeback.InMemoryStore({"SKU-A": {"reorder_point": 100}})
    cs = writeback.stage(store, "erp", {"SKU-A": {"reorder_point": after}},
                         risk_tier=writeback.TIER_REVERSIBLE, idempotency_key=f"cs-{after}-{min_review}")
    policy = EdgePolicy(
        Charter("C1", "a.rojas", 1, 3000.0, frozenset({"reorder_point"})),
        {"reorder_point": Envelope("reorder_point", "m.rios", 2, min_review, max_pct_change=0.2, max_loss=1500.0)},
    )
    ledger = AutonomyLedger(autonomy_path)
    try:
        enforce_writeback_tier(store, cs, TIER_T1, ledger=ledger, policy=policy, exposure=500.0,
                               evidence={"demanda_diaria": 12.5, "lead_time_dias": 7})
        (record,) = ledger.list_pending()
    finally:
        ledger.close()
    return record.id, store


def _get(autonomy_path, record_id):
    ledger = AutonomyLedger(autonomy_path)
    try:
        return ledger.get(record_id)
    finally:
        ledger.close()


# ---- firmar una escritura ---------------------------------------------------------


def test_write_approval_without_named_person_is_403(isolated):
    record_id, store = _queue_write(isolated)
    appmod.WRITEBACK_STORES["erp"] = store

    r = client.post(f"/api/approvals/{record_id}?approved_by=c.mora")

    assert r.status_code == 403
    assert "persona autenticada" in r.json()["detail"]
    assert _get(isolated, record_id).status == STATUS_PENDING
    assert store.read("SKU-A")["reorder_point"] == 100


def test_open_without_named_person_is_403(isolated):
    record_id, _ = _queue_write(isolated)

    assert client.post(f"/api/approvals/{record_id}/open").status_code == 403


def test_write_approval_end_to_end_with_trusted_identity(isolated, trusted_identity):
    record_id, store = _queue_write(isolated)
    appmod.WRITEBACK_STORES["erp"] = store

    opened = client.post(f"/api/approvals/{record_id}/open", headers=MORA)
    approved = client.post(f"/api/approvals/{record_id}?approved_by=impostor", headers=MORA)

    assert opened.status_code == 200
    assert opened.json()["opened_by"] == "c.mora"
    assert approved.status_code == 200, approved.text
    assert "firma de c.mora" in approved.json()["summary"]
    assert store.read("SKU-A")["reorder_point"] == 150
    done = _get(isolated, record_id)
    assert (done.status, done.acknowledged_by) == (STATUS_APPLIED, "c.mora")


def test_write_approval_without_registered_store_is_503(isolated, trusted_identity):
    record_id, _ = _queue_write(isolated)
    client.post(f"/api/approvals/{record_id}/open", headers=MORA)

    r = client.post(f"/api/approvals/{record_id}", headers=MORA)

    assert r.status_code == 503
    assert "no hay conector de escritura registrado para 'erp'" in r.json()["detail"]
    assert _get(isolated, record_id).status == STATUS_PENDING


def test_open_then_early_approve_is_409(isolated, trusted_identity):
    record_id, store = _queue_write(isolated, min_review=3600.0)
    appmod.WRITEBACK_STORES["erp"] = store
    client.post(f"/api/approvals/{record_id}/open", headers=MORA)

    r = client.post(f"/api/approvals/{record_id}", headers=MORA)

    assert r.status_code == 409
    assert "tiempo minimo de inspeccion" in r.json()["detail"]
    assert store.read("SKU-A")["reorder_point"] == 100


def test_write_approval_without_approval_secret_is_503_and_stays_pending(isolated, trusted_identity, monkeypatch):
    monkeypatch.delenv("LINCHPIN_APPROVAL_SECRET", raising=False)
    monkeypatch.delenv("LINCHPIN_ALLOW_UNSIGNED_APPROVALS", raising=False)
    record_id, store = _queue_write(isolated)
    appmod.WRITEBACK_STORES["erp"] = store
    client.post(f"/api/approvals/{record_id}/open", headers=MORA)

    r = client.post(f"/api/approvals/{record_id}", headers=MORA)

    assert r.status_code == 503
    assert "LINCHPIN_APPROVAL_SECRET" in r.json()["detail"]
    assert _get(isolated, record_id).status == STATUS_PENDING
    assert store.read("SKU-A")["reorder_point"] == 100


def test_unknown_id_is_404_on_every_queue_endpoint(isolated, trusted_identity):
    assert client.post("/api/approvals/no-existe", headers=MORA).status_code == 404
    assert client.post("/api/approvals/no-existe/open", headers=MORA).status_code == 404
    assert client.post("/api/approvals/no-existe/reject", headers=MORA).status_code == 404


# ---- vetar ------------------------------------------------------------------------


def test_reject_endpoint_marks_calibration(isolated, trusted_identity):
    record_id, store = _queue_write(isolated)

    r = client.post(f"/api/approvals/{record_id}/reject", params={"reason": "cambio el lead time"}, headers=MORA)

    assert r.status_code == 200
    done = _get(isolated, record_id)
    assert (done.status, done.acknowledged_by) == (STATUS_REJECTED, "c.mora")
    assert done.payload["veto"] == "calibracion"
    assert done.payload["reason"] == "cambio el lead time"
    assert store.read("SKU-A")["reorder_point"] == 100


def test_anonymous_veto_is_marked_unauthenticated(isolated):
    record_id, _ = _queue_write(isolated)

    client.post(f"/api/approvals/{record_id}/reject", params={"rejected_by": "m.rios"})

    assert _get(isolated, record_id).acknowledged_by == "sin autenticar: m.rios"


def test_a_cross_site_post_is_refused(isolated, trusted_identity):
    record_id, store = _queue_write(isolated)
    appmod.WRITEBACK_STORES["erp"] = store
    cross_site = {**MORA, "Sec-Fetch-Site": "cross-site"}

    assert client.post(f"/api/approvals/{record_id}/open", headers=cross_site).status_code == 403
    assert client.post(f"/api/approvals/{record_id}", headers=cross_site).status_code == 403
    assert client.post(f"/api/approvals/{record_id}/reject", headers=cross_site).status_code == 403
    assert _get(isolated, record_id).status == STATUS_PENDING


def test_two_identity_headers_are_not_a_person(isolated, trusted_identity):
    record_id, _ = _queue_write(isolated)

    r = client.post(f"/api/approvals/{record_id}/open",
                    headers=[("X-Auth-Subject", "c.mora"), ("X-Auth-Subject", "m.rios")])

    assert r.status_code == 403


def test_an_identity_with_markup_is_not_a_person(isolated, trusted_identity):
    record_id, _ = _queue_write(isolated)

    r = client.post(f"/api/approvals/{record_id}/open", headers={"X-Auth-Subject": "<b>c.mora</b>"})

    assert r.status_code == 403


def test_approving_an_auto_executed_write_is_409_not_500(isolated, trusted_identity):
    store = writeback.InMemoryStore({"SKU-A": {"reorder_point": 100}})
    cs = writeback.stage(store, "erp", {"SKU-A": {"reorder_point": 110}},
                         risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="cs-directo")
    policy = EdgePolicy(
        Charter("C1", "a.rojas", 1, 3000.0, frozenset({"reorder_point"})),
        {"reorder_point": Envelope("reorder_point", "m.rios", 2, 0.0, max_pct_change=0.2, max_loss=1500.0)},
    )
    ledger = AutonomyLedger(isolated)
    try:
        enforce_writeback_tier(store, cs, TIER_T1, ledger=ledger, policy=policy, exposure=10.0)
        (record,) = ledger.list_all()
    finally:
        ledger.close()

    assert client.post(f"/api/approvals/{record.id}", headers=MORA).status_code == 409


def test_reject_twice_is_409(isolated):
    record_id, _ = _queue_write(isolated)
    client.post(f"/api/approvals/{record_id}/reject")

    assert client.post(f"/api/approvals/{record_id}/reject").status_code == 409


def test_reject_requires_api_key_when_configured(isolated, monkeypatch):
    record_id, _ = _queue_write(isolated)
    monkeypatch.setattr(security, "API_KEY", "clave")

    assert client.post(f"/api/approvals/{record_id}/reject").status_code == 401
    assert client.post(f"/api/approvals/{record_id}/open").status_code == 401


# ---- pendientes de analisis ---------------------------------------------------------


def test_analysis_ack_prefers_the_authenticated_identity(isolated, trusted_identity):
    ledger = AutonomyLedger(isolated)
    try:
        record = ledger.record(tier=TIER_T2, status=STATUS_PENDING, event_type="stock_below_rop",
                               event_id="evt-1", summary="analisis")
    finally:
        ledger.close()

    r = client.post(f"/api/approvals/{record.id}?approved_by=otro", headers=MORA)

    assert r.status_code == 200
    assert _get(isolated, record.id).acknowledged_by == "c.mora"


def test_promotion_reject_prefers_the_authenticated_identity(isolated, trusted_identity):
    ledger = PromotionLedger(isolated)
    try:
        record = ledger.record(kind=KIND_PROMOTION, status=PROMOTION_STATUS_PENDING, event_type="stock_below_rop",
                               tool="inventory_optimization", from_tier=TIER_T2, to_tier="T1",
                               rationale="4 ciclos al 94%", evidence=())
    finally:
        ledger.close()

    r = client.post(f"/api/promotions/{record.id}/reject?rejected_by=otro", headers=MORA)

    assert r.status_code == 200
    assert r.json()["record"]["resolved_by"] == "c.mora"


# ---- Tower: revisar antes de firmar ---------------------------------------------------


def test_tower_renders_current_and_proposed_side_by_side(isolated, trusted_identity):
    _queue_write(isolated)

    html = client.get("/tower", headers=MORA).text

    assert "Vigente al proponer" in html
    assert "Propuesto" in html
    assert '<td>SKU-A</td><td>reorder_point</td><td>100</td>' in html
    assert '<td>SKU-A</td><td>reorder_point</td><td>150</td>' in html
    assert "demanda_diaria" in html and "12.5" in html


def test_tower_write_approve_starts_disabled_and_neutral(isolated, trusted_identity):
    record_id, _ = _queue_write(isolated, min_review=20.0)

    html = client.get("/tower", headers=MORA).text

    assert (f'<button class="btn write-approve-btn" data-approval-id="{record_id}" '
            'data-min-review="20" disabled') in html
    assert "btn-primary write-approve-btn" not in html
    assert f'<button class="btn write-open-btn" data-approval-id="{record_id}"' in html
    assert f'<button class="btn write-reject-btn" data-approval-id="{record_id}"' in html
    assert "Tiempo minimo de inspeccion: 20 s" in html


def test_tower_shows_why_the_item_is_queued(isolated, trusted_identity):
    _queue_write(isolated)

    html = client.get("/tower", headers=MORA).text

    assert "variacion 50% supera el tope 20%" in html


def test_tower_says_when_no_minimum_review_was_set(isolated, trusted_identity):
    _queue_write(isolated, min_review=0.0)

    html = client.get("/tower", headers=MORA).text

    assert "Sin tiempo minimo de inspeccion definido" in html


def test_tower_hides_write_details_from_an_anonymous_viewer(isolated):
    record_id, _ = _queue_write(isolated)

    html = client.get("/tower").text

    assert "Los valores y la firma se muestran solo a una persona autenticada" in html
    assert "<td>150</td>" not in html
    assert "demanda_diaria" not in html
    assert f'class="btn write-approve-btn" data-approval-id="{record_id}"' not in html
    assert f'class="btn write-reject-btn" data-approval-id="{record_id}"' in html


def test_tower_keeps_write_items_out_of_the_analysis_table(isolated):
    record_id, _ = _queue_write(isolated)

    html = client.get("/tower").text

    assert f'class="btn btn-primary approve-btn" data-approval-id="{record_id}"' not in html


def test_tower_t1_row_cites_the_authority_that_let_it_through(isolated):
    store = writeback.InMemoryStore({"SKU-A": {"reorder_point": 100}})
    cs = writeback.stage(store, "erp", {"SKU-A": {"reorder_point": 110}},
                         risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="cs-en-banda")
    policy = EdgePolicy(
        Charter("C1", "a.rojas", 1, 3000.0, frozenset({"reorder_point"})),
        {"reorder_point": Envelope("reorder_point", "m.rios", 2, 20.0, max_pct_change=0.2, max_loss=1500.0)},
    )
    ledger = AutonomyLedger(isolated)
    try:
        enforce_writeback_tier(store, cs, TIER_T1, ledger=ledger, policy=policy, exposure=100.0)
    finally:
        ledger.close()

    html = client.get("/tower").text

    assert "carta C1@v1 (firma a.rojas); banda reorder_point@v2 (dueno m.rios)" in html


def test_tower_escapes_what_the_proposal_carries(isolated, trusted_identity):
    store = writeback.InMemoryStore({"SKU-A": {"reorder_point": 100}})
    cs = writeback.stage(store, "erp", {"SKU-A": {"reorder_point": 150}},
                         risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="cs-xss")
    ledger = AutonomyLedger(isolated)
    try:
        enforce_writeback_tier(store, cs, TIER_T2, ledger=ledger, evidence={"nota": "<script>alert(1)</script>"})
    finally:
        ledger.close()

    html = client.get("/tower", headers=MORA).text

    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<script>alert(1)</script>" not in html
