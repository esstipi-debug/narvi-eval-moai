"""Costura Level-0 consumer for quarantined document ``event-envelope/1`` streams.

Maintains strict repo isolation (repo isolation rule: zero private imports from Kern).
Reads serialized ``event-envelope/1`` JSONL emitted by a quarantined extractor, verifies
the SHA-256 hash chain and float-free canonical encoding fail-closed, independently
re-verifies PO-to-supplier binding, and publishes Costura's own chained envelopes.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from erp_control_seam.publicar_eventos import (
    PRODUCTOR,
    huella,
    sellar,
    verificar_cadena,
)


def _reject_float(token: str) -> float:
    raise ValueError(f"floating-point number {token!r} forbidden in event-envelope/1")


@dataclass(frozen=True)
class CosturaDocDecision:
    doc_id: str
    po_number: str
    supplier_id: str
    accepted: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class CosturaDocIntakeResult:
    accepted_proposals: tuple[CosturaDocDecision, ...]
    blocked_alerts: tuple[CosturaDocDecision, ...]
    envelopes: tuple[dict[str, Any], ...]


def _read_and_verify_jsonl(path: Path) -> list[dict[str, Any]]:
    raw_envelopes: list[dict[str, Any]] = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        obj = json.loads(line, parse_float=_reject_float)
        if not isinstance(obj, dict):
            raise ValueError(f"{path}:{line_no}: expected JSON object")
        if "payload" in obj and obj.get("payload_sha256") != huella(obj["payload"]):
            raise ValueError(f"{path}:{line_no}: payload_sha256 huella mismatch")
        raw_envelopes.append(obj)

    chain_errors = verificar_cadena(raw_envelopes)
    if chain_errors:
        raise ValueError(f"cadena rota en {path}: {'; '.join(chain_errors)}")
    return raw_envelopes


def ingest_quarantined_doc_stream(
    stream_path: str | Path,
    *,
    known_po_suppliers: Mapping[str, str],
    occurred_at: str | None = None,
) -> CosturaDocIntakeResult:
    """Verify an incoming quarantined doc stream and emit Costura's gated envelopes."""
    src = Path(stream_path)
    incoming = _read_and_verify_jsonl(src)
    ts = occurred_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    accepted: list[CosturaDocDecision] = []
    blocked: list[CosturaDocDecision] = []
    sealed: list[dict[str, Any]] = []

    for env in incoming:
        payload = env.get("payload") or {}
        doc_id = str(payload.get("doc_id") or env.get("event_id") or "unknown")
        po_number = str(payload.get("po_number") or "")
        supplier_id = str(payload.get("supplier_id") or "")
        upstream_status = str(payload.get("status") or "")
        reasons = list(payload.get("rejection_reasons") or [])

        if payload.get("injection_detected") and "hostile_prompt_injection" not in reasons:
            reasons.append("hostile_prompt_injection")

        expected_supplier = known_po_suppliers.get(po_number)
        if not po_number or expected_supplier is None:
            if "unknown_po_number" not in reasons:
                reasons.append("unknown_po_number")
        elif supplier_id != expected_supplier and "supplier_po_mismatch" not in reasons:
            reasons.append("supplier_po_mismatch")

        is_accepted = upstream_status == "promoted" and env.get("kind") == "proposal" and not reasons
        decision = CosturaDocDecision(
            doc_id=doc_id,
            po_number=po_number,
            supplier_id=supplier_id,
            accepted=is_accepted,
            reasons=tuple(reasons),
        )
        if is_accepted:
            accepted.append(decision)
            kind = "proposal"
            etype = "costura.doc.staged"
            summary = f"Costura staged verified doc {doc_id} for {po_number} awaiting named signature."
        else:
            blocked.append(decision)
            kind = "alert"
            etype = "costura.doc.blocked"
            summary = f"Costura blocked doc {doc_id} for {po_number or 'unknown-po'}: {', '.join(decision.reasons)}."

        objects = [{"type": "document", "id": doc_id}]
        if po_number:
            objects.append({"type": "po", "id": po_number})
        next_env = sellar(
            {
                "producer": PRODUCTOR,
                "stream": "ingesta-documental",
                "event_id": f"costura-doc:{doc_id}",
                "event_type": etype,
                "kind": kind,
                "actor": {"type": "system", "role": "costura-gate", "seal": None},
                "objects": objects,
                "summary": summary[:280],
                "occurred_at": env.get("occurred_at") or ts,
                "recorded_at": ts,
                "signature_ref": None,
                "payload": {
                    "doc_id": doc_id,
                    "po_number": po_number,
                    "supplier_id": supplier_id,
                    "accepted": is_accepted,
                    "reasons": list(decision.reasons),
                    "upstream_hash": str(env.get("hash") or ""),
                },
            },
            sealed[-1] if sealed else None,
        )
        sealed.append(next_env)

    return CosturaDocIntakeResult(
        accepted_proposals=tuple(accepted),
        blocked_alerts=tuple(blocked),
        envelopes=tuple(sealed),
    )
