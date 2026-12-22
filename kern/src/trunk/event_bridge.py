"""Offline ``event-envelope/1`` ecosystem bridge for the Narvi Canonical Operational Trunk.

Pure, deterministic, 0 network I/O, 0 LLM. Implements the public ``event-envelope/1``
contract shared across ``Mellon`` (``contracts/event-envelope/``), ``erp-control-seam``
(``publicar_eventos.py``), and ``Kern`` (``nosilo_core.sobre`` / ``scm_agent.publicar_eventos``):

- Canonical JSON: keys sorted by code point, compact separators ``(",", ":")``,
  UTF-8 (``ensure_ascii=False``), strict ``allow_nan=False``, and ZERO floating-point
  numbers anywhere in the envelope.
- Chained stream hashing: ``seq`` starts at 1 with ``prev_hash == "GENESIS"``,
  ``payload_sha256`` hashes canonical ``payload``, and ``hash`` hashes the canonical
  envelope without ``hash``.
- Strict Data Fencing: when ``private_vault`` is supplied, ``assert_no_vault_leak``
  runs fail-closed over the finalized envelope so BATNA/walk-away/salt secrets can
  NEVER leave in an event envelope.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from nosilo_core.guided import ESCALATED, EXECUTED
from nosilo_core.writeback import Approval
from src.negotiation.contracts import (
    DataFencingViolation,
    PrivateReservationVault,
    assert_no_vault_leak,
)
from src.negotiation.level0_audit import (
    CLEAN,
    NOT_EVALUABLE,
    VIOLATIONS,
    NegotiationAssertionResult,
    audit_results_sha256,
)
from src.trunk.types import CoupledDecisionDossier

# --- event-envelope/1 contract constants (identical to mellon/contracts/event-envelope/envelope.py) ---

CONTRACT: str = "event-envelope/1"
GENESIS: str = "GENESIS"
KINDS: tuple[str, ...] = ("record", "alert", "proposal", "signature", "execution", "undo")
SIGNED_KINDS: tuple[str, ...] = ("signature", "execution", "undo")
ACTOR_TYPES: tuple[str, ...] = ("person", "agent", "system")
ACTOR_FIELDS: tuple[str, ...] = ("type", "role", "seal")
REQUIRED_FIELDS: tuple[str, ...] = (
    "contract",
    "producer",
    "stream",
    "seq",
    "event_id",
    "event_type",
    "kind",
    "actor",
    "objects",
    "summary",
    "occurred_at",
    "recorded_at",
    "payload_sha256",
    "signature_ref",
    "prev_hash",
    "hash",
)
OPTIONAL_FIELDS: tuple[str, ...] = ("payload", "attachments")
MAX_SUMMARY: int = 280
MAX_OBJECTS: int = 50
MAX_EVENT_ID: int = 128

_SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
_EVENT_TYPE_RE = re.compile(r"^[a-z][a-z0-9_.-]{1,63}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$")


# --- Canonical JSON & hashing -------------------------------------------------


def _reject_floats(value: Any, path: str = "$") -> None:
    if isinstance(value, float):
        raise ValueError(
            f"{path}: floating-point number {value!r}; use an integer or a decimal string"
        )
    if isinstance(value, Mapping):
        for key, item in value.items():
            _reject_floats(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _reject_floats(item, f"{path}[{index}]")


def canonical_json_bytes(value: Any) -> bytes:
    """Canonical JSON bytes per ``event-envelope/1`` (sorted keys, compact, UTF-8, 0 floats)."""
    _reject_floats(value, "$")
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def payload_hash(payload: Mapping[str, Any]) -> str:
    """Lowercase hex SHA-256 of canonical ``payload``."""
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def envelope_hash(envelope: Mapping[str, Any]) -> str:
    """Lowercase hex SHA-256 of canonical envelope without its ``hash`` field."""
    without_hash = {key: value for key, value in envelope.items() if key != "hash"}
    return hashlib.sha256(canonical_json_bytes(without_hash)).hexdigest()


def seal_event(
    event: Mapping[str, Any],
    previous: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Seal an event dict as the next envelope in its stream (compatible with ``envelope.seal``)."""
    envelope: dict[str, Any] = {**event, "contract": CONTRACT}
    if previous is None:
        envelope["seq"] = 1
        envelope["prev_hash"] = GENESIS
    else:
        envelope["seq"] = int(previous["seq"]) + 1
        envelope["prev_hash"] = previous["hash"]
    if "payload" in envelope:
        envelope["payload_sha256"] = payload_hash(envelope["payload"])
    envelope["hash"] = envelope_hash(envelope)
    return envelope


# --- Serialization & formatting helpers --------------------------------------


def _decimal_to_str(value: Decimal | float | int) -> str:
    """Format Decimal/finite float/int as a canonical decimal string without scientific notation."""
    if isinstance(value, bool):
        raise TypeError("bool cannot be formatted as a decimal string")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"non-finite Decimal: {value!r}")
        norm = value.normalize()
        return "0" if norm == 0 else format(norm, "f")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"non-finite float: {value!r}")
        norm = Decimal(str(value)).normalize()
        return "0" if norm == 0 else format(norm, "f")
    if isinstance(value, int):
        return str(value)
    raise TypeError(f"unsupported numeric type for decimal string: {type(value).__name__}")


def _to_envelope_safe(value: Any) -> Any:
    """Recursively convert values into float-free JSON primitives for ``event-envelope/1``."""
    if isinstance(value, PrivateReservationVault):
        raise DataFencingViolation(
            "PrivateReservationVault cannot be serialized into an event-envelope/1 payload"
        )
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, Decimal):
        return _decimal_to_str(value)
    if isinstance(value, float):
        return _decimal_to_str(value)
    if isinstance(value, datetime):
        return _normalize_utc(value)
    if isinstance(value, Mapping):
        return {str(k): _to_envelope_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_envelope_safe(item) for item in value]
    return str(value)


def _normalize_utc(moment: str | datetime, field_name: str = "occurred_at_utc") -> str:
    """Validate/format an RFC 3339 UTC timestamp with trailing ``Z``."""
    if isinstance(moment, datetime):
        dt = moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)
        dt_utc = dt.astimezone(timezone.utc)
        frac = f".{dt_utc.microsecond:06d}" if dt_utc.microsecond else ""
        return f"{dt_utc.strftime('%Y-%m-%dT%H:%M:%S')}{frac}Z"
    if isinstance(moment, str):
        if not _UTC_RE.match(moment):
            raise ValueError(
                f"{field_name} {moment!r} must be UTC in RFC 3339 with 'Z', e.g. 2026-11-23T14:00:00Z"
            )
        try:
            datetime.fromisoformat(moment[:-1] + "+00:00")
        except ValueError as exc:
            raise ValueError(f"{field_name} {moment!r} is not a valid calendar UTC timestamp") from exc
        return moment
    raise TypeError(f"{field_name} must be str or datetime, got {type(moment).__name__}")


def _slugify(text: str, *, fallback: str = "default") -> str:
    cleaned = "".join(ch if ch.isascii() and ch.isalnum() else "-" for ch in text.lower())
    parts = [part for part in cleaned.split("-") if part]
    slug = "-".join(parts)
    if not slug:
        slug = fallback
    if not slug[0].isalpha():
        slug = f"{fallback}-{slug}"
    if len(slug) < 2:
        slug = f"{slug}-0"
    return slug[:40].rstrip("-") or fallback


def _make_stream_name(prefix: str, tenant_id: str) -> str:
    tenant_slug = _slugify(tenant_id, fallback="tenant")
    combined = f"{prefix}-{tenant_slug}"[:40].rstrip("-")
    if not _SLUG_RE.match(combined):
        raise ValueError(f"cannot form valid event-envelope/1 stream slug from tenant_id={tenant_id!r}")
    return combined


def _truncate_summary(text: str) -> str:
    compact = " ".join(text.split()) or "Event recorded."
    if len(compact) <= MAX_SUMMARY:
        return compact
    return compact[: MAX_SUMMARY - 3] + "..."


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string, got {value!r}")
    return value.strip()


def _resolve_decision_kind_and_signature(
    dossier: CoupledDecisionDossier,
    signature_ref: str | None,
) -> tuple[str, str | None]:
    status = dossier.guided_outcome.status
    if status == ESCALATED:
        return "alert", signature_ref
    if status == EXECUTED:
        resolved_ref = signature_ref
        if resolved_ref is None and isinstance(dossier.intent.approval, Approval):
            approval = dossier.intent.approval
            resolved_ref = f"hmac:{approval.changeset_key}:{approval.signature[:16]}"
        if not isinstance(resolved_ref, str) or not resolved_ref.strip():
            raise ValueError(
                "executed CoupledDecisionDossier requires a non-empty signature_ref or signed Approval"
            )
        return "execution", resolved_ref
    return "proposal", signature_ref


# --- Envelope builders --------------------------------------------------------


def build_coupled_decision_envelope(
    dossier: CoupledDecisionDossier,
    *,
    producer: str = "kern",
    tenant_id: str,
    occurred_at_utc: str | datetime,
    event_id: str | None = None,
    private_vault: PrivateReservationVault | None = None,
    recorded_at_utc: str | datetime | None = None,
    stream: str | None = None,
    previous: Mapping[str, Any] | None = None,
    actor: Mapping[str, Any] | None = None,
    signature_ref: str | None = None,
    allowed_public_supplier_keys: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Build and seal an ``event-envelope/1`` dict for a ``CoupledDecisionDossier``.

    Validates strict ``event-envelope/1`` compliance (zero floats, canonical hashes) and,
    when ``private_vault`` is supplied, runs ``assert_no_vault_leak(envelope, private_vault)``
    fail-closed before returning so reservation/BATNA secrets can never exit in an envelope.
    """
    if not isinstance(dossier, CoupledDecisionDossier):
        raise TypeError(
            f"dossier must be CoupledDecisionDossier, got {type(dossier).__name__}"
        )
    if private_vault is not None and not isinstance(private_vault, PrivateReservationVault):
        raise TypeError(
            f"private_vault must be PrivateReservationVault | None, got {type(private_vault).__name__}"
        )

    tenant = _require_non_empty_str(tenant_id, "tenant_id")
    if not isinstance(producer, str) or not _SLUG_RE.match(producer):
        raise ValueError(f"producer {producer!r} must match {_SLUG_RE.pattern}")

    occurred = _normalize_utc(occurred_at_utc, "occurred_at_utc")
    recorded = occurred if recorded_at_utc is None else _normalize_utc(recorded_at_utc, "recorded_at_utc")
    resolved_stream = stream if stream is not None else _make_stream_name("trunk", tenant)
    next_seq = 1 if previous is None else int(previous["seq"]) + 1
    resolved_event_id = (
        event_id
        if event_id is not None
        else f"trunk:{dossier.intent.kind}:{dossier.sha256_inputs[:16]}:{next_seq}"
    )

    kind, resolved_sig_ref = _resolve_decision_kind_and_signature(dossier, signature_ref)
    resolved_actor = (
        dict(actor)
        if actor is not None
        else {"type": "system", "role": "canonical-trunk", "seal": None}
    )

    objects: list[dict[str, str]] = [{"type": "tenant", "id": tenant}]
    for sku in dossier.intent.sku_ids[: MAX_OBJECTS - 1]:
        objects.append({"type": "sku", "id": sku})

    n_passed = sum(1 for v in dossier.verdicts if v.status == "PASSED")
    n_viol = len(dossier.violated_laws)
    n_uneval = len(dossier.unevaluable_laws)
    summary = _truncate_summary(
        f"Trunk {dossier.intent.kind} on {len(dossier.intent.sku_ids)} SKU(s): "
        f"{n_passed}/7 PASSED, {n_viol} VIOLATIONS, {n_uneval} NOT_EVALUABLE "
        f"(status={dossier.guided_outcome.status})."
    )

    payload: dict[str, Any] = {
        "tenant_id": tenant,
        "intent_kind": dossier.intent.kind,
        "sku_ids": list(dossier.intent.sku_ids),
        "proposed_delta": _to_envelope_safe(dossier.intent.proposed_delta),
        "operator_proposal_id": dossier.intent.operator_proposal_id,
        "requires_irreversible_commit": bool(dossier.intent.requires_irreversible_commit),
        "sha256_inputs": dossier.sha256_inputs,
        "conservation_delta_e6": int(dossier.conservation_delta_e6),
        "evaluation_order": list(dossier.evaluation_order),
        "guided_status": dossier.guided_outcome.status,
        "guided_confidence": _decimal_to_str(dossier.guided_outcome.confidence),
        "violated_laws": list(dossier.violated_laws),
        "unevaluable_laws": list(dossier.unevaluable_laws),
        "verdicts": [
            {
                "law_id": v.law_id,
                "status": v.status,
                "evidence_chip": v.evidence_chip,
                "metric_value": _decimal_to_str(v.metric_value) if v.metric_value is not None else None,
                "limit_value": _decimal_to_str(v.limit_value) if v.limit_value is not None else None,
                "missing_columns": list(v.missing_columns),
                "risk_if_skipped": v.risk_if_skipped,
                "detail": v.detail,
            }
            for v in dossier.verdicts
        ],
        "pr1_paths": [
            {
                "label": str(getattr(opt, "label", "")),
                "action": str(getattr(opt, "action", "")),
                "score": _decimal_to_str(getattr(opt, "score", 0)),
                "recommended": bool(getattr(opt, "recommended", False)),
            }
            for opt in dossier.pr1_paths
        ],
    }

    event = {
        "producer": producer,
        "stream": resolved_stream,
        "event_id": resolved_event_id,
        "event_type": f"trunk.decision.{dossier.intent.kind}",
        "kind": kind,
        "actor": resolved_actor,
        "objects": objects,
        "summary": summary,
        "occurred_at": occurred,
        "recorded_at": recorded,
        "payload": payload,
        "signature_ref": resolved_sig_ref,
    }
    envelope = seal_event(event, previous=previous)

    if private_vault is not None:
        assert_no_vault_leak(
            envelope,
            private_vault,
            allowed_public_supplier_keys=allowed_public_supplier_keys,
        )

    errors = validate_event_envelope(envelope)
    if errors:
        raise ValueError(f"built envelope failed event-envelope/1 validation: {errors}")
    return envelope


def _normalize_audit_results(
    audit_results: Mapping[str, NegotiationAssertionResult] | Sequence[NegotiationAssertionResult],
) -> dict[str, NegotiationAssertionResult]:
    if isinstance(audit_results, Mapping):
        if not audit_results:
            raise ValueError("audit_results cannot be empty")
        out: dict[str, NegotiationAssertionResult] = {}
        for key, item in sorted(audit_results.items()):
            if not isinstance(item, NegotiationAssertionResult):
                raise TypeError(
                    f"audit_results[{key!r}] must be NegotiationAssertionResult, got {type(item).__name__}"
                )
            out[str(key)] = item
        return out
    if isinstance(audit_results, Sequence) and not isinstance(audit_results, (str, bytes)):
        if not audit_results:
            raise ValueError("audit_results cannot be empty")
        out = {}
        for item in audit_results:
            if not isinstance(item, NegotiationAssertionResult):
                raise TypeError(
                    f"audit_results items must be NegotiationAssertionResult, got {type(item).__name__}"
                )
            out[item.name] = item
        return dict(sorted(out.items()))
    raise TypeError(
        "audit_results must be a Mapping[str, NegotiationAssertionResult] or Sequence[NegotiationAssertionResult]"
    )


def build_negotiation_audit_envelope(
    audit_results: Mapping[str, NegotiationAssertionResult] | Sequence[NegotiationAssertionResult],
    *,
    producer: str = "kern",
    tenant_id: str,
    occurred_at_utc: str | datetime,
    event_id: str | None = None,
    recorded_at_utc: str | datetime | None = None,
    stream: str | None = None,
    previous: Mapping[str, Any] | None = None,
    actor: Mapping[str, Any] | None = None,
    private_vault: PrivateReservationVault | None = None,
    allowed_public_supplier_keys: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Build and seal an ``event-envelope/1`` dict for Level-0 negotiation forensic audit results."""
    normalized = _normalize_audit_results(audit_results)
    if private_vault is not None and not isinstance(private_vault, PrivateReservationVault):
        raise TypeError(
            f"private_vault must be PrivateReservationVault | None, got {type(private_vault).__name__}"
        )

    tenant = _require_non_empty_str(tenant_id, "tenant_id")
    if not isinstance(producer, str) or not _SLUG_RE.match(producer):
        raise ValueError(f"producer {producer!r} must match {_SLUG_RE.pattern}")

    occurred = _normalize_utc(occurred_at_utc, "occurred_at_utc")
    recorded = occurred if recorded_at_utc is None else _normalize_utc(recorded_at_utc, "recorded_at_utc")
    resolved_stream = stream if stream is not None else _make_stream_name("negotiation", tenant)
    next_seq = 1 if previous is None else int(previous["seq"]) + 1

    digest = audit_results_sha256(normalized)
    resolved_event_id = (
        event_id if event_id is not None else f"neg-audit:{digest[:16]}:{next_seq}"
    )

    ordered = [normalized[name] for name in sorted(normalized)]
    n_viol = sum(1 for r in ordered if r.status == VIOLATIONS)
    n_clean = sum(1 for r in ordered if r.status == CLEAN)
    n_uneval = sum(1 for r in ordered if r.status == NOT_EVALUABLE)

    kind = "alert" if n_viol > 0 else "record"
    resolved_actor = (
        dict(actor)
        if actor is not None
        else {"type": "system", "role": "negotiation-audit", "seal": None}
    )

    objects: list[dict[str, str]] = [{"type": "tenant", "id": tenant}]
    for res in ordered[: MAX_OBJECTS - 1]:
        objects.append({"type": "assertion", "id": res.name})

    summary = _truncate_summary(
        f"Negotiation Level-0 audit ({len(ordered)} assertions): "
        f"{n_viol} VIOLATIONS, {n_clean} CLEAN, {n_uneval} NOT_EVALUABLE."
    )

    payload: dict[str, Any] = {
        "tenant_id": tenant,
        "audit_sha256": digest,
        "counts": {
            "total": len(ordered),
            "violations": n_viol,
            "clean": n_clean,
            "not_evaluable": n_uneval,
        },
        "assertions": [
            {
                "name": res.name,
                "status": res.status,
                "evaluated": int(res.evaluated) if res.evaluated is not None else None,
                "reason": res.reason,
                "finding_count": len(res.rows),
                "findings": [
                    {"entity": row[0], "code": row[1], "detail": row[2]}
                    for row in res.rows
                ],
                "summary_metrics": {str(k): str(v) for k, v in res.summary_metrics},
            }
            for res in ordered
        ],
    }

    event = {
        "producer": producer,
        "stream": resolved_stream,
        "event_id": resolved_event_id,
        "event_type": "negotiation.audit.level0",
        "kind": kind,
        "actor": resolved_actor,
        "objects": objects,
        "summary": summary,
        "occurred_at": occurred,
        "recorded_at": recorded,
        "payload": payload,
        "signature_ref": None,
    }
    envelope = seal_event(event, previous=previous)

    if private_vault is not None:
        assert_no_vault_leak(
            envelope,
            private_vault,
            allowed_public_supplier_keys=allowed_public_supplier_keys,
        )

    errors = validate_event_envelope(envelope)
    if errors:
        raise ValueError(f"built audit envelope failed event-envelope/1 validation: {errors}")
    return envelope


# --- Strict event-envelope/1 validation & stream verification -----------------


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _is_ref(item: Any, second_key: str, pattern: re.Pattern[str] | None = None) -> bool:
    if not isinstance(item, Mapping) or set(item) != {"type", second_key}:
        return False
    if not all(isinstance(item[k], str) and item[k] for k in item):
        return False
    return pattern is None or bool(pattern.match(item[second_key]))


def _check_identity(envelope: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    if envelope["contract"] != CONTRACT:
        errors.append(
            f"contract is {envelope['contract']!r}; expected {CONTRACT!r}"
        )
    for field_name, pattern in (
        ("producer", _SLUG_RE),
        ("stream", _SLUG_RE),
        ("event_type", _EVENT_TYPE_RE),
    ):
        val = envelope[field_name]
        if not isinstance(val, str) or not pattern.match(val):
            errors.append(f"{field_name} {val!r} does not match {pattern.pattern}")
    if not _is_positive_int(envelope["seq"]):
        errors.append(f"seq must be an integer >= 1, not {envelope['seq']!r}")
    event_id = envelope["event_id"]
    if not isinstance(event_id, str) or not (1 <= len(event_id) <= MAX_EVENT_ID):
        errors.append(f"event_id must be a string of 1 to {MAX_EVENT_ID} characters")
    if envelope["kind"] not in KINDS:
        errors.append(f"kind {envelope['kind']!r} must be one of: {', '.join(KINDS)}")
    for field_name in ("occurred_at", "recorded_at"):
        val = envelope[field_name]
        if not isinstance(val, str) or not _UTC_RE.match(val):
            errors.append(
                f"{field_name} {val!r} must be UTC in RFC 3339 with 'Z', e.g. 2026-11-22T13:05:00Z"
            )
        else:
            try:
                datetime.fromisoformat(val[:-1] + "+00:00")
            except ValueError:
                errors.append(f"{field_name} {val!r} is not a valid UTC calendar timestamp")
    return errors


def _check_actor(actor: Any) -> list[str]:
    if not isinstance(actor, Mapping):
        return ["actor must be an object with type, role and seal"]
    errors = [
        f"actor carries {field_name!r}: an actor has only type, role and seal, never a name or an id"
        for field_name in sorted(set(actor) - set(ACTOR_FIELDS))
    ]
    errors += [
        f"actor is missing {field_name!r}" for field_name in ACTOR_FIELDS if field_name not in actor
    ]
    if errors:
        return errors
    if actor["type"] not in ACTOR_TYPES:
        errors.append(
            f"actor type {actor['type']!r} must be one of: {', '.join(ACTOR_TYPES)}"
        )
    if not isinstance(actor["role"], str) or not _SLUG_RE.match(actor["role"]):
        errors.append(
            f"actor role {actor['role']!r} must be a lowercase slug matching {_SLUG_RE.pattern}"
        )
    seal_val = actor["seal"]
    if seal_val is not None and (not isinstance(seal_val, str) or not _HEX64_RE.match(seal_val)):
        errors.append(
            "actor seal must be null or a 64-character lowercase hex keyed hash"
        )
    return errors


def _check_content(envelope: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    summary = envelope["summary"]
    if not isinstance(summary, str) or not (1 <= len(summary) <= MAX_SUMMARY):
        errors.append(f"summary must be a string of 1 to {MAX_SUMMARY} characters")
    objects = envelope["objects"]
    if (
        not isinstance(objects, list)
        or len(objects) > MAX_OBJECTS
        or not all(_is_ref(o, "id") for o in objects)
    ):
        errors.append(
            f"objects must be a list of up to {MAX_OBJECTS} items, each {{type, id}} as non-empty strings"
        )
    if "attachments" in envelope:
        attachments = envelope["attachments"]
        if not isinstance(attachments, list) or not all(
            _is_ref(a, "sha256", _HEX64_RE) for a in attachments
        ):
            errors.append(
                "attachments must be a list of {type, sha256}: media travel by hash, never inline"
            )
    if "payload" in envelope and not isinstance(envelope["payload"], Mapping):
        errors.append("payload must be an object")
    sig_ref = envelope["signature_ref"]
    if sig_ref is not None and (not isinstance(sig_ref, str) or not sig_ref):
        errors.append("signature_ref must be null or a non-empty string")
    if envelope["kind"] in SIGNED_KINDS and sig_ref is None:
        article = "an" if str(envelope["kind"])[:1] in "aeiou" else "a"
        errors.append(
            f"{article} {envelope['kind']} needs signature_ref: the approval that allowed it"
        )
    return errors


def _check_hashes(envelope: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    declared = envelope["payload_sha256"]
    if not isinstance(declared, str) or not _HEX64_RE.match(declared):
        errors.append("payload_sha256 must be 64 lowercase hex characters")
    elif isinstance(envelope.get("payload"), Mapping) and declared != payload_hash(envelope["payload"]):
        errors.append("payload_sha256 does not match the payload")

    previous = envelope["prev_hash"]
    if previous != GENESIS and (not isinstance(previous, str) or not _HEX64_RE.match(previous)):
        errors.append(f"prev_hash must be {GENESIS} or 64 lowercase hex characters")
    elif _is_positive_int(envelope["seq"]) and (envelope["seq"] == 1) != (previous == GENESIS):
        errors.append(f"prev_hash is {GENESIS} for seq 1, and only for seq 1")

    declared_hash = envelope["hash"]
    if not isinstance(declared_hash, str) or not _HEX64_RE.match(declared_hash):
        errors.append("hash must be 64 lowercase hex characters")
    elif declared_hash != envelope_hash(envelope):
        errors.append("hash does not match the envelope: it changed after sealing")
    return errors


def validate_event_envelope(envelope: Any) -> list[str]:
    """Validate one ``event-envelope/1`` object strictly; empty list means valid."""
    if not isinstance(envelope, Mapping):
        return ["the envelope is not a JSON object"]
    missing = [f"missing field: {field_name}" for field_name in REQUIRED_FIELDS if field_name not in envelope]
    if missing:
        return missing
    unknown = [
        f"unknown field: {field_name} (extra data goes in payload)"
        for field_name in sorted(set(envelope) - set(REQUIRED_FIELDS) - set(OPTIONAL_FIELDS))
    ]
    try:
        canonical_json_bytes(envelope)
    except (ValueError, TypeError) as exc:
        return [*unknown, str(exc)]
    return (
        unknown
        + _check_identity(envelope)
        + _check_actor(envelope["actor"])
        + _check_content(envelope)
        + _check_hashes(envelope)
    )


def verify_envelope_stream(envelopes: Sequence[Mapping[str, Any]]) -> list[str]:
    """Verify a chained single-stream sequence of ``event-envelope/1`` envelopes (fail-closed)."""
    errors: list[str] = []
    seen_ids: set[str] = set()
    first: Mapping[str, Any] | None = None
    previous: Mapping[str, Any] | None = None
    for index, env in enumerate(envelopes, start=1):
        problems = validate_event_envelope(env)
        if problems:
            return errors + [f"envelope {index}: {problem}" for problem in problems]
        if first is None:
            first = env
            if env["seq"] != 1:
                errors.append(f"envelope {index}: the stream starts at seq {env['seq']}, not 1")
        else:
            assert previous is not None
            origin = (first["producer"], first["stream"])
            own = (env["producer"], env["stream"])
            if own != origin:
                errors.append(
                    f"envelope {index}: belongs to {'/'.join(own)}, not {'/'.join(origin)}"
                )
            if env["seq"] != previous["seq"] + 1:
                errors.append(
                    f"envelope {index}: seq {env['seq']} after {previous['seq']}: there is a gap or a repeat"
                )
            if env["prev_hash"] != previous["hash"]:
                errors.append(
                    f"envelope {index}: prev_hash does not match the hash of envelope {index - 1}"
                )
        if env["event_id"] in seen_ids:
            errors.append(f"envelope {index}: event_id {env['event_id']!r} repeats")
        seen_ids.add(env["event_id"])
        previous = env
    return errors


# --- Canonical deterministic JSONL serialization -----------------------------


def _reject_float_token(token: str) -> float:
    raise ValueError(
        f"floating-point number {token}; use an integer or a decimal string"
    )


def serialize_envelope_jsonl(envelopes: Iterable[Mapping[str, Any]]) -> str:
    """Serialize validated ``event-envelope/1`` envelopes as canonical deterministic JSONL."""
    if isinstance(envelopes, Mapping):
        raise TypeError("envelopes must be an iterable of envelope dicts, not a single Mapping")
    lines: list[str] = []
    for idx, env in enumerate(envelopes, start=1):
        errors = validate_event_envelope(env)
        if errors:
            raise ValueError(f"envelope {idx} failed event-envelope/1 validation: {errors}")
        lines.append(canonical_json_bytes(env).decode("utf-8") + "\n")
    return "".join(lines)


def deserialize_envelope_jsonl(jsonl_text: str) -> list[dict[str, Any]]:
    """Parse canonical ``event-envelope/1`` JSONL text, rejecting floats fail-closed."""
    if not isinstance(jsonl_text, str):
        raise TypeError(f"jsonl_text must be str, got {type(jsonl_text).__name__}")
    out: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(jsonl_text.splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            obj = json.loads(raw_line, parse_float=_reject_float_token)
        except ValueError as exc:
            raise ValueError(f"line {line_no}: {exc}") from exc
        if not isinstance(obj, dict):
            raise ValueError(f"line {line_no}: envelope must be a JSON object")
        out.append(obj)
    return out
