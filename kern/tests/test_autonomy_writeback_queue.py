"""La cola de escrituras firmables (``scm_agent.autonomy``): lo que no pasa directo espera ahi a una
persona nombrada, y solo se aplica cuando esa persona lo abrio, espero el tiempo minimo y el dato no
cambio desde la propuesta.

Antes de esto el T2 de una escritura devolvia un HANDOFF y nada quedaba guardado: no habia contra que
aprobar (nota de ``webapp/app.py::api_approve_pending``). Sin ``ledger`` ni ``policy``,
``enforce_writeback_tier`` se comporta exactamente como antes -- eso tambien se prueba aca.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from nosilo_core import writeback
from nosilo_core.access import PRINCIPAL_HUMAN, PRINCIPAL_SERVICE, Principal
from nosilo_core.edge_policy import Charter, EdgePolicy, Envelope
from nosilo_core.guided import EXECUTED, HANDOFF
from scm_agent.autonomy import (
    RESERVED_SIGNER_IDS,
    STATUS_APPLIED,
    STATUS_AUTO_EXECUTED,
    STATUS_PENDING,
    STATUS_REJECTED,
    TIER_T1,
    TIER_T2,
    WRITEBACK_EVENT_TYPE,
    AutonomyLedger,
    approve_pending_writeback,
    enforce_writeback_tier,
    open_pending_writeback,
    reject_pending,
)

REVISORA = Principal(id="c.mora", kind=PRINCIPAL_HUMAN)


def _policy(min_review: float = 20.0, *, signers: frozenset[str] = frozenset()) -> EdgePolicy:
    charter = Charter("C1", "a.rojas", 1, 3000.0, frozenset({"reorder_point"}), signers=signers)
    band = Envelope("reorder_point", "m.rios", 2, min_review, max_pct_change=0.20, max_loss=1500.0)
    return EdgePolicy(charter, {"reorder_point": band})


def _staged(after, *, key="cs-1", tier=writeback.TIER_REVERSIBLE):
    store = writeback.InMemoryStore({"SKU-A": {"reorder_point": 100}})
    cs = writeback.stage(store, "erp", {"SKU-A": {"reorder_point": after}}, risk_tier=tier, idempotency_key=key)
    return store, cs


def _queued(after=150, *, min_review=20.0, signers=frozenset()):
    ledger = AutonomyLedger(":memory:")
    store, cs = _staged(after)
    outcome = enforce_writeback_tier(store, cs, TIER_T1, now=0.0, ledger=ledger,
                                     policy=_policy(min_review, signers=signers),
                                     exposure=500.0, evidence={"demanda_diaria": 12.5})
    (record,) = ledger.list_pending()
    return ledger, store, cs, record, outcome


# ---- enforce_writeback_tier: que pasa directo y que espera ---------------------------


def test_t1_in_band_auto_applies_citing_the_policy():
    ledger = AutonomyLedger(":memory:")
    store, cs = _staged(110)

    outcome = enforce_writeback_tier(store, cs, TIER_T1, now=0.0, ledger=ledger, policy=_policy(), exposure=500.0)

    assert outcome.status == EXECUTED
    assert store.read("SKU-A")["reorder_point"] == 110
    assert "carta C1@v1 (firma a.rojas); banda reorder_point@v2 (dueno m.rios)" in outcome.summary
    (record,) = ledger.list_all()
    assert record.status == STATUS_AUTO_EXECUTED
    assert record.payload["authority"].startswith("carta C1@v1")


def test_t1_out_of_band_goes_to_the_queue_with_breaches():
    ledger, store, cs, record, outcome = _queued(150)

    assert outcome.status == HANDOFF
    assert outcome.handoffs[0].data["pending_id"] == record.id
    assert store.read("SKU-A")["reorder_point"] == 100
    assert (record.tier, record.status, record.event_type) == (TIER_T2, STATUS_PENDING, WRITEBACK_EVENT_TYPE)
    assert any("variacion 50% supera el tope 20%" in r for r in record.payload["reasons"])
    assert record.payload["min_review_seconds"] == 20.0
    assert record.payload["exposure"] == 500.0
    assert record.payload["evidence"] == {"demanda_diaria": 12.5}
    assert writeback.changeset_from_dict(record.payload["changeset"]) == cs


def test_t2_with_ledger_queues_the_changeset_even_in_band():
    ledger = AutonomyLedger(":memory:")
    store, cs = _staged(110)

    enforce_writeback_tier(store, cs, TIER_T2, now=0.0, ledger=ledger, policy=_policy(), exposure=500.0)

    (record,) = ledger.list_pending()
    assert record.payload["reasons"][0] == "ruta T2: toda escritura pasa por firma"
    assert store.read("SKU-A")["reorder_point"] == 100


def test_t1_irreversible_with_ledger_goes_to_the_queue():
    ledger = AutonomyLedger(":memory:")
    store, cs = _staged(110, tier=writeback.TIER_IRREVERSIBLE)

    enforce_writeback_tier(store, cs, TIER_T1, now=0.0, ledger=ledger)

    (record,) = ledger.list_pending()
    assert "riesgo irreversible: siempre firma humana" in record.payload["reasons"]
    assert "sin politica de borde: nada pasa directo sin una carta firmada" in record.payload["reasons"]


def test_t1_with_ledger_but_no_policy_goes_to_the_queue():
    ledger = AutonomyLedger(":memory:")
    store, cs = _staged(110)

    outcome = enforce_writeback_tier(store, cs, TIER_T1, now=0.0, ledger=ledger)

    assert outcome.status == HANDOFF
    (record,) = ledger.list_pending()
    assert "sin politica de borde: nada pasa directo sin una carta firmada" in record.payload["reasons"]
    assert store.read("SKU-A")["reorder_point"] == 100


def test_t1_with_a_stale_before_is_not_applied_directly():
    ledger = AutonomyLedger(":memory:")
    store = writeback.InMemoryStore({"SKU-A": {"reorder_point": 5}})
    stale = writeback.Changeset("erp", (writeback.Change("SKU-A", "reorder_point", 100, 110),),
                                writeback.TIER_REVERSIBLE, "cs-viejo")

    outcome = enforce_writeback_tier(store, stale, TIER_T1, now=0.0, ledger=ledger, policy=_policy(), exposure=10.0)

    assert outcome.status == HANDOFF
    assert store.read("SKU-A")["reorder_point"] == 5
    (record,) = ledger.list_pending()
    assert any("el dato cambio desde la propuesta (SKU-A.reorder_point: el sistema dice 5)" in r
               for r in record.payload["reasons"])


def test_t1_without_ledger_and_a_stale_before_is_not_applied_either():
    store = writeback.InMemoryStore({"SKU-A": {"reorder_point": 5}})
    stale = writeback.Changeset("erp", (writeback.Change("SKU-A", "reorder_point", 100, 110),),
                                writeback.TIER_REVERSIBLE, "cs-viejo-2")

    outcome = enforce_writeback_tier(store, stale, TIER_T1, now=0.0)

    assert outcome.status == HANDOFF
    assert store.read("SKU-A")["reorder_point"] == 5


def test_without_ledger_behaviour_is_unchanged():
    store, cs = _staged(110)
    t2 = enforce_writeback_tier(store, cs, TIER_T2, now=0.0)
    assert t2.status == HANDOFF
    assert "nosilo_core.writeback.approve(changeset, approved_by)" in " ".join(t2.handoffs[0].steps)

    t1 = enforce_writeback_tier(store, cs, TIER_T1, now=0.0)
    assert t1.status == EXECUTED
    assert t1.summary.startswith("Auto-applied writeback to erp")


def test_queue_refuses_values_that_do_not_survive_json():
    ledger = AutonomyLedger(":memory:")
    store, cs = _staged(Decimal("120.5"))

    with pytest.raises(ValueError, match="no se puede guardar"):
        enforce_writeback_tier(store, cs, TIER_T2, now=0.0, ledger=ledger)
    assert ledger.list_pending() == []


def test_queue_refuses_evidence_that_is_not_json():
    ledger = AutonomyLedger(":memory:")
    store, cs = _staged(120)

    with pytest.raises(ValueError, match="evidencia"):
        enforce_writeback_tier(store, cs, TIER_T2, now=0.0, ledger=ledger, evidence={"x": object()})
    assert ledger.list_pending() == []


# ---- abrir, esperar, firmar ----------------------------------------------------------


def test_approve_writeback_requires_opening_first():
    ledger, store, _, record, _ = _queued()

    with pytest.raises(ValueError, match="no abrio este pendiente"):
        approve_pending_writeback(ledger, record.id, store, signer=REVISORA, now=100.0)


def test_approve_writeback_before_dwell_is_refused():
    ledger, store, _, record, _ = _queued()
    open_pending_writeback(ledger, record.id, REVISORA.id, now=10.0)

    with pytest.raises(ValueError, match="tiempo minimo de inspeccion: faltan 15 s"):
        approve_pending_writeback(ledger, record.id, store, signer=REVISORA, now=15.0)
    assert store.read("SKU-A")["reorder_point"] == 100
    assert ledger.get(record.id).status == STATUS_PENDING


def test_approve_writeback_requires_the_same_reviewer_who_opened():
    ledger, store, _, record, _ = _queued()
    open_pending_writeback(ledger, record.id, "otra.persona", now=10.0)

    with pytest.raises(ValueError, match="c.mora no abrio este pendiente"):
        approve_pending_writeback(ledger, record.id, store, signer=REVISORA, now=100.0)


def test_approve_writeback_applies_with_the_signer_name():
    ledger, store, cs, record, _ = _queued()
    open_pending_writeback(ledger, record.id, REVISORA.id, now=10.0)

    outcome = approve_pending_writeback(ledger, record.id, store, signer=REVISORA, now=31.0)

    assert outcome.status == EXECUTED
    assert "firma de c.mora" in outcome.summary
    assert store.read("SKU-A")["reorder_point"] == 150
    done = ledger.get(record.id)
    assert (done.status, done.acknowledged_by) == (STATUS_APPLIED, "c.mora")
    assert done.payload["audit_id"] == cs.idempotency_key


def test_approve_writeback_refuses_a_service_principal():
    ledger, store, _, record, _ = _queued()
    servicio = Principal(id="api-key-holder", kind=PRINCIPAL_SERVICE)
    open_pending_writeback(ledger, record.id, servicio.id, now=10.0)

    with pytest.raises(ValueError, match="persona nombrada"):
        approve_pending_writeback(ledger, record.id, store, signer=servicio, now=100.0)


def test_approve_writeback_refuses_on_drift():
    ledger, store, _, record, _ = _queued()
    otro = writeback.stage(store, "erp", {"SKU-A": {"reorder_point": 105}},
                           risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="cs-otro")
    writeback.apply(store, otro, now=1.0, auto_apply_reversible=True)
    open_pending_writeback(ledger, record.id, REVISORA.id, now=10.0)

    with pytest.raises(ValueError, match="el dato cambio desde la propuesta"):
        approve_pending_writeback(ledger, record.id, store, signer=REVISORA, now=100.0)
    assert store.read("SKU-A")["reorder_point"] == 105


def test_approve_writeback_after_expiry_is_refused():
    ledger, store, _, record, _ = _queued()
    open_pending_writeback(ledger, record.id, REVISORA.id, now=10.0)

    with pytest.raises(ValueError, match="vencio"):
        approve_pending_writeback(ledger, record.id, store, signer=REVISORA, now=90000.0)


def test_approve_twice_is_refused():
    ledger, store, _, record, _ = _queued()
    open_pending_writeback(ledger, record.id, REVISORA.id, now=10.0)
    approve_pending_writeback(ledger, record.id, store, signer=REVISORA, now=31.0)

    with pytest.raises(ValueError, match="no esta pendiente"):
        approve_pending_writeback(ledger, record.id, store, signer=REVISORA, now=40.0)


def test_only_a_signer_listed_in_the_charter_can_sign():
    ledger, store, _, record, _ = _queued(signers=frozenset({"j.perez"}))
    open_pending_writeback(ledger, record.id, REVISORA.id, now=10.0)

    with pytest.raises(ValueError, match="c.mora no esta entre los firmantes de la carta"):
        approve_pending_writeback(ledger, record.id, store, signer=REVISORA, now=100.0)
    assert store.read("SKU-A")["reorder_point"] == 100


def test_a_signer_listed_in_the_charter_signs():
    ledger, store, _, record, _ = _queued(signers=frozenset({"c.mora"}))
    open_pending_writeback(ledger, record.id, REVISORA.id, now=10.0)

    approve_pending_writeback(ledger, record.id, store, signer=REVISORA, now=100.0)

    assert store.read("SKU-A")["reorder_point"] == 150


class _VetoDuringCommit(writeback.InMemoryStore):
    """Un veto que llega mientras el conector escribe."""

    def __init__(self, records, *, ledger):
        super().__init__(records)
        self.ledger, self.record_id, self.veto_error = ledger, None, None

    def commit(self, changeset, approved_by):
        try:
            reject_pending(self.ledger, self.record_id, rejected_by="m.rios", now=50.0)
        except ValueError as exc:
            self.veto_error = str(exc)
        return super().commit(changeset, approved_by)


def test_a_veto_racing_the_apply_loses_cleanly():
    ledger = AutonomyLedger(":memory:")
    store = _VetoDuringCommit({"SKU-A": {"reorder_point": 100}}, ledger=ledger)
    cs = writeback.stage(store, "erp", {"SKU-A": {"reorder_point": 150}},
                         risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="cs-carrera")
    enforce_writeback_tier(store, cs, TIER_T1, now=0.0, ledger=ledger, policy=_policy(), exposure=500.0)
    (record,) = ledger.list_pending()
    store.record_id = record.id
    open_pending_writeback(ledger, record.id, REVISORA.id, now=10.0)

    approve_pending_writeback(ledger, record.id, store, signer=REVISORA, now=31.0)

    assert "no esta pendiente" in store.veto_error
    done = ledger.get(record.id)
    assert (done.status, done.acknowledged_by) == (STATUS_APPLIED, "c.mora")
    assert store.read("SKU-A")["reorder_point"] == 150


def test_a_failed_apply_returns_the_item_to_pending():
    class _Broken(writeback.InMemoryStore):
        def commit(self, changeset, approved_by):
            raise RuntimeError("conector caido")

    ledger = AutonomyLedger(":memory:")
    store = _Broken({"SKU-A": {"reorder_point": 100}})
    cs = writeback.stage(store, "erp", {"SKU-A": {"reorder_point": 150}},
                         risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="cs-caido")
    enforce_writeback_tier(store, cs, TIER_T2, now=0.0, ledger=ledger)
    (record,) = ledger.list_pending()
    open_pending_writeback(ledger, record.id, REVISORA.id, now=10.0)

    with pytest.raises(RuntimeError, match="conector caido"):
        approve_pending_writeback(ledger, record.id, store, signer=REVISORA, now=20.0)
    assert ledger.get(record.id).status == STATUS_PENDING


def test_set_payload_never_touches_a_resolved_record():
    ledger, store, cs, record, _ = _queued()
    open_pending_writeback(ledger, record.id, REVISORA.id, now=10.0)
    approve_pending_writeback(ledger, record.id, store, signer=REVISORA, now=31.0)

    with pytest.raises(ValueError, match="no esta pendiente"):
        ledger.set_payload(record.id, {"kind": "writeback"})
    assert ledger.get(record.id).payload["audit_id"] == cs.idempotency_key


def test_an_idempotent_skip_the_system_does_not_show_is_not_recorded_as_applied():
    ledger = AutonomyLedger(":memory:")
    store = writeback.InMemoryStore({"SKU-A": {"reorder_point": 100}})
    first = writeback.stage(store, "erp", {"SKU-A": {"reorder_point": 150}},
                            risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="cs-fantasma")
    writeback.apply(store, first, now=1.0, auto_apply_reversible=True)
    reset_outside_kern = writeback.stage(store, "erp", {"SKU-A": {"reorder_point": 100}},
                                         risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="cs-reset")
    writeback.apply(store, reset_outside_kern, now=2.0, auto_apply_reversible=True)
    again = writeback.stage(store, "erp", {"SKU-A": {"reorder_point": 150}},
                            risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="cs-fantasma")
    enforce_writeback_tier(store, again, TIER_T2, now=3.0, ledger=ledger)
    (record,) = ledger.list_pending()
    open_pending_writeback(ledger, record.id, REVISORA.id, now=10.0)

    with pytest.raises(ValueError, match="el sistema no muestra el cambio"):
        approve_pending_writeback(ledger, record.id, store, signer=REVISORA, now=20.0)
    assert ledger.get(record.id).status == STATUS_PENDING
    assert store.read("SKU-A")["reorder_point"] == 100


def test_the_anonymous_principal_is_not_a_named_person():
    ledger, store, _, record, _ = _queued()
    anonimo = Principal(id="anonymous", kind=PRINCIPAL_HUMAN)
    open_pending_writeback(ledger, record.id, anonimo.id, now=10.0)

    with pytest.raises(ValueError, match="persona nombrada"):
        approve_pending_writeback(ledger, record.id, store, signer=anonimo, now=100.0)


def test_the_webapp_anonymous_id_is_reserved():
    from webapp.principal import ANONYMOUS_ID

    assert ANONYMOUS_ID in RESERVED_SIGNER_IDS


def test_proposing_the_same_change_twice_reuses_the_pending_item():
    ledger = AutonomyLedger(":memory:")
    store, cs = _staged(150)

    first = enforce_writeback_tier(store, cs, TIER_T2, now=0.0, ledger=ledger)
    second = enforce_writeback_tier(store, cs, TIER_T2, now=1.0, ledger=ledger)

    assert len(ledger.list_pending()) == 1
    assert first.handoffs[0].data["pending_id"] == second.handoffs[0].data["pending_id"]


def test_a_review_time_longer_than_the_signing_window_is_flagged():
    _, _, _, record, _ = _queued(min_review=90000.0)

    assert any("no cabe en la ventana de firma" in r for r in record.payload["reasons"])


def test_nothing_is_written_when_the_decision_cannot_be_audited():
    ledger = AutonomyLedger(":memory:")
    store, cs = _staged(110)

    with pytest.raises(ValueError, match="no se puede guardar"):
        enforce_writeback_tier(store, cs, TIER_T1, now=0.0, ledger=ledger, policy=_policy(),
                               exposure=float("nan"))
    assert store.read("SKU-A")["reorder_point"] == 100
    assert ledger.list_all() == []


def test_unknown_record_is_a_key_error():
    ledger = AutonomyLedger(":memory:")

    with pytest.raises(KeyError):
        open_pending_writeback(ledger, "no-existe", REVISORA.id, now=0.0)


# ---- vetar es calibrar ------------------------------------------------------------


def test_reject_is_recorded_as_calibration():
    ledger, store, _, record, _ = _queued()

    rejected = reject_pending(ledger, record.id, rejected_by="c.mora", reason="cambio el lead time", now=5.0)

    assert rejected.status == STATUS_REJECTED
    assert rejected.acknowledged_by == "c.mora"
    assert rejected.payload["veto"] == "calibracion"
    assert rejected.payload["reason"] == "cambio el lead time"
    assert store.read("SKU-A")["reorder_point"] == 100
    assert ledger.list_pending() == []


def test_reject_works_for_an_analysis_item():
    ledger = AutonomyLedger(":memory:")
    record = ledger.record(tier=TIER_T2, status=STATUS_PENDING, event_type="stock_below_rop", event_id="e1",
                           summary="analisis", now=datetime(2026, 10, 31, tzinfo=timezone.utc))

    rejected = reject_pending(ledger, record.id, rejected_by="c.mora",
                              now=datetime(2026, 10, 31, 0, 1, tzinfo=timezone.utc).timestamp())

    assert rejected.status == STATUS_REJECTED
    assert rejected.payload == {"veto": "calibracion", "reason": ""}


def test_acknowledge_refuses_a_writeback_item():
    ledger, _, _, record, _ = _queued()

    with pytest.raises(ValueError, match="es una escritura"):
        ledger.acknowledge(record.id, "c.mora", now=datetime.fromtimestamp(5.0, tz=timezone.utc))


# ---- migracion -------------------------------------------------------------------


def test_legacy_ledger_gets_the_payload_column(tmp_path):
    path = tmp_path / "autonomy.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE autonomy_actions (id TEXT PRIMARY KEY, tier TEXT NOT NULL, status TEXT NOT NULL,"
        " event_type TEXT NOT NULL, event_id TEXT NOT NULL, sku TEXT, tool TEXT, summary TEXT NOT NULL,"
        " created_at TEXT NOT NULL, acknowledged_by TEXT, acknowledged_at TEXT, expires_at TEXT)"
    )
    conn.execute(
        "INSERT INTO autonomy_actions (id, tier, status, event_type, event_id, summary, created_at)"
        " VALUES ('viejo', 'T2', 'pending', 'stock_below_rop', 'e0', 'fila previa', '2026-10-01T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()

    ledger = AutonomyLedger(path)
    try:
        assert ledger.get("viejo").payload is None
        nuevo = ledger.record(tier=TIER_T2, status=STATUS_PENDING, event_type="writeback", event_id="k",
                              summary="nuevo", payload={"kind": "writeback"})
        assert ledger.get(nuevo.id).payload == {"kind": "writeback"}
    finally:
        ledger.close()


def test_cross_timezone_10h_wait_with_120s_ed25519_signature(tmp_path, monkeypatch):
    import json

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from nosilo_core.approver_keys import encode_public_key
    from scm_agent.autonomy import DEFAULT_TTL_SECONDS

    assert DEFAULT_TTL_SECONDS == 86400.0
    priv = Ed25519PrivateKey.generate()
    keys_file = tmp_path / "approvers.json"
    keys_file.write_text(json.dumps({REVISORA.id: encode_public_key(priv.public_key())}), encoding="utf-8")
    monkeypatch.setenv("LINCHPIN_APPROVAL_SCHEME", "ed25519")
    monkeypatch.setenv("LINCHPIN_APPROVER_KEYS", str(keys_file))

    ledger = AutonomyLedger(tmp_path / "autonomy.sqlite3")
    try:
        store, cs = _staged(150, key="tz-10h")
        enforce_writeback_tier(store, cs, TIER_T1, now=0.0, ledger=ledger, policy=_policy(min_review=10.0), exposure=500.0)
        (rec,) = ledger.list_pending()

        t_open = 36000.0  # 10 hours later across timezones
        open_pending_writeback(ledger, rec.id, REVISORA.id, now=t_open)
        t_sign = t_open + 12.0
        approval = writeback.sign_approval(cs, REVISORA.id, priv, now=t_sign, ttl_seconds=120.0)

        out = approve_pending_writeback(ledger, rec.id, store, signer=REVISORA, now=t_sign + 1.0, approval=approval)
        assert out.status == EXECUTED
        assert store.read("SKU-A")["reorder_point"] == 150
    finally:
        ledger.close()


def test_concurrent_review_limit_and_close_pending_writeback():
    from scm_agent.autonomy import close_pending_writeback

    ledger = AutonomyLedger(":memory:")
    store1, cs1 = _staged(150, key="cr-1")
    _, cs2 = _staged(160, key="cr-2")
    enforce_writeback_tier(store1, cs1, TIER_T2, now=0.0, ledger=ledger)
    enforce_writeback_tier(store1, cs2, TIER_T2, now=1.0, ledger=ledger)
    r1, r2 = ledger.list_pending()

    open_pending_writeback(ledger, r1.id, REVISORA.id, now=2.0)
    with pytest.raises(ValueError, match="revision abierta"):
        open_pending_writeback(ledger, r2.id, REVISORA.id, now=3.0)

    close_pending_writeback(ledger, r1.id, closed_by=REVISORA.id)
    opened2 = open_pending_writeback(ledger, r2.id, REVISORA.id, now=4.0)
    assert opened2.payload["opened_by"] == REVISORA.id
