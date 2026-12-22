"""Autonomy tiers -- A3 "execute" layer (Linchpin 3.0 PR-6, plan S5).

``config/event_routing.yaml`` already carries an ``autonomy_tier`` per route
(PR-4), and its own header comment says the quiet part out loud: "tiers are
enforced starting PR-6's autonomy.py; here the tier is carried as data only".
This module is that enforcement -- it turns the label into actual behavior
for the two shapes a routed tool result can take (plan S5, A3 row):

(a) **Analysis-only tools** (the common case -- most of ``scm_agent/tools.py``'s
    50 registered tools): a routed run produces a
    ``nosilo_core.types.JobResult`` with no system-of-record write attached.
    :func:`enforce_analysis_tier` gates it:

      - **T1** auto-execute: the tool already ran (through the real QA gate)
        and ``handle_event_tiered`` already let ``notify()`` fire -- this is
        informational autonomy, not a human gate. The tool's own protected
        outcome (``result.guided``) is returned as-is. What makes this
        "audited, not silent" is a durable :class:`AutonomyRecord` written to
        :class:`AutonomyLedger` with ``status=STATUS_AUTO_EXECUTED``.
      - **T2** one-click approval: the analysis still ran (and is still
        QA-gated), but the result is held as a ``STATUS_PENDING``
        :class:`AutonomyRecord` instead of being announced as done --
        ``handle_event_tiered`` suppresses the automatic notify for this
        tier. The returned outcome is a ``HANDOFF`` naming the pending
        record's id; :func:`acknowledge_pending` is the accept/approve
        function PR-7's ``POST /api/approvals/{id}`` calls to complete it.
      - **T3** full escalation: wrapped in a real ``ESCALATED`` outcome via
        ``nosilo_core/escalation.py`` (never a hand-rolled one) and recorded with
        ``status=STATUS_ESCALATED`` -- never treated as done, never
        auto-notified.

(b) **Writeback-capable tool results** (``odoo_replenishment``,
    ``excel_replenishment`` -- the few tools whose report carries a staged
    ``nosilo_core.writeback.Changeset``, not just a ``JobResult``):
    :func:`enforce_writeback_tier` gates the changeset directly:

      - **T1** auto-applies (``writeback.apply(..., auto_apply_reversible=True)``)
        ONLY when ``changeset.risk_tier == writeback.TIER_REVERSIBLE``. An
        irreversible changeset is downgraded to the same human-approval
        ``HANDOFF`` as T2 -- see that function's docstring for why this does
        not weaken ``writeback.requires_approval()``'s hard-coded invariant,
        only adds a second, independent layer in front of it.
      - **T2** stages only: returns a ``HANDOFF`` naming the exact
        ``approve()``/``apply()`` call a human must make. Never calls either.
      - **T3** escalates outright, before any apply is attempted.

Neither path needs its own ``jobs/qa.py``-style ``verify_*``/``*_passed``
gate: there is no new deliverable/report here to QA -- the routed tool's own
QA veto (plan rule 2) already ran upstream, and every ``GuidedOutcome`` this
module returns is itself checked by ``nosilo_core.guided.verify_guided`` at
construction time (``as_handoff``/``as_executed``/``escalate`` all raise or
enforce the contract already). This mirrors PR-1/PR-2's precedent of
skipping a QA function where the module has no ``JobReport`` to gate.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import statistics
import threading
import time
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from nosilo_core import autonomy as core_autonomy
from nosilo_core import edge_policy, escalation, writeback
from nosilo_core.access import PRINCIPAL_HUMAN, Principal
from nosilo_core.escalation import escalate
from nosilo_core.guided import GuidedOutcome, HandoffPacket, as_executed, as_handoff
from nosilo_core.state_machine import StateMachineSpec, StateSnapshot
from nosilo_core.types import STATUS_OK
from nosilo_core.writeback_store import open_sqlite, sqlite_tx
from src.data_paths import resolve_state_path

from .event_intent import (
    DEFAULT_ROUTING_PATH,
    VALID_AUTONOMY_TIERS,
    Route,
    RoutedResult,
    load_routing,
    resolve_route,
)
from .event_intent import handle_event as _handle_event
from .events import Event
from .orchestrator import Orchestrator

# Friendly aliases for VALID_AUTONOMY_TIERS's three values -- reused (not
# redefined) from event_intent.py so the two modules can never disagree about
# what a valid tier string is.
TIER_T1, TIER_T2, TIER_T3 = VALID_AUTONOMY_TIERS

# AutonomyRecord.status values.
STATUS_AUTO_EXECUTED = "auto_executed"   # T1: ran autonomously, audited
STATUS_PENDING = "pending"               # T2: awaiting one-click acknowledgment
STATUS_ACKNOWLEDGED = "acknowledged"     # T2: a human completed the acknowledgment
STATUS_ESCALATED = "escalated"           # T3: routed to a human, never auto-actioned
STATUS_EXPIRED = "expired"               # T2: the approval window lapsed, unacted on
STATUS_APPLYING = "applying"             # T2 escritura: firmada, el conector esta escribiendo
STATUS_APPLIED = "applied"               # T2 escritura: firmada por una persona nombrada y aplicada
STATUS_REJECTED = "rejected"             # T2: vetado -- queda como calibracion, nunca como falla

#: ``AutonomyRecord.event_type`` de los pendientes que son escrituras (``enforce_writeback_tier``).
WRITEBACK_EVENT_TYPE = "writeback"

#: Campos fisicos de dominio que nunca pueden tomar valor negativo al cruzar a ERP/sistema externo.
NON_NEGATIVE_DOMAIN_FIELDS: frozenset[str] = frozenset({"safety_stock", "reorder_point"})


def _apply_domain_bounds(policy: edge_policy.EdgePolicy) -> edge_policy.EdgePolicy:
    """Fuerza ``min_value >= 0.0`` en bandas de cantidades fisicas no negativas."""
    updated = dict(policy.envelopes)
    changed = False
    for fld, band in policy.envelopes.items():
        if fld in NON_NEGATIVE_DOMAIN_FIELDS and (band.min_value is None or band.min_value < 0.0):
            updated[fld] = replace(band, min_value=0.0)
            changed = True
    return replace(policy, envelopes=updated) if changed else policy

# Explicit sub-states of a queued T2 item (analysis or writeback).
REVIEW_PENDING_ACK = "pending_ack"
REVIEW_UNOPENED = "unopened"
REVIEW_DWELLING = "reviewing"
REVIEW_READY = "ready_to_sign"
REVIEW_UNFULFILLABLE_TTL = "unfulfillable_ttl"
APPLYING_STALE_SECONDS = 300.0

WRITEBACK_REVIEW_MACHINE = StateMachineSpec(
    name="autonomy_writeback_review",
    states=(
        REVIEW_PENDING_ACK,
        REVIEW_UNOPENED,
        REVIEW_DWELLING,
        REVIEW_READY,
        REVIEW_UNFULFILLABLE_TTL,
        STATUS_APPLYING,
        STATUS_APPLIED,
        STATUS_REJECTED,
        STATUS_EXPIRED,
    ),
    initial=REVIEW_UNOPENED,
    transitions={
        REVIEW_PENDING_ACK: (STATUS_APPLIED, STATUS_REJECTED, STATUS_EXPIRED),
        REVIEW_UNOPENED: (REVIEW_DWELLING, REVIEW_READY, STATUS_REJECTED, STATUS_EXPIRED),
        REVIEW_DWELLING: (REVIEW_DWELLING, REVIEW_READY, STATUS_REJECTED, STATUS_EXPIRED),
        REVIEW_READY: (REVIEW_DWELLING, STATUS_APPLYING, STATUS_APPLIED, STATUS_REJECTED, STATUS_EXPIRED),
        REVIEW_UNFULFILLABLE_TTL: (
            REVIEW_UNFULFILLABLE_TTL,
            REVIEW_DWELLING,
            STATUS_REJECTED,
            STATUS_EXPIRED,
        ),
        STATUS_APPLYING: (STATUS_APPLIED, REVIEW_READY, STATUS_EXPIRED),
        STATUS_APPLIED: (),
        STATUS_REJECTED: (),
        STATUS_EXPIRED: (),
    },
    terminal=frozenset({STATUS_APPLIED, STATUS_REJECTED, STATUS_EXPIRED}),
    actions={
        "acknowledge": ((REVIEW_PENDING_ACK,), STATUS_APPLIED),
        "open": (
            (REVIEW_UNOPENED, REVIEW_DWELLING, REVIEW_READY, REVIEW_UNFULFILLABLE_TTL),
            REVIEW_DWELLING,
        ),
        "approve": ((REVIEW_READY, STATUS_APPLYING), STATUS_APPLIED),
        "reject": (
            (
                REVIEW_PENDING_ACK,
                REVIEW_UNOPENED,
                REVIEW_DWELLING,
                REVIEW_READY,
                REVIEW_UNFULFILLABLE_TTL,
            ),
            STATUS_REJECTED,
        ),
        "expire": (
            (
                REVIEW_PENDING_ACK,
                REVIEW_UNOPENED,
                REVIEW_DWELLING,
                REVIEW_READY,
                REVIEW_UNFULFILLABLE_TTL,
                STATUS_APPLYING,
            ),
            STATUS_EXPIRED,
        ),
    },
)

# Env-override convention matching scm_agent/events.py's DEFAULT_PATH and
# src/state/store.py's LINCHPIN_STATE_PATH.
DEFAULT_PATH = resolve_state_path("autonomy")


#: Queue retention lifetime (24 h default), decoupled from the 120 s post-signature TTL.
DEFAULT_QUEUE_TTL_SECONDS = 86400.0
#: Maximum concurrently open pending writeback reviews per reviewer.
CONCURRENT_REVIEW_LIMIT = 1
#: Anti-rubber-stamp detection parameters aligned with ``erp-control-seam``.
VELOCITY_WINDOW = 20
RUSHED_FACTOR = 1.1
RUSHED_MIN_COUNT = 18
CADENCE_MEDIAN_FACTOR = 1.25
CADENCE_MAX_STDEV_SECONDS = 0.5
CADENCE_MAX_REJECT_RATE = 0.10
RUBBER_STAMP_COOLDOWN_SECONDS = 24 * 3600.0


def _default_ttl_seconds() -> float:
    """Maximum time a queued T2 item stays pending before expiring.

    Decoupled from ``writeback.APPROVAL_TTL_SECONDS`` (120 s post-signature lifetime):
    checks ``LINCHPIN_QUEUE_MAX_AGE_SECONDS`` first, then legacy
    ``LINCHPIN_AUTONOMY_TTL_SECONDS``, falling back to ``86400.0`` seconds (24 h).
    """
    raw = os.environ.get("LINCHPIN_QUEUE_MAX_AGE_SECONDS", "").strip()
    if not raw:
        raw = os.environ.get("LINCHPIN_AUTONOMY_TTL_SECONDS", "").strip()
    if not raw:
        return DEFAULT_QUEUE_TTL_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_QUEUE_TTL_SECONDS
    if not math.isfinite(value) or value <= 0:
        return DEFAULT_QUEUE_TTL_SECONDS
    return value


# Resolved once at import (mirrors DEFAULT_PATH). Kept a module global so a
# test can monkeypatch it, and so record() reads it lazily at call time.
DEFAULT_TTL_SECONDS = _default_ttl_seconds()


def ttl_for_risk_tier(
    risk_tier: str,
    *,
    ttl_seconds: float | None = None,
    policy: writeback.TTLPolicy = writeback.RISK_TIER_TTL_POLICY,
) -> float:
    """Resolve and validate the approval TTL window (seconds) for ``risk_tier``.

    Delegates core TTL enforcement to ``nosilo_core.autonomy.resolve_risk_tier_ttl``
    while honoring ``LINCHPIN_AUTONOMY_TTL_SECONDS`` for reversible defaults.
    """
    if ttl_seconds is None and risk_tier != writeback.TIER_IRREVERSIBLE:
        raw = os.environ.get("LINCHPIN_AUTONOMY_TTL_SECONDS", "").strip()
        if raw:
            return core_autonomy.resolve_risk_tier_ttl(
                risk_tier, ttl_seconds=_default_ttl_seconds(), policy=policy
            )
    return core_autonomy.resolve_risk_tier_ttl(risk_tier, ttl_seconds=ttl_seconds, policy=policy)


def _normalize_route_keys(route_keys: str | Iterable[str]) -> tuple[str, ...]:
    if isinstance(route_keys, str):
        cleaned = route_keys.strip()
        return (cleaned,) if cleaned else ()
    seen: list[str] = []
    for k in route_keys:
        cleaned = str(k).strip()
        if cleaned and cleaned not in seen:
            seen.append(cleaned)
    return tuple(seen)


@dataclass(frozen=True)
class ReviewHealthSummary:
    """Aggregated human review telemetry and anti-rubber-stamp gate status for a route."""

    route_key: str
    reviewed_count: int
    approved_count: int
    rejected_count: int
    recent_alerts: int
    promotion_frozen: bool
    alerts: tuple[dict[str, Any], ...] = ()


def _ensure_utc(dt: datetime) -> datetime:
    """Treat a naive datetime as already-UTC; convert an aware one to UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class AutonomyRecord:
    """One audited autonomy action -- a T1 auto-execution, a T2
    pending/acknowledged item, or a T3 escalation. The durable evidence that
    "the agent already ran and told someone" (T1) or "this is awaiting a
    human" (T2) is never just an in-memory GuidedOutcome nobody persisted.
    """

    id: str
    tier: str
    status: str
    event_type: str
    event_id: str
    summary: str
    created_at: datetime
    sku: str | None = None
    tool: str | None = None
    acknowledged_by: str | None = None
    acknowledged_at: datetime | None = None
    # Only T2 pending records carry a deadline. T1/T3 (and legacy rows written
    # before the TTL existed) leave this None and never expire -- see
    # is_expired().
    expires_at: datetime | None = None
    # Lo que un pendiente necesita para resolverse ademas del resumen: en una
    # escritura, el changeset serializado, por que esta en la cola, el tiempo
    # minimo de inspeccion y quien lo abrio. None en las filas de analisis y en
    # las anteriores a esta columna.
    payload: dict[str, Any] | None = None

    @property
    def is_writeback(self) -> bool:
        return bool(self.payload) and self.payload is not None and self.payload.get("kind") == WRITEBACK_EVENT_TYPE

    def is_expired(self, now: datetime | None = None) -> bool:
        """True once the T2 approval window has lapsed. A record with no
        deadline (``expires_at is None`` -- every T1/T3 row, and every legacy
        pending row predating this field) is never expired, so old data can
        always still be acknowledged rather than silently lapsing."""
        if self.expires_at is None:
            return False
        moment = _ensure_utc(now) if now is not None else datetime.now(timezone.utc)
        return moment >= self.expires_at

    def remaining_review_seconds(self, now: float | None = None) -> float:
        """Remaining mandatory inspection seconds (>= 0.0) for a writeback item."""
        payload = self.payload or {}
        needed = float(payload.get("min_review_seconds") or 0.0)
        opened_at = payload.get("opened_at")
        if opened_at is None:
            return max(0.0, needed)
        ts = time.time() if now is None else now
        return max(0.0, needed - (ts - float(opened_at)))

    def review_snapshot(
        self,
        now: float | None = None,
        *,
        store: writeback.InMemoryStore | None = None,
        signer: Principal | None = None,
        signing_configured: bool | None = None,
    ) -> StateSnapshot:
        """Compute canonical machine-readable review state for UX/DX/AX."""
        return _build_review_snapshot(
            self,
            now,
            store=store,
            signer=signer,
            signing_configured=signing_configured,
        )

    lifecycle = review_snapshot


def _is_applying_stale(record: AutonomyRecord, now: float | None) -> bool:
    payload = record.payload or {}
    applying_at = payload.get("applying_at")
    if applying_at is None:
        return True
    ts = time.time() if now is None else now
    return (ts - float(applying_at)) >= APPLYING_STALE_SECONDS


def _store_already_applied(record: AutonomyRecord, store: writeback.InMemoryStore | None) -> bool:
    if store is None or not record.is_writeback:
        return False
    cs = writeback.changeset_from_dict(record.payload["changeset"])
    return cs.idempotency_key in store.applied_keys() and not _not_reflected(store, cs)


def _ready_sign_blockers(
    record: AutonomyRecord,
    store: writeback.InMemoryStore | None,
    signer: Principal | None,
    signing_configured: bool | None,
) -> tuple[tuple[str, ...], str | None]:
    payload = record.payload or {}
    if signing_configured is False:
        return (("LINCHPIN_APPROVAL_SECRET not configured",), "secret_not_configured")
    if signer is not None:
        if signer.kind != PRINCIPAL_HUMAN or not signer.id.strip() or signer.id in RESERVED_SIGNER_IDS:
            return (("named human principal required",), "named_person_required")
        allowed = payload.get("allowed_signers") or []
        if allowed and signer.id not in allowed:
            return ((f"{signer.id} not in charter signers",), "unauthorized_signer")
        if payload.get("opened_by") != signer.id:
            return ((f"{signer.id} did not open this item",), "signer_mismatch")
    if store is not None and not _store_already_applied(record, store):
        cs = writeback.changeset_from_dict(payload["changeset"])
        drift = _drift_reasons(store, cs)
        if drift:
            return ((drift[0],), "store_drifted")
    return ((), None)


def _pending_review_substate(record: AutonomyRecord, now: float | None) -> tuple[str, tuple[str, ...]]:
    payload = record.payload or {}
    needed = float(payload.get("min_review_seconds") or 0.0)
    if record.expires_at is not None and needed > 0:
        ttl_window = (_ensure_utc(record.expires_at) - _ensure_utc(record.created_at)).total_seconds()
        if needed >= ttl_window:
            return (
                REVIEW_UNFULFILLABLE_TTL,
                (f"min_review_seconds ({needed:g}s) >= TTL window ({ttl_window:g}s)",),
            )
    opened_by = payload.get("opened_by")
    if not opened_by:
        return REVIEW_UNOPENED, ("must open item for inspection before signing",)
    rem = record.remaining_review_seconds(now)
    if rem > 0:
        return REVIEW_DWELLING, (f"mandatory inspection window active ({math.ceil(rem)}s remaining)",)
    return REVIEW_READY, ()


def _applying_snapshot(
    record: AutonomyRecord,
    now: float | None,
    moment: datetime,
    store: writeback.InMemoryStore | None,
) -> StateSnapshot:
    already = _store_already_applied(record, store)
    stale = _is_applying_stale(record, now)
    if not already and stale and record.is_expired(moment):
        return WRITEBACK_REVIEW_MACHINE.snapshot(
            STATUS_EXPIRED,
            enabled_actions=(),
            blocking_reasons=("orphaned applying lease lapsed past TTL",),
            reason_code="expired",
            recovery_action="Re-stage and re-propose changeset",
        )
    if already or stale:
        return WRITEBACK_REVIEW_MACHINE.snapshot(
            STATUS_APPLYING,
            enabled_actions=("approve",),
            reason_code="applying_recoverable",
            recovery_action="Retry approve to finalize ledger state",
        )
    return WRITEBACK_REVIEW_MACHINE.snapshot(
        STATUS_APPLYING,
        enabled_actions=(),
        blocking_reasons=("connector write currently in flight",),
        reason_code="applying",
    )


def _build_review_snapshot(
    record: AutonomyRecord,
    now: float | None,
    *,
    store: writeback.InMemoryStore | None = None,
    signer: Principal | None = None,
    signing_configured: bool | None = None,
) -> StateSnapshot:
    moment = _moment(now)
    if record.status in (STATUS_APPLIED, STATUS_ACKNOWLEDGED, STATUS_AUTO_EXECUTED):
        return WRITEBACK_REVIEW_MACHINE.snapshot(STATUS_APPLIED, reason_code="applied")
    if record.status == STATUS_REJECTED:
        return WRITEBACK_REVIEW_MACHINE.snapshot(STATUS_REJECTED, reason_code="rejected")
    if record.status == STATUS_APPLYING:
        return _applying_snapshot(record, now, moment, store)
    if record.status in (STATUS_EXPIRED, STATUS_ESCALATED) or record.is_expired(moment):
        return WRITEBACK_REVIEW_MACHINE.snapshot(
            STATUS_EXPIRED,
            blocking_reasons=("approval TTL window has lapsed; re-propose changeset",),
            reason_code="expired",
            recovery_action="Re-stage and re-propose changeset",
        )
    if not record.is_writeback:
        return WRITEBACK_REVIEW_MACHINE.snapshot(
            REVIEW_PENDING_ACK,
            enabled_actions=("acknowledge", "reject"),
            reason_code=REVIEW_PENDING_ACK,
        )
    substate, blockers = _pending_review_substate(record, now)
    if substate == REVIEW_UNFULFILLABLE_TTL:
        return WRITEBACK_REVIEW_MACHINE.snapshot(
            substate,
            enabled_actions=("open", "reject"),
            blocking_reasons=blockers,
            reason_code=substate,
            recovery_action="Reject item and adjust policy min_review_seconds or TTL",
        )
    if substate != REVIEW_READY:
        return WRITEBACK_REVIEW_MACHINE.snapshot(
            substate,
            enabled_actions=("open", "reject"),
            blocking_reasons=blockers,
            reason_code=substate,
        )
    sign_blockers, sign_code = _ready_sign_blockers(record, store, signer, signing_configured)
    enabled = ("open", "reject") if sign_blockers else ("open", "approve", "reject")
    return WRITEBACK_REVIEW_MACHINE.snapshot(
        REVIEW_READY,
        enabled_actions=enabled,
        blocking_reasons=sign_blockers,
        reason_code=sign_code or REVIEW_READY,
        recovery_action="Reject drifted item and re-stage" if sign_code == "store_drifted" else None,
    )


def _row_to_record(row: tuple[Any, ...]) -> AutonomyRecord:
    (id_, tier, status, event_type, event_id, sku, tool, summary, created_at,
     acknowledged_by, acknowledged_at, expires_at, payload) = row
    return AutonomyRecord(
        id=id_, tier=tier, status=status, event_type=event_type, event_id=event_id,
        summary=summary, created_at=datetime.fromisoformat(created_at), sku=sku, tool=tool,
        acknowledged_by=acknowledged_by,
        acknowledged_at=datetime.fromisoformat(acknowledged_at) if acknowledged_at else None,
        expires_at=datetime.fromisoformat(expires_at) if expires_at else None,
        payload=json.loads(payload) if payload else None,
    )


def _payload_json(payload: Mapping[str, Any] | None) -> str | None:
    """``payload`` como texto JSON estricto, o ``ValueError`` que dice que se guardaba. Estricto =
    sin NaN ni infinitos: lo que entra a la cola tiene que volver igual."""
    if payload is None:
        return None
    try:
        return json.dumps(payload, allow_nan=False, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"el pendiente no se puede guardar (evidencia o datos no son JSON): {exc}") from exc


class AutonomyLedger:
    """SQLite-backed audit trail for every T1/T2/T3 decision (A3's own
    ledger, alongside ``scm_agent.events.EventLedger`` and
    ``nosilo_core.writeback_store.SqliteAuditLedger``).

    ``path`` is injectable so tests never touch a real data directory: pass
    ``":memory:"`` for a pure in-process ledger, or a ``tmp_path``-based file
    to also exercise the on-disk path.
    """

    def __init__(self, path: str | Path = DEFAULT_PATH) -> None:
        self._path = str(path)
        self._lock = threading.RLock()
        self._conn = open_sqlite(self._path)
        with sqlite_tx(self._conn, self._lock):
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS autonomy_actions ("
                " id TEXT PRIMARY KEY,"
                " tier TEXT NOT NULL,"
                " status TEXT NOT NULL,"
                " event_type TEXT NOT NULL,"
                " event_id TEXT NOT NULL,"
                " sku TEXT,"
                " tool TEXT,"
                " summary TEXT NOT NULL,"
                " created_at TEXT NOT NULL,"
                " acknowledged_by TEXT,"
                " acknowledged_at TEXT,"
                " expires_at TEXT,"
                " payload TEXT"
                ")"
            )
            self._migrate_add_expires_at()
            self._migrate_add_payload()
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_autonomy_status ON autonomy_actions(status)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_autonomy_event_id ON autonomy_actions(event_id)")
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS writeback_drift_history ("
                " idempotency_key TEXT NOT NULL,"
                " entity_id TEXT NOT NULL,"
                " field TEXT NOT NULL,"
                " before_json TEXT NOT NULL,"
                " after_json TEXT NOT NULL,"
                " applied_at REAL NOT NULL,"
                " rolled_back_at REAL,"
                " PRIMARY KEY (idempotency_key, entity_id, field)"
                ")"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_writeback_drift_lookup"
                " ON writeback_drift_history(entity_id, field, applied_at)"
            )
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS review_telemetry ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " route_key TEXT NOT NULL,"
                " record_id TEXT NOT NULL,"
                " principal_id TEXT NOT NULL,"
                " decision TEXT NOT NULL,"
                " waited_seconds REAL NOT NULL,"
                " min_review_seconds REAL NOT NULL,"
                " ts_epoch REAL NOT NULL,"
                " ts_utc TEXT NOT NULL"
                ")"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_review_telemetry_route ON review_telemetry(route_key, decision, id)"
            )
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS rubber_stamp_alerts ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " route_key TEXT NOT NULL,"
                " rule TEXT NOT NULL,"
                " ts_epoch REAL NOT NULL,"
                " ts_utc TEXT NOT NULL"
                ")"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_rubber_stamp_route ON rubber_stamp_alerts(route_key, ts_epoch)"
            )
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS promotion_gates ("
                " route_key TEXT PRIMARY KEY,"
                " frozen INTEGER NOT NULL DEFAULT 0,"
                " reason TEXT NOT NULL DEFAULT '',"
                " updated_at_epoch REAL NOT NULL,"
                " updated_at_utc TEXT NOT NULL"
                ")"
            )

    def _migrate_add_expires_at(self) -> None:
        self._add_column_if_missing("expires_at")

    def _migrate_add_payload(self) -> None:
        self._add_column_if_missing("payload")

    def _add_column_if_missing(self, column: str) -> None:
        if column not in ("expires_at", "payload"):
            raise ValueError(f"columna no prevista: {column!r}")
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(autonomy_actions)")}
        if column in columns:
            return
        try:
            self._conn.execute(f"ALTER TABLE autonomy_actions ADD COLUMN {column} TEXT")
        except sqlite3.OperationalError as exc:
            if "duplicate column name" not in str(exc).lower():
                raise

    def record(
        self,
        *,
        tier: str,
        status: str,
        event_type: str,
        event_id: str,
        summary: str,
        sku: str | None = None,
        tool: str | None = None,
        now: datetime | None = None,
        ttl_seconds: float | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> AutonomyRecord:
        created_at = _ensure_utc(now) if now is not None else datetime.now(timezone.utc)
        expires_at: datetime | None = None
        if status == STATUS_PENDING:
            ttl = ttl_seconds if ttl_seconds is not None else DEFAULT_TTL_SECONDS
            expires_at = created_at + timedelta(seconds=ttl)
        payload_text = _payload_json(payload)
        record_id = uuid.uuid4().hex
        with sqlite_tx(self._conn, self._lock):
            self._conn.execute(
                "INSERT INTO autonomy_actions"
                " (id, tier, status, event_type, event_id, sku, tool, summary, created_at, expires_at, payload)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (record_id, tier, status, event_type, event_id, sku, tool, summary,
                 created_at.isoformat(), expires_at.isoformat() if expires_at else None, payload_text),
            )
        return AutonomyRecord(
            id=record_id, tier=tier, status=status, event_type=event_type, event_id=event_id,
            summary=summary, created_at=created_at, sku=sku, tool=tool, expires_at=expires_at,
            payload=json.loads(payload_text) if payload_text else None,
        )

    _SELECT_COLUMNS = (
        "id, tier, status, event_type, event_id, sku, tool, summary, created_at,"
        " acknowledged_by, acknowledged_at, expires_at, payload"
    )

    def get(self, record_id: str) -> AutonomyRecord | None:
        with self._lock:
            row = self._conn.execute(
                f"SELECT {self._SELECT_COLUMNS} FROM autonomy_actions WHERE id = ?",
                (record_id,),
            ).fetchone()
        return _row_to_record(row) if row else None

    def list_pending(self, now: datetime | None = None) -> list[AutonomyRecord]:
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {self._SELECT_COLUMNS} FROM autonomy_actions WHERE status = ? ORDER BY rowid ASC",
                (STATUS_PENDING,),
            ).fetchall()
        records = [_row_to_record(r) for r in rows]
        if now is None:
            return records
        return [r for r in records if not r.is_expired(now)]

    def list_all(self) -> list[AutonomyRecord]:
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {self._SELECT_COLUMNS} FROM autonomy_actions ORDER BY rowid ASC"
            ).fetchall()
        return [_row_to_record(r) for r in rows]

    def expire_stale(self, now: datetime | None = None) -> list[AutonomyRecord]:
        moment = _ensure_utc(now) if now is not None else datetime.now(timezone.utc)
        epoch_now = moment.timestamp()
        with sqlite_tx(self._conn, self._lock):
            lapsed = [r for r in self.list_pending() if r.is_expired(moment)]
            applying_rows = self._conn.execute(
                f"SELECT {self._SELECT_COLUMNS} FROM autonomy_actions WHERE status = ? ORDER BY rowid ASC",
                (STATUS_APPLYING,),
            ).fetchall()
            stale_applying = [
                rec
                for rec in (_row_to_record(r) for r in applying_rows)
                if rec.is_expired(moment) and _is_applying_stale(rec, epoch_now)
            ]
            if not lapsed and not stale_applying:
                return []
            # AND status = ...: un pendiente que alguien firmo entre la lectura y este UPDATE no
            # puede quedar como vencido.
            if lapsed:
                self._conn.executemany(
                    "UPDATE autonomy_actions SET status = ? WHERE id = ? AND status = ?",
                    [(STATUS_EXPIRED, r.id, STATUS_PENDING) for r in lapsed],
                )
            if stale_applying:
                self._conn.executemany(
                    "UPDATE autonomy_actions SET status = ? WHERE id = ? AND status = ?",
                    [(STATUS_EXPIRED, r.id, STATUS_APPLYING) for r in stale_applying],
                )
        candidates = [*lapsed, *stale_applying]
        return [r for r in (self.get(r.id) for r in candidates) if r is not None and r.status == STATUS_EXPIRED]

    def acknowledge(self, record_id: str, approved_by: str, *, now: datetime | None = None) -> AutonomyRecord:
        """Flip a ``STATUS_PENDING`` record to ``STATUS_ACKNOWLEDGED`` atomically."""
        acknowledged_at = _ensure_utc(now) if now is not None else datetime.now(timezone.utc)
        with sqlite_tx(self._conn, self._lock):
            existing = self.get(record_id)
            if existing is None:
                raise KeyError(f"no autonomy record with id {record_id!r}")
            if existing.status != STATUS_PENDING:
                raise ValueError(
                    f"autonomy record {record_id!r} is not pending (status={existing.status!r}) -- "
                    "only a T2 record still awaiting acknowledgment can be acknowledged"
                )
            if existing.is_writeback:
                raise ValueError(
                    f"autonomy record {record_id!r} es una escritura: se aprueba con la firma de una persona "
                    "nombrada (approve_pending_writeback), no se acusa recibo"
                )
            if existing.is_expired(acknowledged_at):
                assert existing.expires_at is not None
                raise ValueError(
                    f"autonomy record {record_id!r} expired at {existing.expires_at.isoformat()} -- "
                    "the one-click approval window has closed; re-trigger the action instead of "
                    "acknowledging a stale request"
                )
            cursor = self._conn.execute(
                "UPDATE autonomy_actions SET status = ?, acknowledged_by = ?, acknowledged_at = ?"
                " WHERE id = ? AND status = ?",
                (STATUS_ACKNOWLEDGED, approved_by, acknowledged_at.isoformat(), record_id, STATUS_PENDING),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"autonomy record {record_id!r} is not pending")
            updated = self.get(record_id)
            assert updated is not None
            return updated

    def set_payload(self, record_id: str, payload: Mapping[str, Any]) -> AutonomyRecord:
        with sqlite_tx(self._conn, self._lock):
            cursor = self._conn.execute(
                "UPDATE autonomy_actions SET payload = ? WHERE id = ? AND status = ?",
                (_payload_json(payload), record_id, STATUS_PENDING),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"autonomy record {record_id!r} no esta pendiente")
            updated = self.get(record_id)
            assert updated is not None
            return updated

    def find_pending(
        self, event_type: str, event_id: str, *, now: datetime | None = None
    ) -> AutonomyRecord | None:
        """El pendiente vivo de ese evento, si hay uno: proponer dos veces lo mismo no abre dos filas.

        Si una fila ``pending`` (o un ``applying`` huerfano) previa ya vencio, se barre a
        ``expired`` aca mismo para que una clave vencida nunca bloquee de por vida una nueva
        propuesta legitima.
        """
        moment = _ensure_utc(now) if now is not None else datetime.now(timezone.utc)
        epoch_now = moment.timestamp()
        with sqlite_tx(self._conn, self._lock):
            rows = self._conn.execute(
                f"SELECT {self._SELECT_COLUMNS} FROM autonomy_actions"
                " WHERE status IN (?, ?) AND event_type = ? AND event_id = ? ORDER BY rowid ASC",
                (STATUS_PENDING, STATUS_APPLYING, event_type, event_id),
            ).fetchall()
            for row in rows:
                rec = _row_to_record(row)
                if rec.status == STATUS_PENDING and rec.is_expired(moment):
                    self._transition(rec.id, STATUS_PENDING, STATUS_EXPIRED)
                    continue
                if rec.status == STATUS_APPLYING:
                    if _is_applying_stale(rec, epoch_now) and rec.is_expired(moment):
                        self._transition(rec.id, STATUS_APPLYING, STATUS_EXPIRED)
                        continue
                    if _is_applying_stale(rec, epoch_now):
                        # Recover orphaned non-expired claim back to pending so operator can act.
                        cleaned = {k: v for k, v in (rec.payload or {}).items() if k != "applying_at"}
                        self._conn.execute(
                            "UPDATE autonomy_actions SET status = ?, payload = ? WHERE id = ? AND status = ?",
                            (STATUS_PENDING, _payload_json(cleaned), rec.id, STATUS_APPLYING),
                        )
                        return self.get(rec.id)
                return rec
            return None

    def _transition(self, record_id: str, from_status: str, to_status: str) -> bool:
        with sqlite_tx(self._conn, self._lock):
            cursor = self._conn.execute(
                "UPDATE autonomy_actions SET status = ? WHERE id = ? AND status = ?",
                (to_status, record_id, from_status),
            )
            return cursor.rowcount == 1

    def claim_for_apply(
        self, record_id: str, *, now: float | None = None, allow_reclaim: bool = False
    ) -> None:
        """``pending -> applying`` (or stale/split-brain ``applying -> applying``), atomico."""
        ts = time.time() if now is None else now
        with sqlite_tx(self._conn, self._lock):
            rec = self.get(record_id)
            if rec is None:
                raise KeyError(f"no autonomy record with id {record_id!r}")
            stamped_payload = _payload_json({**(rec.payload or {}), "applying_at": ts})
            cur = self._conn.execute(
                "UPDATE autonomy_actions SET status = ?, payload = ? WHERE id = ? AND status = ?",
                (STATUS_APPLYING, stamped_payload, record_id, STATUS_PENDING),
            )
            if cur.rowcount == 1:
                return
            if allow_reclaim and rec.status == STATUS_APPLYING:
                prev_payload = _payload_json(rec.payload)
                cur2 = self._conn.execute(
                    "UPDATE autonomy_actions SET payload = ? WHERE id = ? AND status = ? AND payload IS ?",
                    (stamped_payload, record_id, STATUS_APPLYING, prev_payload),
                )
                if cur2.rowcount == 1:
                    return
        raise ValueError(f"autonomy record {record_id!r} no esta pendiente: otra persona lo resolvio")

    def release_claim(self, record_id: str) -> None:
        """``applying -> pending``: la escritura fallo antes de tocar el sistema."""
        with sqlite_tx(self._conn, self._lock):
            rec = self.get(record_id)
            cleaned = {k: v for k, v in ((rec.payload if rec else None) or {}).items() if k != "applying_at"}
            self._conn.execute(
                "UPDATE autonomy_actions SET status = ?, payload = ? WHERE id = ? AND status = ?",
                (STATUS_PENDING, _payload_json(cleaned) if cleaned else None, record_id, STATUS_APPLYING),
            )

    def resolve(
        self,
        record_id: str,
        status: str,
        resolved_by: str,
        *,
        payload: Mapping[str, Any] | None,
        now: datetime,
        expected: str = STATUS_PENDING,
    ) -> AutonomyRecord:
        if status not in (STATUS_APPLIED, STATUS_REJECTED):
            raise ValueError(f"resolve() cierra como applied o rejected, no como {status!r}")
        with sqlite_tx(self._conn, self._lock):
            cursor = self._conn.execute(
                "UPDATE autonomy_actions SET status = ?, acknowledged_by = ?, acknowledged_at = ?, payload = ?"
                " WHERE id = ? AND status = ?",
                (status, resolved_by, _ensure_utc(now).isoformat(), _payload_json(payload), record_id, expected),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"autonomy record {record_id!r} no esta pendiente: ya se resolvio")
            updated = self.get(record_id)
            assert updated is not None
            return updated

    def _record_review_decision_locked(
        self,
        *,
        route_key: str,
        record_id: str,
        principal_id: str,
        decision: str,
        waited_seconds: float,
        min_review_seconds: float,
        now_dt: datetime,
    ) -> str | None:
        self._conn.execute(
            "INSERT INTO review_telemetry"
            " (route_key, record_id, principal_id, decision, waited_seconds, min_review_seconds, ts_epoch, ts_utc)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                route_key,
                record_id,
                principal_id,
                decision,
                float(waited_seconds),
                float(min_review_seconds),
                now_dt.timestamp(),
                now_dt.isoformat(),
            ),
        )
        if decision == "APPROVED" and min_review_seconds > 0:
            return self._check_rubber_stamp_locked(route_key, now_dt)
        return None

    def _check_rubber_stamp_locked(self, route_key: str, now_dt: datetime) -> str | None:
        rows = self._conn.execute(
            "SELECT id, waited_seconds, min_review_seconds, ts_epoch FROM review_telemetry"
            " WHERE route_key = ? AND decision = 'APPROVED' AND min_review_seconds > 0"
            " ORDER BY id DESC LIMIT ?",
            (route_key, VELOCITY_WINDOW),
        ).fetchall()
        if len(rows) < VELOCITY_WINDOW:
            return None
        oldest_id, oldest_epoch = int(rows[-1][0]), float(rows[-1][3])
        waits = [float(r[1]) for r in rows]
        ratios = [float(r[1]) / float(r[2]) for r in rows]
        rule: str | None = None
        if sum(1 for ratio in ratios if ratio <= RUSHED_FACTOR) >= RUSHED_MIN_COUNT:
            rule = "RUSHED_18_OF_20"
        else:
            vetoes = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM review_telemetry WHERE route_key = ? AND decision = 'REJECTED' AND id > ?",
                    (route_key, oldest_id),
                ).fetchone()[0]
            )
            steady = statistics.pstdev(waits) <= CADENCE_MAX_STDEV_SECONDS
            quick = statistics.median(ratios) <= CADENCE_MEDIAN_FACTOR
            if steady and quick and vetoes / (vetoes + VELOCITY_WINDOW) < CADENCE_MAX_REJECT_RATE:
                rule = "MECHANICAL_CADENCE"
        if rule is None:
            return None
        existing = self._conn.execute(
            "SELECT 1 FROM rubber_stamp_alerts WHERE route_key = ? AND ts_epoch >= ? LIMIT 1",
            (route_key, oldest_epoch),
        ).fetchone()
        if existing is not None:
            return None
        ts_epoch = now_dt.timestamp()
        ts_iso = now_dt.isoformat()
        self._conn.execute(
            "INSERT INTO rubber_stamp_alerts (route_key, rule, ts_epoch, ts_utc) VALUES (?, ?, ?, ?)",
            (route_key, rule, ts_epoch, ts_iso),
        )
        self._conn.execute(
            "INSERT INTO promotion_gates (route_key, frozen, reason, updated_at_epoch, updated_at_utc)"
            " VALUES (?, 1, ?, ?, ?)"
            " ON CONFLICT(route_key) DO UPDATE SET"
            " frozen = 1, reason = excluded.reason,"
            " updated_at_epoch = excluded.updated_at_epoch, updated_at_utc = excluded.updated_at_utc",
            (route_key, f"RUBBER_STAMP_SUSPECTED:{rule}", ts_epoch, ts_iso),
        )
        return rule

    def record_review_decision(
        self,
        route_key: str,
        *,
        record_id: str,
        principal_id: str,
        decision: str,
        waited_seconds: float,
        min_review_seconds: float,
        now: datetime | None = None,
    ) -> str | None:
        now_dt = _ensure_utc(now) if now is not None else datetime.now(timezone.utc)
        with sqlite_tx(self._conn, self._lock):
            return self._record_review_decision_locked(
                route_key=route_key,
                record_id=record_id,
                principal_id=principal_id,
                decision=decision,
                waited_seconds=waited_seconds,
                min_review_seconds=min_review_seconds,
                now_dt=now_dt,
            )

    def resolve_with_review(
        self,
        record_id: str,
        status: str,
        resolved_by: str,
        *,
        payload: Mapping[str, Any] | None,
        now: datetime,
        expected: str = STATUS_PENDING,
        route_key: str,
        waited_seconds: float,
        min_review_seconds: float,
    ) -> AutonomyRecord:
        if status not in (STATUS_APPLIED, STATUS_REJECTED):
            raise ValueError(f"resolve() cierra como applied o rejected, no como {status!r}")
        now_dt = _ensure_utc(now)
        decision = "APPROVED" if status == STATUS_APPLIED else "REJECTED"
        with sqlite_tx(self._conn, self._lock):
            cursor = self._conn.execute(
                "UPDATE autonomy_actions SET status = ?, acknowledged_by = ?, acknowledged_at = ?, payload = ?"
                " WHERE id = ? AND status = ?",
                (status, resolved_by, now_dt.isoformat(), _payload_json(payload), record_id, expected),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"autonomy record {record_id!r} no esta pendiente: ya se resolvio")
            self._record_review_decision_locked(
                route_key=route_key,
                record_id=record_id,
                principal_id=resolved_by,
                decision=decision,
                waited_seconds=waited_seconds,
                min_review_seconds=min_review_seconds,
                now_dt=now_dt,
            )
            updated = self.get(record_id)
            assert updated is not None
            return updated

    def review_health(
        self,
        route_keys: str | Iterable[str],
        *,
        now: datetime | None = None,
        alert_window_seconds: float = RUBBER_STAMP_COOLDOWN_SECONDS,
    ) -> ReviewHealthSummary:
        keys = _normalize_route_keys(route_keys)
        if not keys:
            return ReviewHealthSummary(
                route_key="",
                reviewed_count=0,
                approved_count=0,
                rejected_count=0,
                recent_alerts=0,
                promotion_frozen=False,
            )
        now_dt = _ensure_utc(now) if now is not None else datetime.now(timezone.utc)
        cutoff = now_dt.timestamp() - float(alert_window_seconds)
        placeholders = ", ".join("?" for _ in keys)
        with self._lock:
            tel_rows = self._conn.execute(
                f"SELECT decision, COUNT(*) FROM review_telemetry WHERE route_key IN ({placeholders}) GROUP BY decision",
                keys,
            ).fetchall()
            counts = {str(r[0]): int(r[1]) for r in tel_rows}
            alert_rows = self._conn.execute(
                f"SELECT route_key, rule, ts_epoch, ts_utc FROM rubber_stamp_alerts"
                f" WHERE route_key IN ({placeholders}) AND ts_epoch >= ? ORDER BY id ASC",
                (*keys, cutoff),
            ).fetchall()
            frozen_row = self._conn.execute(
                f"SELECT 1 FROM promotion_gates WHERE route_key IN ({placeholders}) AND frozen = 1 LIMIT 1",
                keys,
            ).fetchone()
        approved_count = counts.get("APPROVED", 0)
        rejected_count = counts.get("REJECTED", 0)
        alerts = tuple(
            {"route_key": r[0], "rule": r[1], "ts_epoch": float(r[2]), "ts_utc": r[3]}
            for r in alert_rows
        )
        return ReviewHealthSummary(
            route_key=keys[0],
            reviewed_count=approved_count + rejected_count,
            approved_count=approved_count,
            rejected_count=rejected_count,
            recent_alerts=len(alerts),
            promotion_frozen=frozen_row is not None or bool(alerts),
            alerts=alerts,
        )

    def rubber_stamp_alerts(self, route_key: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if route_key is None:
                rows = self._conn.execute(
                    "SELECT route_key, rule, ts_epoch, ts_utc FROM rubber_stamp_alerts ORDER BY id ASC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT route_key, rule, ts_epoch, ts_utc FROM rubber_stamp_alerts"
                    " WHERE route_key = ? ORDER BY id ASC",
                    (route_key,),
                ).fetchall()
        return [
            {"route_key": r[0], "rule": r[1], "ts_epoch": float(r[2]), "ts_utc": r[3]}
            for r in rows
        ]

    def is_promotion_frozen(self, route_keys: str | Iterable[str]) -> bool:
        keys = _normalize_route_keys(route_keys)
        if not keys:
            return False
        placeholders = ", ".join("?" for _ in keys)
        with self._lock:
            row = self._conn.execute(
                f"SELECT 1 FROM promotion_gates WHERE route_key IN ({placeholders}) AND frozen = 1 LIMIT 1",
                keys,
            ).fetchone()
        return row is not None

    def thaw_promotion(
        self,
        route_key: str,
        *,
        thawed_by: str,
        reason: str,
        now: datetime | None = None,
    ) -> None:
        if not thawed_by.strip() or not reason.strip():
            raise ValueError("thaw_promotion requires thawed_by and reason")
        now_dt = _ensure_utc(now) if now is not None else datetime.now(timezone.utc)
        cutoff = now_dt.timestamp() - RUBBER_STAMP_COOLDOWN_SECONDS
        with sqlite_tx(self._conn, self._lock):
            recent = self._conn.execute(
                "SELECT 1 FROM rubber_stamp_alerts WHERE route_key = ? AND ts_epoch >= ? LIMIT 1",
                (route_key, cutoff),
            ).fetchone()
            if recent is not None:
                raise ValueError(
                    f"cannot thaw promotion for {route_key!r}: rubber-stamp alert within the last 24h"
                )
            self._conn.execute(
                "INSERT INTO promotion_gates (route_key, frozen, reason, updated_at_epoch, updated_at_utc)"
                " VALUES (?, 0, ?, ?, ?)"
                " ON CONFLICT(route_key) DO UPDATE SET"
                " frozen = 0, reason = excluded.reason,"
                " updated_at_epoch = excluded.updated_at_epoch, updated_at_utc = excluded.updated_at_utc",
                (route_key, f"THAWED:{thawed_by}:{reason}", now_dt.timestamp(), now_dt.isoformat()),
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def record_writeback_changes(self, changeset: writeback.Changeset, *, applied_at: float) -> None:
        """Persiste los deltas por celda aplicados para controlar deriva acumulada tras reinicios."""
        rows = [
            (
                changeset.idempotency_key,
                c.entity_id,
                c.field,
                json.dumps(None if c.before is writeback.ABSENT else c.before, allow_nan=False),
                json.dumps(None if c.after is writeback.ABSENT else c.after, allow_nan=False),
                float(applied_at),
            )
            for c in changeset.changes
        ]
        with sqlite_tx(self._conn, self._lock):
            self._conn.executemany(
                "INSERT OR REPLACE INTO writeback_drift_history"
                " (idempotency_key, entity_id, field, before_json, after_json, applied_at, rolled_back_at)"
                " VALUES (?, ?, ?, ?, ?, ?, NULL)",
                rows,
            )

    def mark_writeback_rolled_back(
        self, idempotency_key: str, *, rolled_back_at: float | None = None
    ) -> None:
        """Marca un changeset deshecho para excluirlo de la ventana activa de deriva."""
        ts = time.time() if rolled_back_at is None else float(rolled_back_at)
        with sqlite_tx(self._conn, self._lock):
            self._conn.execute(
                "UPDATE writeback_drift_history SET rolled_back_at = ? WHERE idempotency_key = ?",
                (ts, idempotency_key),
            )

    def active_writeback_history(
        self, *, since: float | None = None, until: float | None = None
    ) -> tuple[edge_policy.AppliedChangeRecord, ...]:
        """Historial activo (no deshecho) de cambios aplicados."""
        clauses = ["rolled_back_at IS NULL"]
        params: list[object] = []
        if since is not None:
            clauses.append("applied_at >= ?")
            params.append(float(since))
        if until is not None:
            clauses.append("applied_at <= ?")
            params.append(float(until))
        with self._lock:
            rows = self._conn.execute(
                "SELECT idempotency_key, entity_id, field, before_json, after_json, applied_at"
                f" FROM writeback_drift_history WHERE {' AND '.join(clauses)}"
                " ORDER BY applied_at ASC, rowid ASC",
                params,
            ).fetchall()
        return tuple(
            edge_policy.AppliedChangeRecord(
                idempotency_key=str(k),
                entity_id=str(e),
                field=str(f),
                before=json.loads(bj),
                after=json.loads(aj),
                applied_at=float(ts),
            )
            for k, e, f, bj, aj, ts in rows
        )


def acknowledge_pending(
    ledger: AutonomyLedger, record_id: str, approved_by: str, *, now: datetime | None = None
) -> GuidedOutcome:
    """The T2 "one-click approval" completion step.

    This is the accept/approve function PR-7's ``POST /api/approvals/{id}``
    wires to an HTTP endpoint -- everything below this call (auth, request
    parsing, the actual route) is that PR's job; this function is the whole
    of what it needs to call. Raises whatever ``AutonomyLedger.acknowledge``
    raises (``KeyError``/``ValueError``) for an unknown or already-resolved id.
    """
    record = ledger.acknowledge(record_id, approved_by, now=now)
    return as_executed(f"Acknowledged by {approved_by}: {record.summary}")


def enforce_analysis_tier(
    routed: RoutedResult,
    event: Event,
    *,
    ledger: AutonomyLedger | None = None,
) -> GuidedOutcome:
    """Gate an analysis-only ``RoutedResult`` by its route's autonomy tier.

    Reads the tier off ``routed.route.autonomy_tier`` (not a separate
    parameter -- the ``Route`` a caller already resolved is the single
    source of truth for it, matching ``config/event_routing.yaml``'s "ruteo
    como dato" convention). ``ledger`` defaults to a fresh
    ``AutonomyLedger()`` at ``DEFAULT_PATH`` when omitted -- unlike
    ``EventLedger``'s optional dedup ledger (``ledger=None`` there means "no
    persistence"), auditing here is not optional, so ``None`` still gets a
    real ledger, not a no-op.

    A non-``STATUS_OK`` result (``needs_data``/``qa_failed``/``error``/...)
    is returned as ``routed.result.guided`` unchanged and writes NO ledger
    record -- the plan's QA veto (rule 2) already means nothing was
    delivered, so there is nothing for a tier to gate.
    """
    result = routed.result
    route = routed.route
    tier = route.autonomy_tier
    if tier not in VALID_AUTONOMY_TIERS:
        raise ValueError(f"unknown autonomy tier {tier!r} (must be one of {VALID_AUTONOMY_TIERS})")

    if result.status != STATUS_OK:
        assert result.guided is not None
        return result.guided

    ledger = ledger if ledger is not None else AutonomyLedger()
    sku_part = f" ({event.sku})" if event.sku else ""
    context = f"{event.type}{sku_part}: {route.tool} -- {result.summary}"

    if tier == TIER_T1:
        ledger.record(
            tier=TIER_T1, status=STATUS_AUTO_EXECUTED, event_type=event.type, event_id=event.id,
            sku=event.sku, tool=route.tool, summary=context,
        )
        assert result.guided is not None
        return result.guided

    if tier == TIER_T2:
        record = ledger.record(
            tier=TIER_T2, status=STATUS_PENDING, event_type=event.type, event_id=event.id,
            sku=event.sku, tool=route.tool, summary=context,
        )
        deliverable_list = ", ".join(result.deliverables.values()) or "(no files -- see result.summary)"
        expires_iso = record.expires_at.isoformat() if record.expires_at else None
        packet = HandoffPacket(
            title=f"Acknowledge: {route.tool} result for {event.sku or event.type}",
            steps=[
                f"Review the deliverable(s): {deliverable_list}",
                f"Call scm_agent.autonomy.acknowledge_pending(ledger, {record.id!r}, approved_by) "
                "to complete it (PR-7 wires this to POST /api/approvals/{id}).",
                f"Do so before the approval window closes at {expires_iso} -- after that it lapses "
                "and must be re-triggered.",
            ],
            data={
                "pending_id": record.id, "event_type": event.type, "sku": event.sku,
                "tool": route.tool, "expires_at": expires_iso,
            },
            risk_if_skipped=f"{context} stays unacted on until a human acknowledges it "
            f"(the one-click window closes at {expires_iso})",
        )
        return as_handoff(f"T2: {context} -- awaiting one-click acknowledgment.", [packet])

    # TIER_T3: full escalation, using the real nosilo_core/escalation.py machinery --
    # never a hand-rolled ESCALATED outcome, and never auto-notified as done
    # (handle_event_tiered() suppresses notify() for T3 same as T2).
    ledger.record(
        tier=TIER_T3, status=STATUS_ESCALATED, event_type=event.type, event_id=event.id,
        sku=event.sku, tool=route.tool, summary=context,
    )
    return escalate(
        f"T3: {context}",
        escalation.OPERATIONAL,
        f"{context} is routed T3 -- full escalation required, no autonomous action or notification.",
        recommendation=result.summary,
    )


def enforce_writeback_tier(
    store: writeback.InMemoryStore,
    changeset: writeback.Changeset,
    tier: str,
    *,
    approval: writeback.Approval | None = None,
    now: float | None = None,
    ledger: AutonomyLedger | None = None,
    policy: edge_policy.EdgePolicy | None = None,
    exposure: float | None = None,
    evidence: Mapping[str, Any] | None = None,
    ttl_seconds: float | None = None,
) -> GuidedOutcome:
    """Gate an already-staged ``writeback.Changeset`` by autonomy tier.

    **Cola y politica de borde (capa habilitante, ``specs/001-capa-habilitante``).**
    Con ``ledger``, lo que no se aplica solo deja de terminar en un HANDOFF que
    nadie guarda: queda ``STATUS_PENDING`` con el changeset serializado, los
    motivos por los que espera firma, la exposicion, la evidencia y el tiempo
    minimo de inspeccion, y se resuelve con :func:`open_pending_writeback` +
    :func:`approve_pending_writeback`, o se veta con :func:`reject_pending`. Con
    ``policy``, un T1 reversible solo se aplica si
    ``nosilo_core.edge_policy.evaluate`` lo deja pasar directo (``exposure`` la
    informa quien propone: el nucleo no sabe de costos), y el audit cita la carta
    y la banda en vez de ``"auto"``. Sin ``ledger`` ni ``policy`` todo lo de abajo
    sigue igual.

    For the few tools whose report carries a real system-of-record write
    (``jobs/excel_replenishment_job.py``'s ``ExcelReplenishmentReport.changeset``,
    ``jobs/odoo_job.py``'s equivalent) instead of only a ``JobResult`` --
    ``enforce_analysis_tier`` above never sees this, because ``JobResult``
    itself carries no ``Changeset`` field.

    T3 escalates outright, before any apply is attempted. Staging itself
    (``writeback.stage()``) is a pure, side-effect-free dry-run computation
    with no write to the real system of record, so "escalate before even
    staging" (plan S5) and "escalate instead of applying an already-staged
    changeset" are behaviorally identical here: either way nothing is ever
    written until a human signs off.

    T2 stages only -- returns a HANDOFF naming the exact ``approve()`` +
    ``apply()`` call a human (or PR-7's endpoint) must make. This function
    never calls either for T2.

    T1 auto-applies (``writeback.apply(..., auto_apply_reversible=True)``)
    ONLY when ``changeset.risk_tier == writeback.TIER_REVERSIBLE``. Any other
    tier (irreversible, or the degenerate read tier) is downgraded to the
    SAME human-approval HANDOFF as T2. This is the safety invariant PR-6
    exists to enforce, and it is deliberately checked HERE, before ``apply()``
    is ever called, rather than relying solely on ``writeback.apply()`` to
    refuse: ``writeback.requires_approval()`` already hard-codes "irreversible
    always needs a human" independently of ``auto_apply_reversible`` (see
    ``nosilo_core/writeback.py``), so this check does not weaken or bypass that rule
    -- it is a second, independent layer in front of the same invariant. Even
    if this check were ever accidentally removed, ``apply()`` would still
    raise ``WritebackRefused`` instead of silently writing an irreversible
    change with ``approval=None``.
    """
    if tier not in VALID_AUTONOMY_TIERS:
        raise ValueError(f"unknown autonomy tier {tier!r} (must be one of {VALID_AUTONOMY_TIERS})")

    if tier == TIER_T3:
        return escalate(
            f"Writeback changeset for {changeset.target} routed T3.",
            escalation.OPERATIONAL,
            f"{changeset.summary()} requires full escalation before any write is attempted.",
        )

    effective_now = time.time() if now is None else float(now)
    effective_policy = _apply_domain_bounds(policy) if policy is not None else None
    history: tuple[edge_policy.AppliedChangeRecord, ...] = ()
    if effective_policy is not None and ledger is not None:
        raw_history = ledger.active_writeback_history()
        if hasattr(store, "status_snapshot"):
            history = tuple(
                rec
                for rec in raw_history
                if store.status_snapshot(rec.idempotency_key).state != writeback.STATE_ROLLED_BACK
            )
        else:
            history = raw_history
    verdict = (
        edge_policy.evaluate(changeset, effective_policy, exposure=exposure, history=history, now=effective_now)
        if effective_policy is not None
        else None
    )
    # La banda se mide contra el ``before`` de la propuesta: si el sistema ya no dice eso,
    # un ``before`` viejo dejaria pasar cualquier salto. Se compara con lo que el sistema
    # dice AHORA, justo antes de escribir -- salvo que sea el reintento de algo que ya se
    # aplico, que se reconoce porque la clave figura aplicada y el sistema muestra el cambio.
    extra = _retry_or_drift_reasons(store, changeset)

    # TIER_T1: irreversible (or non-reversible) changesets never auto-apply --
    # see the docstring above for why this is safe even in isolation. With a
    # policy, a reversible one also has to fall inside its band; with a ledger
    # (the queue mode) and no policy, nothing passes without a signed charter.
    direct = (
        tier == TIER_T1
        and changeset.risk_tier == writeback.TIER_REVERSIBLE
        and not extra
        and (verdict.straight_through if verdict is not None else ledger is None)
    )
    if direct:
        authority = verdict.authority if verdict is not None else None
        auto_payload = {"kind": WRITEBACK_EVENT_TYPE, "authority": authority or "auto", "exposure": exposure}
        if ledger is not None:
            _payload_json(auto_payload)  # si no se puede auditar, que falle ANTES de escribir
        result = writeback.apply(
            store, changeset, approval=approval, now=now, auto_apply_reversible=True, authorized_by=authority
        )
        missing = _not_reflected(store, changeset) if result.idempotent_skip else []
        if not missing:
            if ledger is not None and result.applied:
                ledger.record(
                    tier=TIER_T1, status=STATUS_AUTO_EXECUTED, event_type=WRITEBACK_EVENT_TYPE,
                    event_id=changeset.idempotency_key, tool=changeset.target, summary=changeset.summary(),
                    now=_moment(now), payload=auto_payload,
                )
                ledger.record_writeback_changes(changeset, applied_at=effective_now)
            verb = "Already applied (idempotent skip)" if result.idempotent_skip else "Auto-applied"
            cited = f" -- {authority}" if authority else ""
            return as_executed(f"{verb} writeback to {changeset.target} ({changeset.summary()}){cited}.")
        extra = [_phantom_reason(changeset, missing)]

    reasons = _queue_reasons(tier, changeset, verdict) + extra
    if ledger is None:
        steps = [
            f"Review: {changeset.summary()}",
            "nosilo_core.writeback.approve(changeset, approved_by) then "
            "nosilo_core.writeback.apply(store, changeset, approval=approval) to commit.",
        ]
        if verdict is not None or extra:
            steps.append("Por que espera firma: " + "; ".join(reasons))
        return as_handoff(
            f"Changeset staged for {changeset.target} -- awaiting explicit approval.",
            [HandoffPacket(
                title=f"Approve writeback: {changeset.target}",
                steps=steps,
                data={"idempotency_key": changeset.idempotency_key, "risk_tier": changeset.risk_tier},
                risk_if_skipped=f"staged change to {changeset.target} never lands",
            )],
        )
    return _queue_writeback(
        ledger, changeset, tier, reasons, verdict, now=now, exposure=exposure, evidence=evidence,
        signers=sorted(policy.charter.signers) if policy is not None else [],
        ttl_seconds=ttl_seconds,
    )


def _moment(now: float | None) -> datetime:
    """El reloj de ``nosilo_core.writeback`` (segundos epoch) como el de este ledger (UTC)."""
    return datetime.fromtimestamp(now, tz=timezone.utc) if now is not None else datetime.now(timezone.utc)


def _drift_reasons(store: writeback.InMemoryStore, changeset: writeback.Changeset) -> list[str]:
    """Si el sistema ya no muestra el ``before`` de la propuesta, por que (vacio = no cambio nada)."""
    drifted = []
    for c in changeset.changes:
        live = store.read(c.entity_id).get(c.field)
        expected = None if c.before is writeback.ABSENT else c.before
        if live != expected:
            drifted.append(f"{c.entity_id}.{c.field}: el sistema dice {live!r}")
    return [f"el dato cambio desde la propuesta ({'; '.join(drifted)}): hay que volver a proponerlo"] if drifted else []


def _retry_or_drift_reasons(store: writeback.InMemoryStore, changeset: writeback.Changeset) -> list[str]:
    if changeset.idempotency_key in store.applied_keys():
        missing = _not_reflected(store, changeset)
        return [_phantom_reason(changeset, missing)] if missing else []
    return _drift_reasons(store, changeset)


def _not_reflected(store: writeback.InMemoryStore, changeset: writeback.Changeset) -> list[str]:
    """Los datos donde el sistema no muestra el ``after``: lo que delata un "ya aplicado" fantasma."""
    return [f"{c.entity_id}.{c.field}" for c in changeset.changes if store.read(c.entity_id).get(c.field) != c.after]


def _phantom_reason(changeset: writeback.Changeset, missing: list[str]) -> str:
    return (
        f"la clave {changeset.idempotency_key} ya figura aplicada pero el sistema no muestra el cambio "
        f"({', '.join(missing)}): hay que volver a proponerlo con otra clave"
    )


def _queue_reasons(
    tier: str, changeset: writeback.Changeset, verdict: edge_policy.Verdict | None
) -> list[str]:
    """Por que una escritura espera firma, en el orden en que se lo muestra a quien revisa."""
    reasons = ["ruta T2: toda escritura pasa por firma"] if tier == TIER_T2 else []
    if verdict is not None:
        reasons.extend(verdict.breaches)
        return reasons
    if changeset.risk_tier != writeback.TIER_REVERSIBLE:
        reasons.append(f"riesgo {changeset.risk_tier}: siempre firma humana")
    reasons.append("sin politica de borde: nada pasa directo sin una carta firmada")
    return reasons


def _queue_writeback(
    ledger: AutonomyLedger,
    changeset: writeback.Changeset,
    tier: str,
    reasons: list[str],
    verdict: edge_policy.Verdict | None,
    *,
    now: float | None,
    exposure: float | None,
    evidence: Mapping[str, Any] | None,
    signers: list[str],
    ttl_seconds: float | None = None,
) -> GuidedOutcome:
    if ttl_seconds is not None:
        effective_ttl = ttl_for_risk_tier(changeset.risk_tier, ttl_seconds=ttl_seconds)
    elif writeback.approval_scheme() == writeback.SCHEME_ED25519:
        effective_ttl = DEFAULT_TTL_SECONDS
    else:
        effective_ttl = ttl_for_risk_tier(changeset.risk_tier)
    # Serializar ANTES de escribir nada: un valor que no vuelve igual de JSON se
    # rechaza aca, no cuando alguien ya lo reviso y quiere firmarlo.
    changeset_doc = writeback.changeset_to_dict(changeset)
    # Proponer dos veces lo mismo (misma clave) no abre dos pendientes.
    existing = ledger.find_pending(WRITEBACK_EVENT_TYPE, changeset.idempotency_key, now=_moment(now))
    if existing is not None:
        return _pending_handoff(existing, changeset)
    min_review = verdict.min_review_seconds if verdict is not None else 0.0
    if min_review >= effective_ttl:
        reasons = [*reasons, f"el tiempo minimo de inspeccion ({min_review:g} s) no cabe en la ventana de "
                             f"firma ({effective_ttl:g} s): nadie podra firmarlo antes de que venza"]
    payload = {
        "kind": WRITEBACK_EVENT_TYPE,
        "route_tier": tier,
        "changeset": changeset_doc,
        "reasons": reasons,
        "min_review_seconds": min_review,
        "allowed_signers": signers,
        "exposure": exposure,
        "evidence": dict(evidence or {}),
    }
    record = ledger.record(
        tier=TIER_T2, status=STATUS_PENDING, event_type=WRITEBACK_EVENT_TYPE,
        event_id=changeset.idempotency_key, tool=changeset.target, summary=changeset.summary(),
        now=_moment(now), ttl_seconds=effective_ttl, payload=payload,
    )
    return _pending_handoff(record, changeset)


def _pending_handoff(record: AutonomyRecord, changeset: writeback.Changeset) -> GuidedOutcome:
    payload = record.payload or {}
    expires_iso = record.expires_at.isoformat() if record.expires_at else None
    return as_handoff(
        f"Changeset staged for {changeset.target} -- awaiting a named signature (pending {record.id}).",
        [HandoffPacket(
            title=f"Firmar escritura: {changeset.target}",
            steps=[
                f"Revisar: {changeset.summary()}",
                "Por que espera firma: " + "; ".join(payload.get("reasons") or []),
                f"Abrirlo (POST /api/approvals/{record.id}/open), revisarlo al menos "
                f"{float(payload.get('min_review_seconds') or 0.0):g} s y firmarlo "
                f"(POST /api/approvals/{record.id}) o vetarlo (POST /api/approvals/{record.id}/reject).",
                f"Antes de {expires_iso}: despues vence y hay que volver a proponerlo.",
            ],
            data={
                "pending_id": record.id, "idempotency_key": changeset.idempotency_key,
                "risk_tier": changeset.risk_tier, "expires_at": expires_iso,
            },
            risk_if_skipped=f"el cambio a {changeset.target} no se aplica",
        )],
    )


def _pending_writeback(ledger: AutonomyLedger, record_id: str, moment: datetime) -> AutonomyRecord:
    record = ledger.get(record_id)
    if record is None:
        raise KeyError(f"no autonomy record with id {record_id!r}")
    if record.status != STATUS_PENDING:
        raise ValueError(f"autonomy record {record_id!r} no esta pendiente (status={record.status!r})")
    if not record.is_writeback:
        raise ValueError(f"autonomy record {record_id!r} no es una escritura: se acusa recibo con acknowledge_pending")
    if record.is_expired(moment):
        assert record.expires_at is not None
        raise ValueError(
            f"autonomy record {record_id!r} vencio el {record.expires_at.isoformat()}: hay que volver a proponerlo"
        )
    return record


def open_pending_writeback(
    ledger: AutonomyLedger, record_id: str, opened_by: str, *, now: float | None = None
) -> AutonomyRecord:
    """Open a queued writeback for human review under ``CONCURRENT_REVIEW_LIMIT`` (1 at a time)."""
    now = time.time() if now is None else now
    moment = _moment(now)
    if not str(opened_by).strip():
        raise ValueError("abrir un pendiente exige el nombre de quien lo revisa")
    with sqlite_tx(ledger._conn, ledger._lock):
        record = _pending_writeback(ledger, record_id, moment)
        others = ledger._conn.execute(
            f"SELECT {ledger._SELECT_COLUMNS} FROM autonomy_actions WHERE status = ? AND id != ?",
            (STATUS_PENDING, record_id),
        ).fetchall()
        open_count = 0
        for row in others:
            other = _row_to_record(row)
            if other.is_writeback and not other.is_expired(moment):
                if (other.payload or {}).get("opened_by") == opened_by:
                    open_count += 1
        if open_count >= CONCURRENT_REVIEW_LIMIT:
            raise ValueError(
                f"{opened_by} ya tiene {open_count} revision abierta (max={CONCURRENT_REVIEW_LIMIT}): "
                "cierre o resuelva el pendiente actual antes de abrir otro"
            )
        new_payload = {**(record.payload or {}), "opened_by": opened_by, "opened_at": now}
        cursor = ledger._conn.execute(
            "UPDATE autonomy_actions SET payload = ? WHERE id = ? AND status = ?",
            (_payload_json(new_payload), record_id, STATUS_PENDING),
        )
        if cursor.rowcount != 1:
            raise ValueError(f"autonomy record {record_id!r} no esta pendiente")
        updated = ledger.get(record_id)
        assert updated is not None
        return updated


def close_pending_writeback(
    ledger: AutonomyLedger, record_id: str, *, closed_by: str
) -> AutonomyRecord:
    """Release an open review hold without signing or rejecting."""
    with sqlite_tx(ledger._conn, ledger._lock):
        record = ledger.get(record_id)
        if record is None:
            raise KeyError(f"no autonomy record with id {record_id!r}")
        if record.status != STATUS_PENDING:
            raise ValueError(f"autonomy record {record_id!r} no esta pendiente")
        payload = dict(record.payload or {})
        if payload.get("opened_by") != closed_by:
            raise ValueError(f"{closed_by} no tiene abierto este pendiente")
        payload.pop("opened_by", None)
        payload.pop("opened_at", None)
        return ledger.set_payload(record_id, payload)


def _claimable_writeback(
    ledger: AutonomyLedger,
    record_id: str,
    store: writeback.InMemoryStore,
    now: float,
    moment: datetime,
) -> tuple[AutonomyRecord, bool]:
    record = ledger.get(record_id)
    if record is None:
        raise KeyError(f"no autonomy record with id {record_id!r}")
    if not record.is_writeback:
        raise ValueError(f"autonomy record {record_id!r} no es una escritura: se acusa recibo con acknowledge_pending")
    if record.status == STATUS_APPLYING:
        already = _store_already_applied(record, store)
        stale = _is_applying_stale(record, now)
        if already:
            return record, True
        if stale and not record.is_expired(moment):
            return record, True
        if stale and record.is_expired(moment):
            ledger._transition(record_id, STATUS_APPLYING, STATUS_EXPIRED)
            raise ValueError(
                f"autonomy record {record_id!r} vencio el {record.expires_at.isoformat()}: hay que volver a proponerlo"
            )
    return _pending_writeback(ledger, record_id, moment), False


def approve_pending_writeback(
    ledger: AutonomyLedger,
    record_id: str,
    store: Any,
    *,
    signer: Principal,
    now: float | None = None,
    approval: writeback.Approval | None = None,
    route_key: str | None = None,
) -> GuidedOutcome:
    """Sign (via Ed25519 pre-signed ``approval`` or HMAC) and apply a reviewed pending writeback."""
    now = time.time() if now is None else now
    moment = _moment(now)
    record, reclaim = _claimable_writeback(ledger, record_id, store, now, moment)
    if signer.kind != PRINCIPAL_HUMAN or not signer.id.strip() or signer.id in RESERVED_SIGNER_IDS:
        raise ValueError(f"firmar una escritura exige una persona nombrada; intento firmar {signer.kind} {signer.id!r}")
    payload = record.payload or {}
    allowed = payload.get("allowed_signers") or []
    if allowed and signer.id not in allowed:
        raise ValueError(f"{signer.id} no esta entre los firmantes de la carta ({', '.join(allowed)})")
    if payload.get("opened_by") != signer.id:
        raise ValueError(f"{signer.id} no abrio este pendiente: hay que abrirlo y revisarlo antes de firmar")
    if approval is not None and approval.approved_by != signer.id:
        raise ValueError(f"approval signed by {approval.approved_by!r}, expected {signer.id!r}")
    waited = now - float(payload["opened_at"])
    needed = float(payload.get("min_review_seconds") or 0.0)
    if waited < needed:
        raise ValueError(f"tiempo minimo de inspeccion: faltan {math.ceil(needed - waited)} s")
    changeset = writeback.changeset_from_dict(payload["changeset"])

    ledger.claim_for_apply(record_id, now=now, allow_reclaim=reclaim)
    try:
        result_verb = _apply_signed(store, changeset, signer.id, now, approval=approval)
    except writeback.AmbiguousCommitError:
        # Leave STATUS_APPLYING until operator reconciles remote ERP state.
        raise
    except BaseException:
        ledger.release_claim(record_id)
        raise
    clean_payload = {k: v for k, v in payload.items() if k != "applying_at"}
    eff_route_key = str(route_key or payload.get("route_key") or record.tool or record.event_type)
    ledger.resolve_with_review(
        record_id,
        STATUS_APPLIED,
        signer.id,
        payload={**clean_payload, "audit_id": changeset.idempotency_key, "waited_seconds": waited},
        now=moment,
        expected=STATUS_APPLYING,
        route_key=eff_route_key,
        waited_seconds=waited,
        min_review_seconds=needed,
    )
    ledger.record_writeback_changes(changeset, applied_at=float(now))
    return as_executed(f"{result_verb} con la firma de {signer.id}: {changeset.summary()}")


#: Ids que nunca son una persona nombrada: el anonimo de ``webapp/principal.py`` (``ANONYMOUS_ID``)
#: y las etiquetas que el audit usa cuando no firmo nadie.
RESERVED_SIGNER_IDS = frozenset({"anonymous", "auto", "operator"})


def _apply_signed(
    store: Any,
    changeset: writeback.Changeset,
    signer_id: str,
    now: float,
    *,
    approval: writeback.Approval | None = None,
) -> str:
    """Escribe un changeset ya firmado, o confirma que ya estaba escrito. Devuelve el verbo del resumen."""
    if changeset.idempotency_key in store.applied_keys():
        missing = _not_reflected(store, changeset)
        if missing:
            raise ValueError(_phantom_reason(changeset, missing))
        return "Ya estaba aplicado (reintento)"
    drift = _drift_reasons(store, changeset)
    if drift:
        raise ValueError(drift[0])
    chosen_approval = (
        approval
        if approval is not None
        else writeback.approve(
            changeset,
            signer_id,
            now=now,
            ttl_seconds=ttl_for_risk_tier(changeset.risk_tier),
            ttl_policy=writeback.RISK_TIER_TTL_POLICY,
        )
    )
    result = writeback.apply(
        store,
        changeset,
        approval=chosen_approval,
        now=now,
        ttl_policy=writeback.RISK_TIER_TTL_POLICY,
    )
    if result.idempotent_skip:
        missing = _not_reflected(store, changeset)
        if missing:
            raise ValueError(_phantom_reason(changeset, missing))
        return "Ya estaba aplicado (reintento)"
    return "Aplicado"


def reject_pending(
    ledger: AutonomyLedger,
    record_id: str,
    *,
    rejected_by: str,
    reason: str = "",
    now: float | None = None,
    route_key: str | None = None,
) -> AutonomyRecord:
    """Veta un pendiente y registra decision de rechazo en telemetria de revision."""
    if not str(rejected_by).strip():
        raise ValueError("vetar un pendiente exige el nombre de quien lo frena")
    moment = _moment(now)
    with ledger._lock:
        record = ledger.get(record_id)
        if record is None:
            raise KeyError(f"no autonomy record with id {record_id!r}")
        if record.status == STATUS_PENDING and record.is_expired(moment):
            self_exp = record.expires_at.isoformat() if record.expires_at else ""
            ledger._transition(record_id, STATUS_PENDING, STATUS_EXPIRED)
            raise ValueError(
                f"autonomy record {record_id!r} vencio el {self_exp}: un pendiente vencido ya no se puede vetar"
            )
    with sqlite_tx(ledger._conn, ledger._lock):
        record = ledger.get(record_id)
        if record is None:
            raise KeyError(f"no autonomy record with id {record_id!r}")
        existing_payload = record.payload or {}
        payload = {**existing_payload, "veto": "calibracion", "reason": reason}
        eff_route_key = str(route_key or existing_payload.get("route_key") or record.tool or record.event_type)
        needed = float(existing_payload.get("min_review_seconds") or 0.0)
        return ledger.resolve_with_review(
            record_id,
            STATUS_REJECTED,
            rejected_by,
            payload=payload,
            now=moment,
            expected=STATUS_PENDING,
            route_key=eff_route_key,
            waited_seconds=0.0,
            min_review_seconds=needed,
        )


@dataclass(frozen=True)
class TieredResult:
    """A full monitor -> route -> tier-enforced cycle's output (PR-6, A3).

    ``routed`` is exactly what ``event_intent.handle_event`` produced.
    ``outcome`` is the tier-enforced ``GuidedOutcome`` from
    ``enforce_analysis_tier``. ``ledger`` is the ``AutonomyLedger`` the cycle
    wrote to (or read a no-op default from), so a caller can look up the
    ``AutonomyRecord`` this cycle created via ``ledger.list_pending()`` /
    ``ledger.get(...)`` without this dataclass needing its own copy.
    """

    routed: RoutedResult
    outcome: GuidedOutcome
    ledger: AutonomyLedger


def handle_event_tiered(
    event: Event,
    *,
    routes: dict[str, Route] | None = None,
    routing_path: str | Path = DEFAULT_ROUTING_PATH,
    orchestrator: Orchestrator | None = None,
    out_dir: str | Path = "deliverables/agent",
    webhook_url: str | None = None,
    ledger: AutonomyLedger | None = None,
) -> TieredResult:
    """The full A1(sense, already emitted) -> A2(decide) -> A3(execute) cycle
    for one ``Event``: resolve its route, run the real orchestrator through
    ``event_intent.handle_event`` (suppressing its automatic ``notify()`` for
    every tier except T1 -- see ``notify_on_ok`` below), then gate the result
    through ``enforce_analysis_tier``.

    This is the wiring the plan's PR-6 acceptance criterion asks for: "T1 en
    banda se auto-ejecuta y audita; fuera de banda escala a T2 con Approval
    TTL" (plan table S12) -- a monitor-to-outcome cycle that actually
    respects T1/T2/T3, not just carries the label as inert data.

    Backward compatible by construction: this is a NEW function, not a
    change to ``event_intent.handle_event``'s existing behavior for any
    caller that does not care about tiers (that function's only change is
    one new keyword-only parameter, ``notify_on_ok``, defaulting to ``True``
    -- i.e. unchanged for every existing caller that does not pass it).
    """
    routes = routes if routes is not None else load_routing(routing_path)
    route = resolve_route(event, routes)
    ledger = ledger if ledger is not None else AutonomyLedger()

    routed = _handle_event(
        event, routes=routes, orchestrator=orchestrator, out_dir=out_dir, webhook_url=webhook_url,
        # T1 is the only tier where handle_event()'s own "ran ok -> notify()"
        # behavior should fire -- T2/T3 must never be announced as done
        # before a human has acknowledged/escalated it.
        notify_on_ok=(route.autonomy_tier == TIER_T1),
    )
    outcome = enforce_analysis_tier(routed, event, ledger=ledger)
    return TieredResult(routed=routed, outcome=outcome, ledger=ledger)
