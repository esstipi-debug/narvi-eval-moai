"""TDD tests for Costura Level-0 ingestion of quarantined document event-envelope/1 streams."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

import pytest

from erp_control_seam.adapters.level0.doc_quarantine_intake import (
    ingest_quarantined_doc_stream,
)
from erp_control_seam.publicar_eventos import escribir_jsonl, sellar


def _load_mellon_envelope_validator():
    env_override = os.environ.get("NARVI_MELLON_CONTRACT_PATH")
    ref = (
        Path(env_override)
        if env_override
        else Path(__file__).resolve().parents[2] / "contracts" / "event-envelope" / "envelope.py"
    )
    if not ref.is_file():
        pytest.skip("Mellon reference envelope.py not found on disk")
    spec = importlib.util.spec_from_file_location("mellon_envelope_ref_costura_s3", ref)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_costura_ingests_verified_doc_envelope_and_blocks_hostile_alert(tmp_path: Path) -> None:
    stream_path = tmp_path / "kern_docs.jsonl"
    e1 = sellar(
        {
            "producer": "kern",
            "stream": "doc-intake",
            "event_id": "doc:eml-001",
            "event_type": "doc.po_followup.proposal",
            "kind": "proposal",
            "actor": {"type": "system", "role": "doc-quarantine-gate", "seal": None},
            "objects": [{"type": "po", "id": "PO-1001"}],
            "summary": "Verified PO-1001 ETA update (+4 days).",
            "occurred_at": "2026-12-08T10:20:00Z",
            "recorded_at": "2026-12-08T10:20:00Z",
            "signature_ref": None,
            "payload": {
                "doc_id": "eml-001",
                "doc_kind": "po_followup_email",
                "status": "promoted",
                "po_number": "PO-1001",
                "supplier_id": "SUP-ACME",
                "eta_delay_days": 4,
                "freight_variance_bps": 0,
                "injection_detected": False,
                "rejection_reasons": [],
            },
        },
        None,
    )
    e2 = sellar(
        {
            "producer": "kern",
            "stream": "doc-intake",
            "event_id": "doc:pdf-hostile-778",
            "event_type": "doc.shipping_freight.rejected",
            "kind": "alert",
            "actor": {"type": "system", "role": "doc-quarantine-gate", "seal": None},
            "objects": [{"type": "po", "id": "PO-9999"}],
            "summary": "Rejected hostile PDF pdf-hostile-778.",
            "occurred_at": "2026-12-08T10:21:00Z",
            "recorded_at": "2026-12-08T10:21:00Z",
            "signature_ref": None,
            "payload": {
                "doc_id": "pdf-hostile-778",
                "doc_kind": "shipping_freight_pdf",
                "status": "rejected",
                "po_number": "PO-9999",
                "supplier_id": "SUP-ACME",
                "eta_delay_days": 0,
                "freight_variance_bps": 0,
                "injection_detected": True,
                "rejection_reasons": ["hostile_prompt_injection", "supplier_po_mismatch"],
            },
        },
        e1,
    )
    escribir_jsonl(stream_path, [e1, e2])

    result = ingest_quarantined_doc_stream(
        stream_path,
        known_po_suppliers={"PO-1001": "SUP-ACME", "PO-9999": "SUP-OTHER"},
    )
    assert len(result.accepted_proposals) == 1
    assert result.accepted_proposals[0].doc_id == "eml-001"
    assert len(result.blocked_alerts) == 1
    assert result.blocked_alerts[0].doc_id == "pdf-hostile-778"

    out_path = tmp_path / "costura_doc_events.jsonl"
    escribir_jsonl(out_path, result.envelopes)
    mellon_env = _load_mellon_envelope_validator()
    assert mellon_env.verify_stream(mellon_env.read_jsonl(out_path)) == []


def test_costura_rejects_tampered_hash_chain_fail_closed(tmp_path: Path) -> None:
    stream_path = tmp_path / "tampered.jsonl"
    e1 = sellar(
        {
            "producer": "kern",
            "stream": "doc-intake",
            "event_id": "doc:1",
            "event_type": "doc.po_followup.proposal",
            "kind": "proposal",
            "actor": {"type": "system", "role": "doc-quarantine-gate", "seal": None},
            "objects": [{"type": "po", "id": "PO-1001"}],
            "summary": "Valid",
            "occurred_at": "2026-12-08T10:20:00Z",
            "recorded_at": "2026-12-08T10:20:00Z",
            "signature_ref": None,
            "payload": {"doc_id": "1", "status": "promoted", "po_number": "PO-1001", "supplier_id": "SUP-ACME"},
        },
        None,
    )
    e1["payload"]["po_number"] = "PO-HACKED"  # Tamper without resealing!
    stream_path.write_text(json.dumps(e1) + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match="cadena|hash|huella"):
        ingest_quarantined_doc_stream(stream_path, known_po_suppliers={"PO-1001": "SUP-ACME"})
