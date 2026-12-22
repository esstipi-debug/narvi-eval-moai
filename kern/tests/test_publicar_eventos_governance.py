"""Tests for live & sample governance-limit event emission in ``scm_agent.publicar_eventos``."""

from __future__ import annotations

import importlib.util
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from nosilo_core.governance_limits import (
    DeploymentLevel,
    DutyClass,
    InterventionLock,
    ShiftCapacityPolicy,
    ShiftLoadSnapshot,
    WorkflowDeploymentEnvelope,
    reject_person_identifiers,
)
from nosilo_core.writeback_store import AppendOnlyJournal
from scm_agent import publicar_eventos
from scm_agent.autonomy import AutonomyLedger
from scm_agent.events import Event, EventLedger

MELLON_ENVELOPE = Path(
    os.environ.get("NARVI_MELLON_CONTRACT_PATH")
    or (Path(__file__).resolve().parents[2] / "contracts" / "event-envelope" / "envelope.py")
)
T0 = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)


def _load_mellon_verifier():
    if not MELLON_ENVELOPE.is_file():
        pytest.skip("Reference envelope.py not found on disk")
    spec = importlib.util.spec_from_file_location("mellon_envelope_ref_pub_gov", MELLON_ENVELOPE)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _assert_zero_floats(value: Any, path: str = "$") -> None:
    assert not isinstance(value, float), f"Unexpected float at {path}: {value!r}"
    if isinstance(value, dict):
        for k, v in value.items():
            _assert_zero_floats(v, f"{path}.{k}")
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _assert_zero_floats(item, f"{path}[{idx}]")


def _seed_operational_sources(base: Path) -> tuple[Path, Path, Path]:
    from examples.run_publicar_eventos import _avisos, _cola, _escrituras

    ev_db = base / "eventos.sqlite3"
    au_db = base / "autonomia.sqlite3"
    wr_db = base / "escrituras.sqlite3"
    ev = EventLedger(ev_db)
    _avisos(ev)
    au = AutonomyLedger(au_db)
    _cola(au)
    au.close()
    wr = AppendOnlyJournal(wr_db)
    _escrituras(wr)
    wr.close()
    return ev_db, au_db, wr_db


def test_default_cli_remains_backward_compatible_without_con_gobernanza(tmp_path: Path) -> None:
    ev_db = tmp_path / "eventos.sqlite3"
    EventLedger(ev_db).emit(
        Event(
            type="rop_breach",
            severity="high",
            source="monitor",
            dedup_key="rop:SKU-1",
            sku="SKU-1",
            payload={"posicion": 10.0},
            ts=T0,
        )
    )
    out = tmp_path / "default.jsonl"
    code = publicar_eventos.main(["--eventos", str(ev_db), "--salida", str(out)])
    assert code == 0

    mellon = _load_mellon_verifier()
    sobres = mellon.read_jsonl(out)
    assert mellon.verify_stream(sobres) == []
    assert len(sobres) == 1
    assert not any(s["event_type"].startswith("governance.") for s in sobres)


def test_con_gobernanza_emits_sealed_deterministic_governance_limits_verified_by_mellon(tmp_path: Path) -> None:
    ev_db, au_db, wr_db = _seed_operational_sources(tmp_path)
    out_a = tmp_path / "kern_a.jsonl"
    out_b = tmp_path / "kern_b.jsonl"

    args_base = [
        "--eventos",
        str(ev_db),
        "--autonomia",
        str(au_db),
        "--escrituras",
        str(wr_db),
        "--con-gobernanza",
    ]
    assert publicar_eventos.main([*args_base, "--salida", str(out_a)]) == 0
    assert publicar_eventos.main([*args_base, "--salida", str(out_b)]) == 0

    raw_a = out_a.read_text(encoding="utf-8")
    assert raw_a == out_b.read_text(encoding="utf-8")

    mellon = _load_mellon_verifier()
    sobres = mellon.read_jsonl(out_a)
    assert mellon.verify_stream(sobres) == []
    assert mellon.main(["verify", str(out_a)]) == 0
    _assert_zero_floats(sobres)

    gov = [s for s in sobres if s["event_type"].startswith("governance.")]
    tipos = {s["event_type"] for s in gov}
    assert {
        "governance.deployment_level.capped",
        "governance.deployment_level.promoted",
        "governance.deployment_level.demoted",
        "governance.shift_load.throttled",
        "governance.shift_load.saturated",
        "governance.intervention_lock.acquired",
        "governance.intervention_lock.blocked_overwrite",
        "governance.intervention_lock.released",
    } <= tipos

    for s in gov:
        assert s["producer"] == "kern"
        assert s["stream"] == "operacion"
        assert s["actor"]["seal"] is None
        reject_person_identifiers(s["payload"], context=s["event_id"])
        if s["event_type"].startswith("governance.shift_load."):
            assert all(obj["type"] == "shift" for obj in s["objects"])
            assert s["kind"] == "alert"
            assert s["payload"]["state"] in ("THROTTLED_DIGEST", "SATURATED_PAUSE")

    # Verify exact expected deployment & lock payload shapes
    dep_demoted = next(s for s in gov if s["event_type"] == "governance.deployment_level.demoted")
    assert dep_demoted["kind"] == "alert"
    assert dep_demoted["payload"] == {
        "workflow_id": "pricing_rebalance",
        "action": "demoted",
        "level": 1,
        "max_allowed_level": 4,
        "reason_code": "unwind_rate_exceeded",
    }

    lock_blocked = next(s for s in gov if s["event_type"] == "governance.intervention_lock.blocked_overwrite")
    assert lock_blocked["kind"] == "alert"
    assert lock_blocked["signature_ref"] is None
    assert lock_blocked["actor"] == {"type": "system", "role": "governance-engine", "seal": None}
    assert lock_blocked["payload"]["lock_id"] == "lk-erp-104"


def test_live_governance_sources_and_hmac_seal_and_normal_shift_skip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LINCHPIN_EVENT_SEAL_KEY", "test-secret-seal-key")

    env = WorkflowDeploymentEnvelope(
        workflow_id="replenishment",
        current_level=DeploymentLevel.L2_TASK_AUGMENT,
        max_allowed_level=DeploymentLevel.L4_E2E_SUPERVISED,
    )
    pol = ShiftCapacityPolicy(
        workflow_class="replenishment",
        shift_id="day",
        max_pending_t2_per_shift=10,
        max_reviews_per_hour=20,
        materiality_floor_minor=25_000,
    )
    snap_normal = ShiftLoadSnapshot(
        workflow_class="replenishment",
        shift_id="day",
        pending_t2_count=5,
        reviews_last_hour=8,
        expired_count_in_window=0,
        total_decided_or_expired_in_window=10,
        after_hours_count_in_window=0,
        total_events_in_window=10,
        observed_at_utc="2026-12-13T12:05:00Z",
    )
    snap_throttled = ShiftLoadSnapshot(
        workflow_class="replenishment",
        shift_id="night",
        pending_t2_count=12,
        reviews_last_hour=10,
        expired_count_in_window=2,
        total_decided_or_expired_in_window=10,
        after_hours_count_in_window=3,
        total_events_in_window=10,
        observed_at_utc="2026-12-13T12:10:00Z",
    )
    pol_night = ShiftCapacityPolicy(
        workflow_class="replenishment",
        shift_id="night",
        max_pending_t2_per_shift=10,
        max_reviews_per_hour=20,
        materiality_floor_minor=25_000,
    )
    lock = InterventionLock(
        lock_id="lk-live-1",
        target="erp",
        entity_id="SKU-55",
        field="safety_stock",
        locked_by_role="shift-lead",
        locked_by_seal="raw-shift-lead-credential",
        duty_class=DutyClass.ASSURE,
        reason_code="manual_audit_hold",
        created_at_epoch=1797163200,
        expires_at_epoch=1797166800,
        signature_ref="sig-live-1",
    )

    sobres = publicar_eventos.publicar(
        limites_gobernanza={
            "deployment_events": [
                {
                    "envelope": env,
                    "action": "promoted",
                    "level": 3,
                    "reason_code": "clean_cycles_verified",
                    "signature_ref": "sig-prom-live",
                    "actor_role": "ops-director",
                    "actor_seal": "raw-director-credential",
                    "occurred_at": "2026-12-13T12:01:00Z",
                }
            ],
            "shift_loads": [
                (pol, snap_normal),
                (pol_night, snap_throttled),
            ],
            "intervention_locks": [
                {"action": "acquired", "lock": lock, "occurred_at_epoch": 1797163200},
                {"action": "blocked_overwrite", "lock": lock, "occurred_at_epoch": 1797163500},
            ],
        },
        clave_sello=publicar_eventos.clave_del_entorno(),
    )

    mellon = _load_mellon_verifier()
    assert mellon.verify_stream(sobres) == []
    _assert_zero_floats(sobres)
    raw_dump = json.dumps(sobres, ensure_ascii=False)
    assert "raw-shift-lead-credential" not in raw_dump
    assert "raw-director-credential" not in raw_dump

    shift_events = [s for s in sobres if s["event_type"].startswith("governance.shift_load.")]
    assert len(shift_events) == 1
    assert shift_events[0]["payload"]["shift_id"] == "night"
    assert shift_events[0]["event_type"] == "governance.shift_load.throttled"

    person_seals = [s["actor"]["seal"] for s in sobres if s["actor"]["type"] == "person"]
    assert len(person_seals) == 2
    assert all(isinstance(seal, str) and len(seal) == 64 for seal in person_seals)


def test_cli_limites_gobernanza_json_works_standalone_and_with_con_gobernanza(tmp_path: Path) -> None:
    lock_start = int(datetime(2026, 12, 13, 12, 1, tzinfo=timezone.utc).timestamp())
    limits_path = tmp_path / "limits.json"
    limits_path.write_text(
        json.dumps(
            {
                "deployment_events": [
                    {
                        "action": "capped",
                        "workflow_id": "replenishment",
                        "level": 2,
                        "max_allowed_level": 4,
                        "reason_code": "deployment_level_capped_to_t2",
                        "occurred_at": "2026-12-13T12:00:00Z",
                    },
                    {
                        "action": "capped",
                        "workflow_id": "replenishment",
                        "level": 1,
                        "max_allowed_level": 4,
                        "reason_code": "manual_cap_tightened",
                        "occurred_at": "2026-12-13T12:03:00Z",
                    },
                ],
                "shift_loads": [
                    {
                        "policy": {
                            "workflow_class": "receiving",
                            "shift_id": "night",
                            "max_pending_t2_per_shift": 10,
                            "max_reviews_per_hour": 15,
                            "materiality_floor_minor": 40000,
                        },
                        "snapshot": {
                            "workflow_class": "receiving",
                            "shift_id": "night",
                            "pending_t2_count": 16,
                            "reviews_last_hour": 18,
                            "expired_count_in_window": 6,
                            "total_decided_or_expired_in_window": 10,
                            "after_hours_count_in_window": 4,
                            "total_events_in_window": 10,
                            "observed_at_utc": "2026-12-13T12:02:00Z",
                        },
                    }
                ],
                "intervention_locks": [
                    {
                        "action": "acquired",
                        "occurred_at_epoch": lock_start,
                        "lock": {
                            "lock_id": "lk-json-1",
                            "target": "erp",
                            "entity_id": "SKU-9",
                            "field": "safety_stock",
                            "locked_by_role": "shift-lead",
                            "duty_class": "assure",
                            "reason_code": "physical_count_hold",
                            "created_at_epoch": lock_start,
                            "expires_at_epoch": lock_start + 3600,
                            "signature_ref": "sig-json-1",
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    out_solo = tmp_path / "solo.jsonl"
    assert publicar_eventos.main(["--limites-gobernanza", str(limits_path), "--salida", str(out_solo)]) == 0
    mellon = _load_mellon_verifier()
    sobres_solo = mellon.read_jsonl(out_solo)
    assert mellon.verify_stream(sobres_solo) == []
    assert [s["event_type"] for s in sobres_solo] == [
        "governance.deployment_level.capped",
        "governance.intervention_lock.acquired",
        "governance.shift_load.saturated",
        "governance.deployment_level.capped",
    ]

    # Combined with --con-gobernanza: uses live limits without duplicating sample limits
    out_combo = tmp_path / "combo.jsonl"
    assert (
        publicar_eventos.main(
            ["--limites-gobernanza", str(limits_path), "--con-gobernanza", "--salida", str(out_combo)]
        )
        == 0
    )
    sobres_combo = mellon.read_jsonl(out_combo)
    assert mellon.verify_stream(sobres_combo) == []
    gov_ids = [s["event_id"] for s in sobres_combo if s["event_type"].startswith("governance.")]
    assert len(gov_ids) == 4


def test_missing_or_malformed_limites_gobernanza_fails_closed(tmp_path: Path) -> None:
    missing = tmp_path / "no-existe.json"
    out = tmp_path / "out.jsonl"
    with pytest.raises(FileNotFoundError, match="no existe la fuente"):
        publicar_eventos.publicar_desde(limites_gobernanza=missing)
    assert publicar_eventos.main(["--limites-gobernanza", str(missing), "--salida", str(out)]) == 1
    assert not out.exists()

    malformed = tmp_path / "bad.json"
    malformed.write_text("{not-json", encoding="utf-8")
    assert publicar_eventos.main(["--limites-gobernanza", str(malformed), "--salida", str(out)]) == 1
    assert not out.exists()


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"deployment_events": [{"action": "capped", "workflow_id": "wf", "level": 2.0, "max_allowed_level": 4, "reason_code": "x"}]},
        {"shift_loads": [{"workflow_class": "wf", "shift_id": "day", "state": "THROTTLED_DIGEST", "trigger_reasons": [], "pending_t2_count": 5, "reviews_last_hour": 5, "ttl_expiry_rate_bps": 2500, "after_hours_share_bps": 1000, "observed_at_utc": "2026-12-13T12:00:00Z", "operator_id": "alice"}]},
        {"shift_loads": [{"workflow_class": "wf", "shift_id": "day", "state": "THROTTLED_DIGEST", "trigger_reasons": [], "pending_t2_count": 5, "reviews_last_hour": 5, "ttl_expiry_rate_bps": 12000, "after_hours_share_bps": 1000, "observed_at_utc": "2026-12-13T12:00:00Z"}]},
        {"intervention_locks": [{"action": "acquired", "lock": {"lock_id": "lk-bad", "target": "erp", "entity_id": "SKU-1", "field": "safety_stock", "locked_by_role": "shift-lead", "duty_class": "run", "reason_code": "x", "created_at_epoch": 1797163200, "expires_at_epoch": 1797166800, "signature_ref": "sig-1"}}]},
        {"unknown_key": []},
    ],
)
def test_limites_gobernanza_fail_closed_on_floats_person_ids_and_invalid_bounds(
    tmp_path: Path,
    bad_payload: dict[str, Any],
) -> None:
    bad_file = tmp_path / "bad_limits.json"
    bad_file.write_text(json.dumps(bad_payload), encoding="utf-8")
    out = tmp_path / "never_written.jsonl"
    assert publicar_eventos.main(["--limites-gobernanza", str(bad_file), "--salida", str(out)]) == 1
    assert not out.exists()

    with pytest.raises((ValueError, TypeError)):
        publicar_eventos.publicar(limites_gobernanza=bad_payload)
