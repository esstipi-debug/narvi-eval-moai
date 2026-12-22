"""Tenant-isolated short-term client operational lessons store (SQLite WAL + ZDR audit).

Pure Python stdlib + relative ``nosilo_core`` imports only (domain-agnostic).
Stores bounded, schema-fingerprinted operational lessons (e.g. duplicate column
disambiguation, repeated header rows, naive-timestamp timezone normalization,
shift cutoff rules, canonical column mappings, and aggregation semantics) with:

- strict tenant isolation (rejects generic/unauthenticated labels),
- anti-poisoning validation (forbidden control keys, bidi/injection scrub, zero floats),
- dual trust states (``PROVISIONAL`` <= 14d vs ``VERIFIED_HUMAN`` <= 90d with SoD),
- automatic transactional invalidation on ``schema_fingerprint`` drift,
- HMAC-SHA256 integrity verification on read (fail-closed on tamper),
- append-only SQLite audit log + ZDR ``event-envelope/1`` sealed events.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
import uuid
from collections.abc import Collection, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import quarantine, sobre

CONTRACT = "client-lesson/1"

SCOPE_EXPORT_SCHEMA = "export_schema"
SCOPE_TENANT_CALENDAR = "tenant_calendar"
VALID_SCOPES: tuple[str, ...] = (SCOPE_EXPORT_SCHEMA, SCOPE_TENANT_CALENDAR)

LESSON_DUPLICATE_COLUMN = "duplicate_column_disambiguation"
LESSON_REPEATED_HEADERS = "repeated_header_rows"
LESSON_TIMEZONE_NORM = "timezone_normalization"
LESSON_SHIFT_CUTOFF = "shift_cutoff_rule"
LESSON_COLUMN_ROLE_MAPPING = "column_role_mapping"
LESSON_AGGREGATION_SEMANTICS = "column_aggregation_semantics"

VALID_LESSON_KINDS: tuple[str, ...] = (
    LESSON_DUPLICATE_COLUMN,
    LESSON_REPEATED_HEADERS,
    LESSON_TIMEZONE_NORM,
    LESSON_SHIFT_CUTOFF,
    LESSON_COLUMN_ROLE_MAPPING,
    LESSON_AGGREGATION_SEMANTICS,
)

TRUST_PROVISIONAL = "PROVISIONAL"
TRUST_VERIFIED_HUMAN = "VERIFIED_HUMAN"
VALID_TRUST_STATES: tuple[str, ...] = (TRUST_PROVISIONAL, TRUST_VERIFIED_HUMAN)

STATUS_ACTIVE = "ACTIVE"
STATUS_INVALIDATED_SCHEMA_DRIFT = "INVALIDATED_SCHEMA_DRIFT"
STATUS_EXPIRED = "EXPIRED"
STATUS_REVOKED = "REVOKED"
VALID_STATUSES: tuple[str, ...] = (
    STATUS_ACTIVE,
    STATUS_INVALIDATED_SCHEMA_DRIFT,
    STATUS_EXPIRED,
    STATUS_REVOKED,
)

MAX_VERIFIED_TTL_DAYS = 90
MAX_PROVISIONAL_TTL_DAYS = 14
DEFAULT_LESSONS_LIMIT = 5

GENERIC_TENANT_SLUGS: frozenset[str] = frozenset(
    {
        "",
        "client",
        "mcp-client",
        "default",
        "anonymous",
        "anon",
        "demo",
        "guest",
        "public",
    }
)

VALID_SEMANTICS_CLASSES: frozenset[str] = frozenset(
    {
        "REPEATED_SNAPSHOT",
        "MONOTONIC_CUMULATIVE",
        "INCREMENTAL_ADDITIVE",
        "AMBIGUOUS_DO_NOT_SUM",
        "NOT_EVALUABLE",
    }
)

_TENANT_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_CUTOFF_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_EXTRA_CONTROL_CHARS = frozenset({"\x00", "\u2066", "\u2067", "\u2068", "\u2069"})

_DDL = (
    """
    CREATE TABLE IF NOT EXISTS client_lessons (
      tenant_id TEXT NOT NULL,
      lesson_id TEXT NOT NULL,
      scope TEXT NOT NULL CHECK (scope IN ('export_schema', 'tenant_calendar')),
      schema_fingerprint TEXT NOT NULL,
      lesson_kind TEXT NOT NULL CHECK (lesson_kind IN (
        'duplicate_column_disambiguation',
        'repeated_header_rows',
        'timezone_normalization',
        'shift_cutoff_rule',
        'column_role_mapping',
        'column_aggregation_semantics'
      )),
      rule_payload_json TEXT NOT NULL,
      trust_state TEXT NOT NULL CHECK (trust_state IN ('PROVISIONAL', 'VERIFIED_HUMAN')),
      status TEXT NOT NULL CHECK (status IN (
        'ACTIVE', 'INVALIDATED_SCHEMA_DRIFT', 'EXPIRED', 'REVOKED'
      )),
      source_export_sha256 TEXT NOT NULL,
      created_at_utc TEXT NOT NULL,
      expires_at_utc TEXT NOT NULL,
      verified_by_seal TEXT,
      content_sha256 TEXT NOT NULL,
      hmac_signature TEXT NOT NULL,
      PRIMARY KEY (tenant_id, lesson_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_lessons_lookup
      ON client_lessons (tenant_id, status, schema_fingerprint)
    """,
    """
    CREATE TABLE IF NOT EXISTS lesson_audit_events (
      seq INTEGER PRIMARY KEY,
      tenant_id TEXT NOT NULL,
      lesson_id TEXT NOT NULL,
      event_type TEXT NOT NULL,
      occurred_at_utc TEXT NOT NULL,
      envelope_hash TEXT NOT NULL,
      prev_hash TEXT NOT NULL,
      envelope_json TEXT NOT NULL
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS lesson_audit_no_update
      BEFORE UPDATE ON lesson_audit_events
      BEGIN SELECT RAISE(ABORT, 'append-only audit log'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS lesson_audit_no_delete
      BEFORE DELETE ON lesson_audit_events
      BEGIN SELECT RAISE(ABORT, 'append-only audit log'); END
    """,
)


class LessonError(ValueError):
    """Base error for short-term client lesson operations."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class LessonSecurityError(LessonError):
    """Fail-closed security, tenant-isolation, or SoD error."""


class LessonValidationError(LessonError):
    """Fail-closed schema/payload validation error."""


def normalize_tenant_id(tenant_id: str) -> str:
    """Validate and normalize an authenticated tenant identifier."""
    if not isinstance(tenant_id, str):
        raise LessonSecurityError("INVALID_TENANT_ID", "tenant_id must be a string")
    raw = tenant_id.strip()
    if not raw or "/" in raw or "\\" in raw or ".." in raw:
        raise LessonSecurityError("INVALID_TENANT_ID", f"Unsafe or empty tenant_id: {tenant_id!r}")
    slug = raw.lower()
    if slug in GENERIC_TENANT_SLUGS:
        raise LessonSecurityError(
            "GENERIC_TENANT_REJECTED",
            f"Generic tenant label {tenant_id!r} cannot own or read lessons.",
        )
    if not _TENANT_SLUG_RE.match(slug):
        raise LessonSecurityError(
            "INVALID_TENANT_ID",
            f"tenant_id {tenant_id!r} must match {_TENANT_SLUG_RE.pattern}",
        )
    return slug


def _require_hex64(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not _HEX64_RE.match(value):
        raise LessonValidationError(
            "INVALID_SHA256",
            f"{field_name} must be 64 lowercase hex characters, got {value!r}",
        )
    return value


def _parse_utc(raw: str | datetime) -> datetime:
    if isinstance(raw, datetime):
        if raw.tzinfo is None or raw.tzinfo.utcoffset(raw) is None:
            raise LessonValidationError("NAIVE_TIMESTAMP", "Timezone-naive datetime rejected.")
        return raw.astimezone(timezone.utc)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise LessonValidationError("INVALID_TIMESTAMP", "Timestamp cannot be empty.")
        normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        try:
            dt = datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise LessonValidationError("INVALID_TIMESTAMP", f"Invalid ISO timestamp {raw!r}") from exc
        if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
            raise LessonValidationError("NAIVE_TIMESTAMP", f"Timezone-naive timestamp {raw!r} rejected.")
        return dt.astimezone(timezone.utc)
    raise LessonValidationError("INVALID_TIMESTAMP", f"Unsupported timestamp type: {type(raw).__name__}")


def _format_utc(dt: datetime) -> str:
    return sobre.a_utc(dt.astimezone(timezone.utc))


def compute_schema_fingerprint(
    headers: Sequence[str],
    dtypes: Sequence[str] | None = None,
    *,
    delimiter: str = ",",
    sheet_name: str = "",
) -> str:
    """Compute deterministic SHA-256 fingerprint over normalized export headers and shape."""
    norm_headers = [" ".join(str(h).strip().lower().split()) for h in headers]
    norm_dtypes = [str(d).strip().lower() for d in (dtypes or ())]
    material = {
        "col_count": len(norm_headers),
        "delimiter": str(delimiter),
        "dtypes": norm_dtypes,
        "headers": norm_headers,
        "sheet_name": str(sheet_name).strip(),
    }
    return hashlib.sha256(sobre.canonico(material)).hexdigest()


def _scan_payload_security(obj: Any, boundary: quarantine.QuarantineBoundary, path: str = "$") -> None:
    if isinstance(obj, float):
        raise LessonValidationError("FLOAT_FORBIDDEN", f"Floating-point value rejected at {path}")
    if isinstance(obj, str):
        if any(ch in _EXTRA_CONTROL_CHARS for ch in obj):
            raise LessonSecurityError(
                "INVISIBLE_CONTROL_CHAR",
                f"Invisible control/bidi character blocked at {path}",
            )
        _, inj, frags = boundary.sanitize_text(obj)
        if inj:
            raise LessonSecurityError(
                "PROMPT_INJECTION_BLOCKED",
                f"Prompt injection fragment(s) {frags} blocked at {path}",
            )
        return
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            key_str = str(k)
            if key_str.strip().casefold() in quarantine.FORBIDDEN_CONTROL_KEYS:
                raise LessonSecurityError(
                    "FORBIDDEN_CONTROL_KEY",
                    f"Forbidden control key {key_str!r} blocked at {path}.{key_str}",
                )
            _scan_payload_security(key_str, boundary, f"{path}[key]")
            _scan_payload_security(v, boundary, f"{path}.{key_str}")
        return
    if isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _scan_payload_security(item, boundary, f"{path}[{idx}]")


def _require_non_bool_int(val: Any, name: str, *, minimum: int = 0, maximum: int | None = None) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise LessonValidationError("INVALID_INT", f"{name} must be an integer, got {val!r}")
    if val < minimum or (maximum is not None and val > maximum):
        raise LessonValidationError("INT_OUT_OF_RANGE", f"{name}={val} out of allowed bounds")
    return val


def _require_non_empty_str(val: Any, name: str, *, max_len: int = 120) -> str:
    if not isinstance(val, str) or not val.strip():
        raise LessonValidationError("INVALID_STRING", f"{name} must be a non-empty string")
    cleaned = val.strip()
    if len(cleaned) > max_len:
        raise LessonValidationError("STRING_TOO_LONG", f"{name} exceeds {max_len} characters")
    return cleaned


def _validate_iana_tz(val: Any) -> str:
    tz_name = _require_non_empty_str(val, "iana_timezone", max_len=64)
    try:
        ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise LessonValidationError("UNKNOWN_TIMEZONE", f"Invalid IANA timezone: {tz_name!r}") from exc
    return tz_name


def _reject_unknown_keys(payload: Mapping[str, Any], allowed_keys: set[str]) -> None:
    extra = set(payload) - allowed_keys
    if extra:
        raise LessonValidationError("UNKNOWN_PAYLOAD_KEYS", f"Unexpected keys: {sorted(extra)}")


def _validate_duplicate_column_payload(
    payload: Mapping[str, Any],
    allowed_roles: Collection[str] | None,
) -> dict[str, Any]:
    _reject_unknown_keys(
        payload,
        {"target_role", "selected_header", "selected_col_index", "ignored_col_indices", "reason_code"},
    )
    role = _require_non_empty_str(payload.get("target_role"), "target_role", max_len=64)
    if allowed_roles is not None and role not in allowed_roles:
        raise LessonValidationError("DISALLOWED_ROLE", f"target_role {role!r} not in allowed_roles")
    hdr = _require_non_empty_str(payload.get("selected_header"), "selected_header", max_len=120)
    sel_idx = _require_non_bool_int(payload.get("selected_col_index"), "selected_col_index", minimum=0)
    raw_ignored = payload.get("ignored_col_indices")
    if not isinstance(raw_ignored, (list, tuple)) or not raw_ignored:
        raise LessonValidationError("INVALID_IGNORED_INDICES", "ignored_col_indices must be a non-empty list")
    ignored = [_require_non_bool_int(x, "ignored_col_indices[]", minimum=0) for x in raw_ignored]
    if sel_idx in ignored:
        raise LessonValidationError("INDEX_OVERLAP", "selected_col_index cannot appear in ignored_col_indices")
    out: dict[str, Any] = {
        "target_role": role,
        "selected_header": hdr,
        "selected_col_index": sel_idx,
        "ignored_col_indices": ignored,
    }
    if "reason_code" in payload:
        out["reason_code"] = _require_non_empty_str(payload["reason_code"], "reason_code", max_len=80)
    return out


def _validate_repeated_headers_payload(
    payload: Mapping[str, Any],
    _allowed_roles: Collection[str] | None,
) -> dict[str, Any]:
    _reject_unknown_keys(payload, {"match_mode", "sentinel_tokens"})
    mode = _require_non_empty_str(payload.get("match_mode"), "match_mode", max_len=32)
    if mode not in ("exact_header_echo", "footer_prefix"):
        raise LessonValidationError("INVALID_MATCH_MODE", f"Unsupported match_mode: {mode!r}")
    raw_tokens = payload.get("sentinel_tokens")
    if not isinstance(raw_tokens, (list, tuple)) or not raw_tokens or len(raw_tokens) > 20:
        raise LessonValidationError("INVALID_SENTINEL_TOKENS", "sentinel_tokens must have 1..20 entries")
    tokens = [_require_non_empty_str(t, "sentinel_tokens[]", max_len=60) for t in raw_tokens]
    return {"match_mode": mode, "sentinel_tokens": tokens}


def _validate_timezone_norm_payload(
    payload: Mapping[str, Any],
    _allowed_roles: Collection[str] | None,
) -> dict[str, Any]:
    _reject_unknown_keys(payload, {"iana_timezone", "apply_to_naive_only"})
    tz_name = _validate_iana_tz(payload.get("iana_timezone"))
    if payload.get("apply_to_naive_only") is not True:
        raise LessonValidationError("INVALID_TIMEZONE_POLICY", "apply_to_naive_only must be True")
    return {"iana_timezone": tz_name, "apply_to_naive_only": True}


def _validate_shift_cutoff_payload(
    payload: Mapping[str, Any],
    _allowed_roles: Collection[str] | None,
) -> dict[str, Any]:
    _reject_unknown_keys(payload, {"iana_timezone", "cutoff_hhmm", "rollover_days"})
    tz_name = _validate_iana_tz(payload.get("iana_timezone"))
    cutoff = _require_non_empty_str(payload.get("cutoff_hhmm"), "cutoff_hhmm", max_len=5)
    if not _CUTOFF_HHMM_RE.match(cutoff):
        raise LessonValidationError("INVALID_CUTOFF_HHMM", f"cutoff_hhmm must match HH:MM, got {cutoff!r}")
    rollover = _require_non_bool_int(payload.get("rollover_days"), "rollover_days", minimum=0, maximum=3)
    return {"iana_timezone": tz_name, "cutoff_hhmm": cutoff, "rollover_days": rollover}


def _validate_column_role_mapping_payload(
    payload: Mapping[str, Any],
    allowed_roles: Collection[str] | None,
) -> dict[str, Any]:
    _reject_unknown_keys(payload, {"mapping"})
    raw_map = payload.get("mapping")
    if not isinstance(raw_map, Mapping) or not raw_map:
        raise LessonValidationError("INVALID_MAPPING", "mapping must be a non-empty dict")
    clean_map: dict[str, str] = {}
    seen_headers: set[str] = set()
    for role_k, hdr_v in raw_map.items():
        role_s = _require_non_empty_str(role_k, "mapping_role", max_len=64)
        if allowed_roles is not None and role_s not in allowed_roles:
            raise LessonValidationError("DISALLOWED_ROLE", f"Role {role_s!r} not in allowed_roles")
        hdr_s = _require_non_empty_str(hdr_v, f"mapping[{role_s}]", max_len=120)
        if hdr_s in seen_headers:
            raise LessonValidationError("DUPLICATE_MAPPED_HEADER", f"Header {hdr_s!r} mapped twice")
        seen_headers.add(hdr_s)
        clean_map[role_s] = hdr_s
    return {"mapping": clean_map}


def _validate_aggregation_semantics_payload(
    payload: Mapping[str, Any],
    _allowed_roles: Collection[str] | None,
) -> dict[str, Any]:
    _reject_unknown_keys(payload, {"column", "semantics_class", "safe_to_sum"})
    col = _require_non_empty_str(payload.get("column"), "column", max_len=120)
    sem = _require_non_empty_str(payload.get("semantics_class"), "semantics_class", max_len=40)
    if sem not in VALID_SEMANTICS_CLASSES:
        raise LessonValidationError("INVALID_SEMANTICS_CLASS", f"Unknown semantics_class: {sem!r}")
    safe = payload.get("safe_to_sum")
    if not isinstance(safe, bool):
        raise LessonValidationError("INVALID_SAFE_TO_SUM", "safe_to_sum must be a bool")
    if sem != "INCREMENTAL_ADDITIVE" and safe:
        raise LessonValidationError(
            "UNSAFE_AGGREGATION_LESSON",
            f"semantics_class={sem} cannot declare safe_to_sum=True",
        )
    return {"column": col, "semantics_class": sem, "safe_to_sum": safe}


_PAYLOAD_VALIDATORS = {
    LESSON_DUPLICATE_COLUMN: _validate_duplicate_column_payload,
    LESSON_REPEATED_HEADERS: _validate_repeated_headers_payload,
    LESSON_TIMEZONE_NORM: _validate_timezone_norm_payload,
    LESSON_SHIFT_CUTOFF: _validate_shift_cutoff_payload,
    LESSON_COLUMN_ROLE_MAPPING: _validate_column_role_mapping_payload,
    LESSON_AGGREGATION_SEMANTICS: _validate_aggregation_semantics_payload,
}


def _validate_rule_payload(
    lesson_kind: str,
    rule_payload: Mapping[str, Any],
    *,
    allowed_roles: Collection[str] | None = None,
) -> dict[str, Any]:
    if lesson_kind not in VALID_LESSON_KINDS:
        raise LessonValidationError("INVALID_LESSON_KIND", f"Unknown lesson_kind: {lesson_kind!r}")
    if not isinstance(rule_payload, Mapping):
        raise LessonValidationError("INVALID_PAYLOAD", "rule_payload must be a mapping")

    payload = {str(k): v for k, v in rule_payload.items()}
    try:
        sobre.canonico(payload)
    except (TypeError, ValueError) as exc:
        raise LessonValidationError("NON_CANONICAL_PAYLOAD", str(exc)) from exc

    boundary = quarantine.QuarantineBoundary()
    _scan_payload_security(payload, boundary)
    return _PAYLOAD_VALIDATORS[lesson_kind](payload, allowed_roles)


@dataclass(frozen=True)
class ClientLesson:
    """Immutable short-term operational lesson adhering to ``client-lesson/1``."""

    contract: str
    tenant_id: str
    lesson_id: str
    scope: str
    schema_fingerprint: str
    lesson_kind: str
    rule_payload: Mapping[str, Any]
    trust_state: str
    status: str
    source_export_sha256: str
    created_at_utc: str
    expires_at_utc: str
    verified_by_seal: str | None
    content_sha256: str
    hmac_signature: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract": self.contract,
            "tenant_id": self.tenant_id,
            "lesson_id": self.lesson_id,
            "scope": self.scope,
            "schema_fingerprint": self.schema_fingerprint,
            "lesson_kind": self.lesson_kind,
            "rule_payload": dict(self.rule_payload),
            "trust_state": self.trust_state,
            "status": self.status,
            "source_export_sha256": self.source_export_sha256,
            "created_at_utc": self.created_at_utc,
            "expires_at_utc": self.expires_at_utc,
            "verified_by_seal": self.verified_by_seal,
            "content_sha256": self.content_sha256,
            "hmac_signature": self.hmac_signature,
        }


@dataclass(frozen=True)
class LessonLookupResult:
    """Result of tenant-isolated lesson lookup + drift/TTL/tamper enforcement."""

    active_verified: tuple[ClientLesson, ...]
    provisional_pending: tuple[ClientLesson, ...]
    invalidated_ids: tuple[str, ...]
    expired_ids: tuple[str, ...]
    tampered_ids: tuple[str, ...]
    envelopes: tuple[dict[str, Any], ...]


def _content_digest(rule_payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(sobre.canonico(dict(rule_payload))).hexdigest()


def _sign_lesson_hmac(
    secret_key: bytes,
    *,
    tenant_id: str,
    lesson_id: str,
    scope: str,
    schema_fingerprint: str,
    lesson_kind: str,
    content_sha256: str,
    trust_state: str,
    source_export_sha256: str,
    created_at_utc: str,
    expires_at_utc: str,
    verified_by_seal: str | None,
) -> str:
    material = sobre.canonico(
        {
            "contract": CONTRACT,
            "tenant_id": tenant_id,
            "lesson_id": lesson_id,
            "scope": scope,
            "schema_fingerprint": schema_fingerprint,
            "lesson_kind": lesson_kind,
            "content_sha256": content_sha256,
            "trust_state": trust_state,
            "source_export_sha256": source_export_sha256,
            "created_at_utc": created_at_utc,
            "expires_at_utc": expires_at_utc,
            "verified_by_seal": verified_by_seal,
        }
    )
    digest = hmac.new(secret_key, material, hashlib.sha256).hexdigest()
    return f"ithildin-lesson-v1-{digest}"


def _make_lesson_envelope(
    *,
    producer: str,
    tenant_id: str,
    lesson_id: str,
    event_type: str,
    kind: str,
    summary: str,
    occurred_at_utc: str,
    lesson_kind: str,
    scope: str,
    schema_fingerprint: str,
    source_export_sha256: str,
    extra_payload: Mapping[str, Any] | None = None,
    actor_seal: str | None = None,
    signature_ref: str | None = None,
    previous: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "tenant_id": tenant_id,
        "lesson_id": lesson_id,
        "lesson_kind": lesson_kind,
        "scope": scope,
        "schema_fingerprint": schema_fingerprint,
    }
    if extra_payload:
        for k, v in extra_payload.items():
            payload[str(k)] = v
    event: dict[str, Any] = {
        "producer": producer,
        "stream": "client-lessons",
        "event_id": f"{tenant_id}:{lesson_id}:{event_type}"[:128],
        "event_type": event_type,
        "kind": kind,
        "actor": {
            "type": "person" if actor_seal else "system",
            "role": "lesson-verifier" if actor_seal else "lesson-store",
            "seal": actor_seal,
        },
        "objects": [
            {"type": "tenant", "id": tenant_id},
            {"type": "lesson", "id": lesson_id},
        ],
        "summary": summary[:280],
        "occurred_at": occurred_at_utc,
        "recorded_at": occurred_at_utc,
        "payload": payload,
        "attachments": [{"type": "source-export", "sha256": source_export_sha256}],
        "signature_ref": signature_ref,
    }
    return sobre.sellar(event, anterior=previous)


class ClientLessonStore:
    """Tenant-isolated SQLite WAL store for short-term client operational lessons."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        secret_key: bytes,
        producer: str = "kern",
        allowed_roles: Collection[str] | None = None,
    ) -> None:
        if not isinstance(secret_key, (bytes, bytearray)) or len(secret_key) < 16:
            raise ValueError("secret_key must be bytes with >= 16 bytes of entropy")
        self._db_path_str = str(db_path)
        self._is_memory = self._db_path_str == ":memory:"
        if not self._is_memory:
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._secret_key = bytes(secret_key)
        self._producer = producer
        self._allowed_roles = frozenset(allowed_roles) if allowed_roles is not None else None
        self._mem_conn: sqlite3.Connection | None = (
            sqlite3.connect(":memory:") if self._is_memory else None
        )
        with closing(self._connect()) as conn:
            self._init_conn(conn)

    def _connect(self) -> sqlite3.Connection:
        if self._mem_conn is not None:
            return self._mem_conn
        conn = sqlite3.connect(self._db_path_str, timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _close_if_file(self, conn: sqlite3.Connection) -> None:
        if self._mem_conn is None:
            conn.close()

    def _init_conn(self, conn: sqlite3.Connection) -> None:
        with conn:
            for stmt in _DDL:
                conn.execute(stmt)

    def _last_envelope_ref(self, conn: sqlite3.Connection) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT seq, envelope_hash FROM lesson_audit_events ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        return {"seq": int(row[0]), "hash": str(row[1])}

    def _append_audit_row(
        self,
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        lesson_id: str,
        envelope: Mapping[str, Any],
    ) -> None:
        conn.execute(
            "INSERT INTO lesson_audit_events "
            "(seq, tenant_id, lesson_id, event_type, occurred_at_utc, envelope_hash, prev_hash, envelope_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                int(envelope["seq"]),
                tenant_id,
                lesson_id,
                str(envelope["event_type"]),
                str(envelope["occurred_at"]),
                str(envelope["hash"]),
                str(envelope["prev_hash"]),
                sobre.canonico(envelope).decode("utf-8"),
            ),
        )

    def record_lesson(
        self,
        tenant_id: str,
        *,
        scope: str,
        schema_fingerprint: str,
        lesson_kind: str,
        rule_payload: Mapping[str, Any],
        source_export_sha256: str,
        trust_state: str = TRUST_PROVISIONAL,
        initiator_id: str,
        human_verifier: str | None = None,
        ttl_days: int | None = None,
        now_utc: str | datetime | None = None,
        lesson_id: str | None = None,
    ) -> tuple[ClientLesson, dict[str, Any]]:
        """Validate, sign, store, and audit-seal one client lesson."""
        clean_tenant = normalize_tenant_id(tenant_id)
        if scope not in VALID_SCOPES:
            raise LessonValidationError("INVALID_SCOPE", f"Unsupported scope {scope!r}")
        clean_fp = _require_hex64(schema_fingerprint, "schema_fingerprint")
        clean_src = _require_hex64(source_export_sha256, "source_export_sha256")
        if trust_state not in VALID_TRUST_STATES:
            raise LessonValidationError("INVALID_TRUST_STATE", f"Unknown trust_state {trust_state!r}")

        init_clean = _require_non_empty_str(initiator_id, "initiator_id", max_len=120)
        if trust_state == TRUST_VERIFIED_HUMAN:
            verifier_clean = _require_non_empty_str(human_verifier, "human_verifier", max_len=120)
            if verifier_clean == init_clean:
                raise LessonSecurityError(
                    "SOD_VIOLATION",
                    "human_verifier must differ from initiator_id for VERIFIED_HUMAN lessons.",
                )
            verified_seal = sobre.sello(verifier_clean, self._secret_key)
            max_days = MAX_VERIFIED_TTL_DAYS
        else:
            verified_seal = None
            max_days = MAX_PROVISIONAL_TTL_DAYS

        eff_ttl_days = max_days if ttl_days is None else _require_non_bool_int(
            ttl_days, "ttl_days", minimum=1, maximum=max_days
        )

        clean_payload = _validate_rule_payload(
            lesson_kind, rule_payload, allowed_roles=self._allowed_roles
        )
        now_dt = _parse_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        created_iso = _format_utc(now_dt)
        expires_iso = _format_utc(now_dt + timedelta(days=eff_ttl_days))
        lid = (
            _require_non_empty_str(lesson_id, "lesson_id", max_len=64)
            if lesson_id is not None
            else f"les_{uuid.uuid4().hex[:16]}"
        )
        content_sha = _content_digest(clean_payload)
        sig = _sign_lesson_hmac(
            self._secret_key,
            tenant_id=clean_tenant,
            lesson_id=lid,
            scope=scope,
            schema_fingerprint=clean_fp,
            lesson_kind=lesson_kind,
            content_sha256=content_sha,
            trust_state=trust_state,
            source_export_sha256=clean_src,
            created_at_utc=created_iso,
            expires_at_utc=expires_iso,
            verified_by_seal=verified_seal,
        )
        lesson = ClientLesson(
            contract=CONTRACT,
            tenant_id=clean_tenant,
            lesson_id=lid,
            scope=scope,
            schema_fingerprint=clean_fp,
            lesson_kind=lesson_kind,
            rule_payload=clean_payload,
            trust_state=trust_state,
            status=STATUS_ACTIVE,
            source_export_sha256=clean_src,
            created_at_utc=created_iso,
            expires_at_utc=expires_iso,
            verified_by_seal=verified_seal,
            content_sha256=content_sha,
            hmac_signature=sig,
        )

        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO client_lessons ("
                    "tenant_id, lesson_id, scope, schema_fingerprint, lesson_kind, "
                    "rule_payload_json, trust_state, status, source_export_sha256, "
                    "created_at_utc, expires_at_utc, verified_by_seal, content_sha256, hmac_signature"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        clean_tenant,
                        lid,
                        scope,
                        clean_fp,
                        lesson_kind,
                        sobre.canonico(clean_payload).decode("utf-8"),
                        trust_state,
                        STATUS_ACTIVE,
                        clean_src,
                        created_iso,
                        expires_iso,
                        verified_seal,
                        content_sha,
                        sig,
                    ),
                )
                prev_ref = self._last_envelope_ref(conn)
                ev_type = (
                    "lesson.verified" if trust_state == TRUST_VERIFIED_HUMAN else "lesson.provisional.recorded"
                )
                ev_kind = "signature" if trust_state == TRUST_VERIFIED_HUMAN else "proposal"
                sig_ref = f"hmac-lesson:{lid}:{sig[-16:]}" if trust_state == TRUST_VERIFIED_HUMAN else None
                envelope = _make_lesson_envelope(
                    producer=self._producer,
                    tenant_id=clean_tenant,
                    lesson_id=lid,
                    event_type=ev_type,
                    kind=ev_kind,
                    summary=f"Recorded {trust_state} {lesson_kind} lesson {lid} ({scope}).",
                    occurred_at_utc=created_iso,
                    lesson_kind=lesson_kind,
                    scope=scope,
                    schema_fingerprint=clean_fp,
                    source_export_sha256=clean_src,
                    extra_payload={"trust_state": trust_state, "content_sha256": content_sha},
                    actor_seal=verified_seal,
                    signature_ref=sig_ref,
                    previous=prev_ref,
                )
                self._append_audit_row(conn, tenant_id=clean_tenant, lesson_id=lid, envelope=envelope)
        finally:
            self._close_if_file(conn)
        return lesson, envelope

    def promote_lesson(
        self,
        tenant_id: str,
        lesson_id: str,
        *,
        initiator_id: str,
        human_verifier: str,
        ttl_days: int = MAX_VERIFIED_TTL_DAYS,
        now_utc: str | datetime | None = None,
    ) -> tuple[ClientLesson, dict[str, Any]]:
        """Promote an active PROVISIONAL lesson to VERIFIED_HUMAN under SoD."""
        clean_tenant = normalize_tenant_id(tenant_id)
        lid = _require_non_empty_str(lesson_id, "lesson_id", max_len=64)
        init_clean = _require_non_empty_str(initiator_id, "initiator_id", max_len=120)
        verifier_clean = _require_non_empty_str(human_verifier, "human_verifier", max_len=120)
        if verifier_clean == init_clean:
            raise LessonSecurityError(
                "SOD_VIOLATION",
                "human_verifier must differ from initiator_id when promoting a lesson.",
            )
        eff_ttl_days = _require_non_bool_int(ttl_days, "ttl_days", minimum=1, maximum=MAX_VERIFIED_TTL_DAYS)
        now_dt = _parse_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        now_iso = _format_utc(now_dt)
        expires_iso = _format_utc(now_dt + timedelta(days=eff_ttl_days))
        verified_seal = sobre.sello(verifier_clean, self._secret_key)

        conn = self._connect()
        try:
            with conn:
                row = conn.execute(
                    "SELECT scope, schema_fingerprint, lesson_kind, rule_payload_json, "
                    "trust_state, status, source_export_sha256, created_at_utc, expires_at_utc, "
                    "verified_by_seal, content_sha256, hmac_signature "
                    "FROM client_lessons WHERE tenant_id = ? AND lesson_id = ?",
                    (clean_tenant, lid),
                ).fetchone()
                if row is None:
                    raise LessonValidationError("LESSON_NOT_FOUND", f"No lesson {lid!r} for tenant {clean_tenant!r}")
                (
                    scope,
                    schema_fp,
                    lesson_kind,
                    payload_json,
                    old_trust,
                    status,
                    src_sha,
                    created_iso,
                    old_exp_iso,
                    old_seal,
                    stored_sha,
                    stored_sig,
                ) = row
                if status != STATUS_ACTIVE:
                    raise LessonValidationError("LESSON_NOT_ACTIVE", f"Lesson {lid!r} has status={status!r}")
                parsed_payload = json.loads(payload_json)
                if _content_digest(parsed_payload) != stored_sha:
                    raise LessonSecurityError("LESSON_TAMPERED", f"Content digest mismatch on {lid!r}")
                expected_old_sig = _sign_lesson_hmac(
                    self._secret_key,
                    tenant_id=clean_tenant,
                    lesson_id=lid,
                    scope=scope,
                    schema_fingerprint=schema_fp,
                    lesson_kind=lesson_kind,
                    content_sha256=stored_sha,
                    trust_state=old_trust,
                    source_export_sha256=src_sha,
                    created_at_utc=created_iso,
                    expires_at_utc=old_exp_iso,
                    verified_by_seal=old_seal,
                )
                if not hmac.compare_digest(stored_sig, expected_old_sig):
                    raise LessonSecurityError("LESSON_TAMPERED", f"HMAC mismatch on {lid!r}")
                clean_payload = _validate_rule_payload(
                    lesson_kind, parsed_payload, allowed_roles=self._allowed_roles
                )
                new_sig = _sign_lesson_hmac(
                    self._secret_key,
                    tenant_id=clean_tenant,
                    lesson_id=lid,
                    scope=scope,
                    schema_fingerprint=schema_fp,
                    lesson_kind=lesson_kind,
                    content_sha256=stored_sha,
                    trust_state=TRUST_VERIFIED_HUMAN,
                    source_export_sha256=src_sha,
                    created_at_utc=created_iso,
                    expires_at_utc=expires_iso,
                    verified_by_seal=verified_seal,
                )
                conn.execute(
                    "UPDATE client_lessons SET trust_state = ?, expires_at_utc = ?, "
                    "verified_by_seal = ?, hmac_signature = ? WHERE tenant_id = ? AND lesson_id = ?",
                    (TRUST_VERIFIED_HUMAN, expires_iso, verified_seal, new_sig, clean_tenant, lid),
                )
                prev_ref = self._last_envelope_ref(conn)
                sig_ref = f"hmac-lesson:{lid}:{new_sig[-16:]}"
                envelope = _make_lesson_envelope(
                    producer=self._producer,
                    tenant_id=clean_tenant,
                    lesson_id=lid,
                    event_type="lesson.promoted",
                    kind="signature",
                    summary=f"Promoted {lesson_kind} lesson {lid} to VERIFIED_HUMAN.",
                    occurred_at_utc=now_iso,
                    lesson_kind=lesson_kind,
                    scope=scope,
                    schema_fingerprint=schema_fp,
                    source_export_sha256=src_sha,
                    extra_payload={"content_sha256": stored_sha, "expires_at_utc": expires_iso},
                    actor_seal=verified_seal,
                    signature_ref=sig_ref,
                    previous=prev_ref,
                )
                self._append_audit_row(conn, tenant_id=clean_tenant, lesson_id=lid, envelope=envelope)
        finally:
            self._close_if_file(conn)

        promoted = ClientLesson(
            contract=CONTRACT,
            tenant_id=clean_tenant,
            lesson_id=lid,
            scope=scope,
            schema_fingerprint=schema_fp,
            lesson_kind=lesson_kind,
            rule_payload=clean_payload,
            trust_state=TRUST_VERIFIED_HUMAN,
            status=STATUS_ACTIVE,
            source_export_sha256=src_sha,
            created_at_utc=created_iso,
            expires_at_utc=expires_iso,
            verified_by_seal=verified_seal,
            content_sha256=stored_sha,
            hmac_signature=new_sig,
        )
        return promoted, envelope

    def fetch_active_lessons(
        self,
        tenant_id: str,
        *,
        schema_fingerprint: str,
        now_utc: str | datetime | None = None,
        limit: int = DEFAULT_LESSONS_LIMIT,
    ) -> LessonLookupResult:
        """Auto-invalidate drifted/expired lessons, verify HMAC integrity, and return verified lessons."""
        clean_tenant = normalize_tenant_id(tenant_id)
        clean_fp = _require_hex64(schema_fingerprint, "schema_fingerprint")
        cap = _require_non_bool_int(limit, "limit", minimum=1, maximum=20)
        now_dt = _parse_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        now_iso = _format_utc(now_dt)

        invalidated_ids: list[str] = []
        expired_ids: list[str] = []
        tampered_ids: list[str] = []
        active_verified: list[ClientLesson] = []
        provisional_pending: list[ClientLesson] = []
        envelopes: list[dict[str, Any]] = []

        conn = self._connect()
        try:
            with conn:
                prev_ref = self._last_envelope_ref(conn)

                # 1. Auto-invalidate export_schema lessons when schema_fingerprint drifts.
                drift_rows = conn.execute(
                    "SELECT lesson_id, lesson_kind, scope, schema_fingerprint, source_export_sha256 "
                    "FROM client_lessons "
                    "WHERE tenant_id = ? AND status = ? AND scope = ? AND schema_fingerprint != ? "
                    "ORDER BY created_at_utc ASC, lesson_id ASC",
                    (clean_tenant, STATUS_ACTIVE, SCOPE_EXPORT_SCHEMA, clean_fp),
                ).fetchall()
                for lid, lkind, lscope, old_fp, src_sha in drift_rows:
                    conn.execute(
                        "UPDATE client_lessons SET status = ? WHERE tenant_id = ? AND lesson_id = ?",
                        (STATUS_INVALIDATED_SCHEMA_DRIFT, clean_tenant, lid),
                    )
                    env = _make_lesson_envelope(
                        producer=self._producer,
                        tenant_id=clean_tenant,
                        lesson_id=lid,
                        event_type="lesson.invalidated.schema_drift",
                        kind="alert",
                        summary=f"Auto-invalidated {lkind} lesson {lid} due to schema drift.",
                        occurred_at_utc=now_iso,
                        lesson_kind=lkind,
                        scope=lscope,
                        schema_fingerprint=clean_fp,
                        source_export_sha256=src_sha,
                        extra_payload={"previous_schema_fingerprint": old_fp},
                        previous=prev_ref,
                    )
                    self._append_audit_row(conn, tenant_id=clean_tenant, lesson_id=lid, envelope=env)
                    prev_ref = {"seq": int(env["seq"]), "hash": str(env["hash"])}
                    envelopes.append(env)
                    invalidated_ids.append(str(lid))

                # 2. Fetch remaining active candidates for this schema or tenant calendar.
                candidates = conn.execute(
                    "SELECT lesson_id, scope, schema_fingerprint, lesson_kind, rule_payload_json, "
                    "trust_state, status, source_export_sha256, created_at_utc, expires_at_utc, "
                    "verified_by_seal, content_sha256, hmac_signature "
                    "FROM client_lessons "
                    "WHERE tenant_id = ? AND status = ? "
                    "AND ((scope = ? AND schema_fingerprint = ?) OR scope = ?) "
                    "ORDER BY CASE scope WHEN 'export_schema' THEN 0 ELSE 1 END, "
                    "created_at_utc DESC, lesson_id ASC",
                    (clean_tenant, STATUS_ACTIVE, SCOPE_EXPORT_SCHEMA, clean_fp, SCOPE_TENANT_CALENDAR),
                ).fetchall()

                for row in candidates:
                    (
                        lid,
                        lscope,
                        lfp,
                        lkind,
                        payload_json,
                        trust,
                        lstatus,
                        src_sha,
                        created_iso,
                        exp_iso,
                        seal,
                        stored_sha,
                        stored_sig,
                    ) = row
                    # Verify integrity & anti-poisoning BEFORE trusting timestamps or payload.
                    tamper_reason: str | None = None
                    parsed_payload: dict[str, Any] = {}
                    try:
                        parsed_raw = json.loads(payload_json)
                        if not isinstance(parsed_raw, dict):
                            tamper_reason = "non_dict_payload"
                        elif _content_digest(parsed_raw) != stored_sha:
                            tamper_reason = "content_sha256_mismatch"
                        else:
                            expected_sig = _sign_lesson_hmac(
                                self._secret_key,
                                tenant_id=clean_tenant,
                                lesson_id=lid,
                                scope=lscope,
                                schema_fingerprint=lfp,
                                lesson_kind=lkind,
                                content_sha256=stored_sha,
                                trust_state=trust,
                                source_export_sha256=src_sha,
                                created_at_utc=created_iso,
                                expires_at_utc=exp_iso,
                                verified_by_seal=seal,
                            )
                            if not hmac.compare_digest(str(stored_sig), expected_sig):
                                tamper_reason = "hmac_signature_mismatch"
                            else:
                                parsed_payload = _validate_rule_payload(
                                    lkind, parsed_raw, allowed_roles=self._allowed_roles
                                )
                    except (json.JSONDecodeError, LessonError, TypeError, ValueError) as exc:
                        tamper_reason = f"validation_failed:{exc}"

                    if tamper_reason is not None:
                        conn.execute(
                            "UPDATE client_lessons SET status = ? WHERE tenant_id = ? AND lesson_id = ?",
                            (STATUS_REVOKED, clean_tenant, lid),
                        )
                        env = _make_lesson_envelope(
                            producer=self._producer,
                            tenant_id=clean_tenant,
                            lesson_id=lid,
                            event_type="lesson.tamper.detected",
                            kind="alert",
                            summary=f"Revoked tampered/poisoned lesson {lid}: {tamper_reason[:120]}.",
                            occurred_at_utc=now_iso,
                            lesson_kind=lkind,
                            scope=lscope,
                            schema_fingerprint=lfp,
                            source_export_sha256=src_sha if _HEX64_RE.match(str(src_sha)) else "0" * 64,
                            extra_payload={"reason": tamper_reason[:160]},
                            previous=prev_ref,
                        )
                        self._append_audit_row(conn, tenant_id=clean_tenant, lesson_id=lid, envelope=env)
                        prev_ref = {"seq": int(env["seq"]), "hash": str(env["hash"])}
                        envelopes.append(env)
                        tampered_ids.append(str(lid))
                        continue

                    exp_dt = _parse_utc(exp_iso)
                    if now_dt >= exp_dt:
                        conn.execute(
                            "UPDATE client_lessons SET status = ? WHERE tenant_id = ? AND lesson_id = ?",
                            (STATUS_EXPIRED, clean_tenant, lid),
                        )
                        env = _make_lesson_envelope(
                            producer=self._producer,
                            tenant_id=clean_tenant,
                            lesson_id=lid,
                            event_type="lesson.expired",
                            kind="alert",
                            summary=f"Expired {lkind} lesson {lid} (TTL reached at {exp_iso}).",
                            occurred_at_utc=now_iso,
                            lesson_kind=lkind,
                            scope=lscope,
                            schema_fingerprint=lfp,
                            source_export_sha256=src_sha,
                            extra_payload={"expired_at_utc": exp_iso},
                            previous=prev_ref,
                        )
                        self._append_audit_row(conn, tenant_id=clean_tenant, lesson_id=lid, envelope=env)
                        prev_ref = {"seq": int(env["seq"]), "hash": str(env["hash"])}
                        envelopes.append(env)
                        expired_ids.append(str(lid))
                        continue

                    lesson_obj = ClientLesson(
                        contract=CONTRACT,
                        tenant_id=clean_tenant,
                        lesson_id=str(lid),
                        scope=str(lscope),
                        schema_fingerprint=str(lfp),
                        lesson_kind=str(lkind),
                        rule_payload=parsed_payload,
                        trust_state=str(trust),
                        status=str(lstatus),
                        source_export_sha256=str(src_sha),
                        created_at_utc=str(created_iso),
                        expires_at_utc=str(exp_iso),
                        verified_by_seal=seal,
                        content_sha256=str(stored_sha),
                        hmac_signature=str(stored_sig),
                    )
                    if trust == TRUST_VERIFIED_HUMAN:
                        if len(active_verified) < cap:
                            active_verified.append(lesson_obj)
                    else:
                        provisional_pending.append(lesson_obj)
        finally:
            self._close_if_file(conn)

        return LessonLookupResult(
            active_verified=tuple(active_verified),
            provisional_pending=tuple(provisional_pending),
            invalidated_ids=tuple(invalidated_ids),
            expired_ids=tuple(expired_ids),
            tampered_ids=tuple(tampered_ids),
            envelopes=tuple(envelopes),
        )

    def verify_audit_chain(self) -> list[str]:
        """Verify append-only lesson_audit_events hash chain (empty list means valid)."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT seq, tenant_id, lesson_id, event_type, occurred_at_utc, "
                "envelope_hash, prev_hash, envelope_json "
                "FROM lesson_audit_events ORDER BY seq ASC"
            ).fetchall()
        finally:
            self._close_if_file(conn)

        envelopes: list[dict[str, Any]] = []
        errors: list[str] = []
        for idx, (seq, _tid, _lid, _etype, _occ, env_hash, prev_hash, env_json) in enumerate(rows, start=1):
            if int(seq) != idx:
                errors.append(f"row {idx}: seq {seq} != {idx}")
            try:
                parsed = json.loads(env_json)
            except json.JSONDecodeError as exc:
                errors.append(f"row {idx}: invalid envelope_json ({exc})")
                continue
            if parsed.get("hash") != env_hash or parsed.get("prev_hash") != prev_hash:
                errors.append(f"row {idx}: audit metadata mismatch against envelope_json")
            envelopes.append(parsed)
        errors.extend(sobre.verificar_cadena(envelopes))
        return errors

    def export_audit_stream(self) -> tuple[dict[str, Any], ...]:
        """Return the full chained event-envelope/1 audit stream from seq=1."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT envelope_json FROM lesson_audit_events ORDER BY seq ASC"
            ).fetchall()
        finally:
            self._close_if_file(conn)
        return tuple(json.loads(row[0]) for row in rows)


__all__ = [
    "CONTRACT",
    "DEFAULT_LESSONS_LIMIT",
    "GENERIC_TENANT_SLUGS",
    "LESSON_AGGREGATION_SEMANTICS",
    "LESSON_COLUMN_ROLE_MAPPING",
    "LESSON_DUPLICATE_COLUMN",
    "LESSON_REPEATED_HEADERS",
    "LESSON_SHIFT_CUTOFF",
    "LESSON_TIMEZONE_NORM",
    "MAX_PROVISIONAL_TTL_DAYS",
    "MAX_VERIFIED_TTL_DAYS",
    "SCOPE_EXPORT_SCHEMA",
    "SCOPE_TENANT_CALENDAR",
    "STATUS_ACTIVE",
    "STATUS_EXPIRED",
    "STATUS_INVALIDATED_SCHEMA_DRIFT",
    "STATUS_REVOKED",
    "TRUST_PROVISIONAL",
    "TRUST_VERIFIED_HUMAN",
    "VALID_LESSON_KINDS",
    "VALID_SCOPES",
    "VALID_SEMANTICS_CLASSES",
    "VALID_STATUSES",
    "VALID_TRUST_STATES",
    "ClientLesson",
    "ClientLessonStore",
    "LessonError",
    "LessonLookupResult",
    "LessonSecurityError",
    "LessonValidationError",
    "compute_schema_fingerprint",
    "normalize_tenant_id",
]
