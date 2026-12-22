"""Canonical event-envelope/1 emitter and validator for white-label operations.

Reuses `erp_control_seam.publicar_eventos.sellar` / `escribir_jsonl` / `verificar_cadena`
and conforms strictly to `event-envelope/1` without floats, PII (`@`), raw internal brand
terms, or internal `wl_` key prefixes.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..crypto import MIN_HMAC_KEY_BYTES, canonical_hash, compute_domain_hmac, sha256_hex
from ..publicar_eventos import CONTRATO, GENESIS, escribir_jsonl, sellar, verificar_cadena
from .tenant_vault import DealWorkspace, PurgeCertificate
from .workpaper_exporter import WorkpaperPackResult

DOMAIN_WL_EVENT_SEAL = "WL_EVENT_SEAL_V1|"
PRODUCER_ID = "white-label"
EVENT_WORKPAPER_EXPORTED = "white_label.workpaper_exported"
EVENT_DEAL_PURGED = "white_label.deal_purged"

_SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
_EVENT_TYPE_RE = re.compile(r"^[a-z][a-z0-9_.-]{1,63}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_UTC_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z$")
_KINDS = frozenset({"record", "alert", "proposal", "signature", "execution", "undo"})
_SIGNED_KINDS = frozenset({"signature", "execution", "undo"})
_ACTOR_TYPES = frozenset({"person", "system", "agent"})
_ACTOR_FIELDS = frozenset({"type", "role", "seal"})
_OBJECT_FIELDS = frozenset({"type", "id"})
_ATTACHMENT_FIELDS = frozenset({"type", "sha256"})
_API_KEY_VALUE_RE = re.compile(r"wl_[a-z0-9][a-z0-9_-]{1,47}_[0-9a-f]{12}_[0-9a-f]{48}", re.IGNORECASE)
_REQUIRED_FIELDS = frozenset(
    {
        "event_id",
        "contract",
        "stream",
        "seq",
        "occurred_at",
        "recorded_at",
        "producer",
        "event_type",
        "kind",
        "actor",
        "summary",
        "objects",
        "signature_ref",
        "payload_sha256",
        "prev_hash",
        "hash",
    }
)
_OPTIONAL_FIELDS = frozenset({"attachments", "payload"})
_FORBIDDEN_BRAND_TOKENS = ("narvi", "kern")
_MAX_SUMMARY = 280
_MAX_OBJECTS = 50
_MAX_EVENT_ID = 128


class WhiteLabelEventError(Exception):
    """Fail-closed validation or privacy error in white-label event envelopes."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def _sanitize_slug_part(raw: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", str(raw)).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")


def normalize_stream_slug(firm_id: str, deal_id: str) -> str:
    """Build a schema-valid `^[a-z][a-z0-9-]{1,39}$` stream identifier from firm & deal IDs."""
    digest6 = sha256_hex(f"{firm_id}\x1f{deal_id}".encode())[:6]
    firm_part = _sanitize_slug_part(firm_id)
    deal_part = _sanitize_slug_part(deal_id)
    joined = "-".join(p for p in (firm_part, deal_part) if p)
    body = joined[:27].strip("-") or "deal"
    prefix = f"wl-{body}"[:30].rstrip("-")
    stream = f"{prefix}-{digest6}"
    if not _SLUG_RE.fullmatch(stream):
        raise WhiteLabelEventError("EVENT_CHAIN_INVALID", f"Generated stream slug {stream!r} is invalid.")
    return stream


def _resolve_ts_utc(ts_utc: str | None) -> str:
    ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if ts_utc is None else ts_utc
    if not isinstance(ts, str) or not _UTC_RE.fullmatch(ts):
        raise WhiteLabelEventError("INVALID_TIMESTAMP", f"Timestamp {ts!r} must match strict ISO-8601 UTC '...Z'.")
    try:
        datetime.fromisoformat(f"{ts[:-1]}+00:00")
    except ValueError as exc:
        raise WhiteLabelEventError(
            "INVALID_TIMESTAMP",
            f"Timestamp {ts!r} is not a valid UTC calendar date/time.",
        ) from exc
    return ts


def _compute_actor_seal(seal_key: bytes | None, *, role: str, signer_id: str | None, stream: str) -> str | None:
    if seal_key is None:
        return None
    if not isinstance(seal_key, bytes) or len(seal_key) < MIN_HMAC_KEY_BYTES:
        raise WhiteLabelEventError(
            "INVALID_SEAL_KEY",
            f"seal_key must be bytes of length >= {MIN_HMAC_KEY_BYTES}.",
        )
    return compute_domain_hmac(
        seal_key,
        DOMAIN_WL_EVENT_SEAL,
        {"stream": stream, "role": role, "actor_ref": signer_id or "system"},
    )


def _check_privacy_string(text: str, location: str, extra_forbidden: tuple[str, ...]) -> None:
    if "@" in text:
        raise WhiteLabelEventError("EVENT_PRIVACY_LEAK", f"PII '@' forbidden at {location}.")
    if _API_KEY_VALUE_RE.search(text):
        raise WhiteLabelEventError("EVENT_PRIVACY_LEAK", f"Partner API key token forbidden at {location}.")
    lowered = text.lower()
    for token in (*_FORBIDDEN_BRAND_TOKENS, *extra_forbidden):
        if token and token in lowered:
            raise WhiteLabelEventError("EVENT_PRIVACY_LEAK", f"Forbidden term {token!r} at {location}.")


def _walk_privacy_and_floats(obj: Any, path: str, extra_forbidden: tuple[str, ...]) -> None:
    if isinstance(obj, float):
        raise WhiteLabelEventError("FLOAT_FORBIDDEN_IN_EVENT", f"Float forbidden at {path}: {obj!r}.")
    if isinstance(obj, str):
        _check_privacy_string(obj, path, extra_forbidden)
        return
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            key_str = str(key)
            if key_str.lower().startswith("wl_"):
                raise WhiteLabelEventError(
                    "EVENT_PRIVACY_LEAK",
                    f"Internal prefix 'wl_' forbidden at {path}.{key_str}.",
                )
            _check_privacy_string(key_str, f"{path}.<key:{key_str}>", extra_forbidden)
            _walk_privacy_and_floats(value, f"{path}.{key_str}", extra_forbidden)
        return
    if isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _walk_privacy_and_floats(item, f"{path}[{idx}]", extra_forbidden)


def _read_attestation_signer(manifest_path: Path) -> str | None:
    if not manifest_path.is_file():
        return None
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    attestation = raw.get("attestation") if isinstance(raw, dict) else None
    if not isinstance(attestation, dict):
        return None
    signer_id = attestation.get("signer_id")
    return signer_id if isinstance(signer_id, str) and signer_id.strip() else None


def _build_and_seal(
    event_body: dict[str, Any],
    *,
    previous: Mapping[str, Any] | None,
    firm_display_name: str | None,
) -> dict[str, Any]:
    extra = (firm_display_name.strip().lower(),) if firm_display_name and firm_display_name.strip() else ()
    _walk_privacy_and_floats(event_body, "$", ())
    if extra:
        payload_meta = {
            k: v
            for k, v in event_body.get("payload", {}).items()
            if k not in ("workbook_name", "artifact_hashes")
        }
        _walk_privacy_and_floats({"summary": event_body["summary"], "payload": payload_meta}, "$.display", extra)
    sealed = sellar(event_body, anterior=previous)
    _walk_privacy_and_floats(sealed, "$", ())
    _validate_single_envelope(sealed, expected_seq=1 if previous is None else int(previous["seq"]) + 1)
    return sealed


def build_workpaper_envelope(
    workspace: DealWorkspace,
    result: WorkpaperPackResult,
    *,
    ts_utc: str | None = None,
    occurred_at_utc: str | None = None,
    signer_id: str | None = None,
    seal_key: bytes | None = None,
    previous: Mapping[str, Any] | None = None,
    firm_display_name: str | None = None,
) -> dict[str, Any]:
    """Emit a chained `event-envelope/1` envelope for a white-label workpaper export."""
    stream = normalize_stream_slug(workspace.firm_id, workspace.deal_id)
    recorded_at = _resolve_ts_utc(ts_utc)
    occurred_at = _resolve_ts_utc(recorded_at if occurred_at_utc is None else occurred_at_utc)
    effective_signer = signer_id if signer_id is not None else _read_attestation_signer(result.manifest_path)
    is_signed = bool(effective_signer and effective_signer.strip())
    role = "partner-reviewer" if is_signed else "partner-desk"
    actor_type = "person" if is_signed else "system"
    kind = "signature" if is_signed else "record"
    sig_ref = f"ed25519:{result.pack_hash[:24]}" if is_signed else None
    seal = _compute_actor_seal(seal_key, role=role, signer_id=effective_signer, stream=stream)
    prev_ref = str(previous["hash"]) if previous is not None else GENESIS
    payload_data: dict[str, Any] = {
        "use_case": workspace.use_case.value,
        "deployment_mode": workspace.deployment_mode.value,
        "pack_hash": result.pack_hash,
        "artifact_count": len(result.artifact_hashes),
        "artifact_hashes": dict(sorted(result.artifact_hashes.items())),
        "workbook_name": result.workbook_path.name,
        "memo_name": result.memo_path.name,
        "manifest_name": result.manifest_path.name,
        "attested": is_signed,
    }
    _walk_privacy_and_floats(payload_data, "$.payload", ())
    payload_sha256 = canonical_hash(payload_data)
    event_id = "ev-" + canonical_hash(
        {
            "stream": stream,
            "event_type": EVENT_WORKPAPER_EXPORTED,
            "recorded_at": recorded_at,
            "pack": result.pack_hash,
            "prev": prev_ref,
        }
    )[:24]
    event_body: dict[str, Any] = {
        "event_id": event_id,
        "stream": stream,
        "occurred_at": occurred_at,
        "recorded_at": recorded_at,
        "producer": PRODUCER_ID,
        "event_type": EVENT_WORKPAPER_EXPORTED,
        "kind": kind,
        "actor": {"type": actor_type, "role": role, "seal": seal},
        "summary": (
            f"Exported signed workpaper pack ({len(result.artifact_hashes)} artifacts)."
            if is_signed
            else f"Exported workpaper pack ({len(result.artifact_hashes)} artifacts)."
        ),
        "objects": [
            {"type": "deal", "id": workspace.deal_id},
            {"type": "workpaper_pack", "id": result.pack_hash[:16]},
        ],
        "signature_ref": sig_ref,
        "payload_sha256": payload_sha256,
        "payload": payload_data,
    }
    return _build_and_seal(event_body, previous=previous, firm_display_name=firm_display_name)


def build_purge_envelope(
    certificate: PurgeCertificate,
    *,
    ts_utc: str | None = None,
    signer_id: str | None = None,
    seal_key: bytes | None = None,
    previous: Mapping[str, Any] | None = None,
    firm_display_name: str | None = None,
) -> dict[str, Any]:
    """Emit a chained `event-envelope/1` envelope for a verified deal workspace purge."""
    stream = normalize_stream_slug(certificate.firm_id, certificate.deal_id)
    ts = _resolve_ts_utc(certificate.purged_at_utc if ts_utc is None else ts_utc)
    effective_signer = signer_id if signer_id is not None else certificate.ed25519_signer_id
    has_person = bool(effective_signer and effective_signer.strip())
    role = "partner-reviewer" if has_person else "partner-vault"
    actor_type = "person" if has_person else "system"
    seal = _compute_actor_seal(seal_key, role=role, signer_id=effective_signer, stream=stream)
    prev_ref = str(previous["hash"]) if previous is not None else GENESIS
    payload_data: dict[str, Any] = {
        "purged_at_utc": certificate.purged_at_utc,
        "wiped_file_count": len(certificate.wiped_files_sha256),
        "certificate_hash": certificate.certificate_hash,
        "has_hmac_seal": bool(certificate.hmac_hex),
        "has_ed25519_signature": bool(certificate.ed25519_signature),
    }
    _walk_privacy_and_floats(payload_data, "$.payload", ())
    payload_sha256 = canonical_hash(payload_data)
    event_id = "ev-" + canonical_hash(
        {
            "stream": stream,
            "event_type": EVENT_DEAL_PURGED,
            "recorded_at": ts,
            "cert": certificate.certificate_hash,
            "prev": prev_ref,
        }
    )[:24]
    event_body: dict[str, Any] = {
        "event_id": event_id,
        "stream": stream,
        "occurred_at": ts,
        "recorded_at": ts,
        "producer": PRODUCER_ID,
        "event_type": EVENT_DEAL_PURGED,
        "kind": "execution",
        "actor": {"type": actor_type, "role": role, "seal": seal},
        "summary": f"Purged deal workspace ({len(certificate.wiped_files_sha256)} wiped files).",
        "objects": [
            {"type": "deal", "id": certificate.deal_id},
            {"type": "purge_certificate", "id": certificate.certificate_hash[:16]},
        ],
        "signature_ref": f"purge-cert:{certificate.certificate_hash[:24]}",
        "payload_sha256": payload_sha256,
        "payload": payload_data,
    }
    return _build_and_seal(event_body, previous=previous, firm_display_name=firm_display_name)


def _validate_actor(actor: Any) -> None:
    if not isinstance(actor, Mapping) or set(actor.keys()) != _ACTOR_FIELDS:
        raise WhiteLabelEventError("EVENT_CHAIN_INVALID", "actor must contain exact keys {type, role, seal}.")
    if actor["type"] not in _ACTOR_TYPES:
        raise WhiteLabelEventError("EVENT_CHAIN_INVALID", f"Invalid actor.type {actor['type']!r}.")
    if not isinstance(actor["role"], str) or not _SLUG_RE.fullmatch(actor["role"]):
        raise WhiteLabelEventError("EVENT_CHAIN_INVALID", f"Invalid actor.role {actor['role']!r}.")
    seal = actor["seal"]
    if seal is not None and (not isinstance(seal, str) or not _HEX64_RE.fullmatch(seal)):
        raise WhiteLabelEventError("EVENT_CHAIN_INVALID", "actor.seal must be None or a 64-hex SHA-256/HMAC digest.")


def _validate_identifiers(env: Mapping[str, Any]) -> None:
    event_id = env["event_id"]
    if not isinstance(event_id, str) or not event_id or len(event_id) > _MAX_EVENT_ID:
        raise WhiteLabelEventError("EVENT_CHAIN_INVALID", "event_id must be a non-empty string <= 128 chars.")
    if env["contract"] != CONTRATO:
        raise WhiteLabelEventError("EVENT_CHAIN_INVALID", f"contract must be {CONTRATO!r}.")
    if not isinstance(env["stream"], str) or not _SLUG_RE.fullmatch(env["stream"]):
        raise WhiteLabelEventError("EVENT_CHAIN_INVALID", f"Invalid stream slug {env['stream']!r}.")
    if not isinstance(env["producer"], str) or not _SLUG_RE.fullmatch(env["producer"]):
        raise WhiteLabelEventError("EVENT_CHAIN_INVALID", f"Invalid producer slug {env['producer']!r}.")
    if not isinstance(env["event_type"], str) or not _EVENT_TYPE_RE.fullmatch(env["event_type"]):
        raise WhiteLabelEventError("EVENT_CHAIN_INVALID", f"Invalid event_type {env['event_type']!r}.")


def _validate_objects(objs: Any) -> None:
    if not isinstance(objs, list) or len(objs) > _MAX_OBJECTS:
        raise WhiteLabelEventError("EVENT_CHAIN_INVALID", "objects must be a list of <= 50 items.")
    for idx, item in enumerate(objs, start=1):
        if (
            not isinstance(item, Mapping)
            or set(item.keys()) != _OBJECT_FIELDS
            or not isinstance(item["type"], str)
            or not item["type"].strip()
            or not isinstance(item["id"], str)
            or not item["id"].strip()
        ):
            raise WhiteLabelEventError("EVENT_CHAIN_INVALID", f"objects[{idx}] must be {{type, id}} non-empty strings.")


def _validate_payload_meta(env: Mapping[str, Any]) -> None:
    _resolve_ts_utc(env["occurred_at"])
    _resolve_ts_utc(env["recorded_at"])
    kind = env["kind"]
    if kind not in _KINDS:
        raise WhiteLabelEventError("EVENT_CHAIN_INVALID", f"Invalid event kind {kind!r}.")
    sig_ref = env["signature_ref"]
    if kind in _SIGNED_KINDS and (not isinstance(sig_ref, str) or not sig_ref.strip()):
        raise WhiteLabelEventError("EVENT_CHAIN_INVALID", f"Signed kind {kind!r} requires non-empty signature_ref.")
    if sig_ref is not None and (not isinstance(sig_ref, str) or not sig_ref.strip()):
        raise WhiteLabelEventError("EVENT_CHAIN_INVALID", "signature_ref must be None or non-empty string.")
    summary = env["summary"]
    if not isinstance(summary, str) or not summary.strip() or len(summary) > _MAX_SUMMARY:
        raise WhiteLabelEventError("EVENT_CHAIN_INVALID", "summary must be a non-empty string <= 280 chars.")
    _validate_objects(env["objects"])
    if not isinstance(env["payload_sha256"], str) or not _HEX64_RE.fullmatch(env["payload_sha256"]):
        raise WhiteLabelEventError("EVENT_CHAIN_INVALID", "payload_sha256 must be 64 lowercase hex chars.")


def _validate_attachments(attachments: Any) -> None:
    if not isinstance(attachments, list):
        raise WhiteLabelEventError("EVENT_CHAIN_INVALID", "attachments must be a list of {type, sha256}.")
    for idx, item in enumerate(attachments, start=1):
        if (
            not isinstance(item, Mapping)
            or set(item.keys()) != _ATTACHMENT_FIELDS
            or not isinstance(item["type"], str)
            or not item["type"].strip()
            or not isinstance(item["sha256"], str)
            or not _HEX64_RE.fullmatch(item["sha256"])
        ):
            raise WhiteLabelEventError(
                "EVENT_CHAIN_INVALID",
                f"attachments[{idx}] must contain {{type, sha256}} with 64-hex sha256.",
            )


def _validate_optional_fields(env: Mapping[str, Any]) -> None:
    if "attachments" in env:
        _validate_attachments(env["attachments"])
    if "payload" in env:
        if not isinstance(env["payload"], Mapping):
            raise WhiteLabelEventError("EVENT_CHAIN_INVALID", "payload must be a mapping object.")
        if canonical_hash(env["payload"]) != env["payload_sha256"]:
            raise WhiteLabelEventError(
                "EVENT_CHAIN_INVALID",
                "payload_sha256 does not match canonical hash of payload.",
            )


def _validate_single_envelope(env: Mapping[str, Any], *, expected_seq: int) -> None:
    keys = set(env.keys())
    missing = _REQUIRED_FIELDS - keys
    extra = keys - (_REQUIRED_FIELDS | _OPTIONAL_FIELDS)
    if missing or extra:
        raise WhiteLabelEventError(
            "EVENT_CHAIN_INVALID",
            f"Envelope key mismatch missing={sorted(missing)} extra={sorted(extra)}.",
        )
    _walk_privacy_and_floats(env, "$", ())
    _validate_identifiers(env)
    _validate_payload_meta(env)
    _validate_actor(env["actor"])
    _validate_optional_fields(env)
    if isinstance(env["seq"], bool) or env["seq"] != expected_seq:
        raise WhiteLabelEventError("EVENT_CHAIN_INVALID", f"Expected seq={expected_seq}, got {env['seq']!r}.")
    if not isinstance(env["hash"], str) or not _HEX64_RE.fullmatch(env["hash"]):
        raise WhiteLabelEventError("EVENT_CHAIN_INVALID", "Envelope hash must be 64 lowercase hex chars.")
    prev = env["prev_hash"]
    if prev != GENESIS and (not isinstance(prev, str) or not _HEX64_RE.fullmatch(prev)):
        raise WhiteLabelEventError("EVENT_CHAIN_INVALID", "Envelope prev_hash must be GENESIS or 64-hex string.")


def verify_white_label_stream(envelopes: Sequence[Mapping[str, Any]]) -> bool:
    """Validate structure, uniqueness, privacy, and hash chain over a stream of envelopes."""
    if not envelopes:
        raise WhiteLabelEventError("EVENT_CHAIN_INVALID", "Event stream cannot be empty.")
    seen_ids: set[str] = set()
    first = envelopes[0] if isinstance(envelopes[0], Mapping) else {}
    first_pair = (first.get("producer"), first.get("stream"))
    for idx, env in enumerate(envelopes, start=1):
        if not isinstance(env, Mapping):
            raise WhiteLabelEventError("EVENT_CHAIN_INVALID", f"Envelope #{idx} is not a mapping.")
        _validate_single_envelope(env, expected_seq=idx)
        pair = (env["producer"], env["stream"])
        if pair != first_pair:
            raise WhiteLabelEventError(
                "EVENT_CHAIN_INVALID",
                f"Producer/stream mismatch at #{idx}: {pair!r} != {first_pair!r}.",
            )
        if env["event_id"] in seen_ids:
            raise WhiteLabelEventError("EVENT_CHAIN_INVALID", f"Duplicate event_id {env['event_id']!r} at #{idx}.")
        seen_ids.add(env["event_id"])
    chain_errors = verificar_cadena(list(envelopes))
    if chain_errors:
        raise WhiteLabelEventError("EVENT_CHAIN_INVALID", f"Chain verification failed: {chain_errors}")
    return True


def write_white_label_events_jsonl(dest: Path, envelopes: Sequence[Mapping[str, Any]]) -> Path:
    """Validate an event stream and persist it canonically as JSONL."""
    verify_white_label_stream(envelopes)
    out = Path(dest)
    out.parent.mkdir(parents=True, exist_ok=True)
    escribir_jsonl(out, envelopes)
    return out
