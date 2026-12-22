"""Site receiving node: the offline-safe gateway between dock devices and the server.

What it accepts
  Only events signed with the site's device key (`DOMAIN_SITE_DEVICE`), for this `site_id`, with
  no gateway metadata, and neither older nor newer than the node's own freshness ceiling. The node
  decides freshness: a device cannot widen the window or switch it off.

What it emits
  Each accepted event is chained (`seq_no`, `prev_event_hash`), sealed with the gateway key
  (`DOMAIN_SITE_GATEWAY`) and stored in a SQLite WAL outbox in the same transaction that moves the
  delivery, so a crash or a WAN outage loses nothing and a replay is refused across restarts.

Receiving state machine, per delivery
  ANNOUNCED -> GATE_ARRIVED -> WEIGHED_IN -> UNLOADING -> BLOCKED_103        yard events, in order
  in quarantine: BLOCKED_103 | BLIND_COUNTED | SCRAP_RECORDED | RETURN_124_ISSUED | DISCREPANCY_HOLD
  READY_FOR_SERVER_105                                                        out of quarantine
  Device events move a delivery inside quarantine. Only a signed `ServerDisposition` moves it to
  DISCREPANCY_HOLD or READY_FOR_SERVER_105: the node is blind to the expected quantity.
  The truck's departure is a flag, not a state: the truck leaves, the goods stay.

Quarantine
  Admission to the quarantine floor (BLOCKED_103) is classified with Little's law for the floor
  and Erlang-C for the docks (`classify_quarantine`). When the result is FLOOR_OVERFLOW or
  DOCK_COLLAPSE the delivery enters only with a supervisor's single-use `BreakGlassPayload`, and the
  admission is logged as OVERFLOW_IMPUTED against the supervisor's cost center.
  A slot is freed when the server confirms the goods left quarantine, never by the site alone.

The node keeps no stock balances: quantities live in the server's subledger. Single use of a
break-glass permit is enforced per node database, so a site runs one gateway database.
"""

from __future__ import annotations

import math
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Protocol, cast

from .crypto import DOMAIN_BREAK_GLASS, KeyPair, PublicKeyRegistry, canonical_hash
from .tx import DbTarget, closing_on_error, open_wal, sqlite_tx
from .wire import (
    DISCREPANCY_HOLD,
    READY_FOR_SERVER_105,
    BreakGlassPayload,
    ScrapPayload,
    ServerDisposition,
    SiteEventType,
    SiteToServerEnvelope,
    YardTelemetryPayload,
    ensure_utc,
    expected_payload_kind,
    parse_decimal,
)

MAX_BREAK_GLASS_TTL_SECONDS = 300.0
SCRAP_WEIGHT_TOLERANCE = Decimal("0.03")
OVERFLOW_IMPUTED = "OVERFLOW_IMPUTED"

# yard event -> (state required before, state after)
_YARD_PATH: dict[SiteEventType, tuple[str, str]] = {
    SiteEventType.GATE_ARRIVED: ("ANNOUNCED", "GATE_ARRIVED"),
    SiteEventType.WEIGHED_IN: ("GATE_ARRIVED", "WEIGHED_IN"),
    SiteEventType.UNLOADING: ("WEIGHED_IN", "UNLOADING"),
    SiteEventType.BLOCKED_103: ("UNLOADING", "BLOCKED_103"),
}
_QUARANTINE_EVENTS: dict[SiteEventType, str] = {
    SiteEventType.BLIND_COUNT: "BLIND_COUNTED",
    SiteEventType.SCRAP: "SCRAP_RECORDED",
    SiteEventType.RETURN_124: "RETURN_124_ISSUED",
}
IN_QUARANTINE_STATES = ("BLOCKED_103", "BLIND_COUNTED", "SCRAP_RECORDED", "RETURN_124_ISSUED", DISCREPANCY_HOLD)
_BEFORE_QUARANTINE_STATES = ("ANNOUNCED", "GATE_ARRIVED", "WEIGHED_IN", "UNLOADING")
_IN_QUARANTINE_SQL = ", ".join(f"'{state}'" for state in IN_QUARANTINE_STATES)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS site_identity (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    site_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id TEXT PRIMARY KEY,
    po_number TEXT NOT NULL,
    state TEXT NOT NULL,
    truck_departed INTEGER NOT NULL DEFAULT 0,
    last_event_ts TEXT
);
CREATE TABLE IF NOT EXISTS consumed_events (
    event_id TEXT PRIMARY KEY,
    delivery_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    event_ts_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS site_outbox (
    seq_no INTEGER PRIMARY KEY,
    event_id TEXT NOT NULL UNIQUE,
    delivery_id TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    event_hash TEXT NOT NULL,
    envelope_json TEXT NOT NULL,
    synced INTEGER NOT NULL DEFAULT 0,
    server_outcome TEXT,
    server_reject_code TEXT
);
CREATE TABLE IF NOT EXISTS used_break_glass_nonces (
    nonce TEXT PRIMARY KEY,
    supervisor_id TEXT NOT NULL,
    delivery_id TEXT NOT NULL,
    used_at_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS overflow_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_id TEXT NOT NULL,
    cost_center TEXT NOT NULL,
    supervisor_id TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    nonce TEXT NOT NULL,
    issued_at_utc TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL,
    signature_ed25519 TEXT NOT NULL,
    load_after INTEGER NOT NULL,
    capacity INTEGER NOT NULL,
    quarantine_state TEXT NOT NULL,
    imputation TEXT NOT NULL,
    ts_utc TEXT NOT NULL
);
"""

_OVERFLOW_COLUMNS = (
    "delivery_id",
    "cost_center",
    "supervisor_id",
    "reason_code",
    "nonce",
    "issued_at_utc",
    "expires_at_utc",
    "signature_ed25519",
    "load_after",
    "capacity",
    "quarantine_state",
    "imputation",
    "ts_utc",
)


class SiteGuardrailError(Exception):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


# -- docks and quarantine floor ------------------------------------------------------------


@dataclass(frozen=True)
class DockProfile:
    """Planning parameters of a site's docks and quarantine floor."""

    lam_per_h: float  # trucks arriving per hour
    docks: int  # docks unloading in parallel
    service_rate_per_h: float  # trucks one dock unloads per hour
    resolution_h: float  # hours a retained delivery stays in quarantine
    retention_rate: float  # share of deliveries that are retained
    max_queue_wait_h: float = 0.5  # service level: mean wait for a free dock

    def __post_init__(self) -> None:
        if self.docks < 1 or self.service_rate_per_h <= 0:
            raise ValueError("docks must be >= 1 and service_rate_per_h > 0")
        if self.lam_per_h < 0 or self.resolution_h < 0 or not 0 <= self.retention_rate <= 1:
            raise ValueError("lam_per_h and resolution_h must be >= 0 and retention_rate within [0, 1]")


@dataclass(frozen=True)
class QuarantineMetrics:
    state: str  # OPERATIONAL | FRONTIER_STRESS | FLOOR_OVERFLOW | DOCK_COLLAPSE
    rho: float
    p_wait: float
    wq_hours: float
    quarantine_load: float
    buffer_positions: int
    break_glass_required: bool


def erlang_c(lam_per_h: float, docks: int, service_rate_per_h: float) -> tuple[float, float, float]:
    """`(rho, P_W, W_q)` of an M/M/c dock queue: utilization, probability a truck waits, mean wait in hours.

        a = lam / mu                    rho = a / c
        P_W = (a^c / c!) / ((1 - rho) * sum_{k<c} a^k / k!  +  a^c / c!)
        W_q = P_W / (c * mu - lam)

    With rho >= 1 the queue never empties: P_W = 1 and W_q is infinite.
    """
    offered = lam_per_h / service_rate_per_h
    rho = offered / docks
    if rho >= 1.0:
        return rho, 1.0, math.inf
    all_busy = offered**docks / math.factorial(docks)
    some_free = sum(offered**k / math.factorial(k) for k in range(docks))
    p_wait = all_busy / ((1.0 - rho) * some_free + all_busy)
    return rho, p_wait, p_wait / (docks * service_rate_per_h - lam_per_h)


def classify_quarantine(*, profile: DockProfile, buffer_positions: int, current_occupants: int) -> QuarantineMetrics:
    """Classify docks (Erlang-C) and quarantine floor (Little's law, L = lam * retention * resolution) together."""
    rho, p_wait, wq_hours = erlang_c(profile.lam_per_h, profile.docks, profile.service_rate_per_h)
    steady_load = profile.lam_per_h * profile.retention_rate * profile.resolution_h
    if rho >= 1.0:
        state = "DOCK_COLLAPSE"
    elif current_occupants > buffer_positions or steady_load > buffer_positions:
        state = "FLOOR_OVERFLOW"
    elif wq_hours > profile.max_queue_wait_h:
        state = "FRONTIER_STRESS"
    else:
        state = "OPERATIONAL"
    return QuarantineMetrics(
        state=state,
        rho=round(rho, 4),
        p_wait=round(p_wait, 4),
        wq_hours=round(wq_hours, 4),
        quarantine_load=round(max(steady_load, float(current_occupants)), 3),
        buffer_positions=buffer_positions,
        break_glass_required=state in {"DOCK_COLLAPSE", "FLOOR_OVERFLOW"},
    )


def sign_break_glass(
    *,
    supervisor_keypair: KeyPair,
    site_id: str,
    delivery_id: str,
    cost_center: str,
    reason_code: str,
    quarantine_load_at_trigger: int,
    quarantine_capacity: int,
    issued_at_utc: datetime,
    ttl_seconds: float = MAX_BREAK_GLASS_TTL_SECONDS,
    nonce: str | None = None,
) -> BreakGlassPayload:
    """A supervisor signs a single-use permit for one delivery, at the load and capacity they see."""
    if not 0 < ttl_seconds <= MAX_BREAK_GLASS_TTL_SECONDS:
        raise SiteGuardrailError(
            "BREAK_GLASS_TTL_EXCEEDED", f"A break-glass permit lives at most {MAX_BREAK_GLASS_TTL_SECONDS:.0f} s."
        )
    issued = ensure_utc(issued_at_utc)
    unsigned = BreakGlassPayload(
        site_id=site_id,
        delivery_id=delivery_id,
        supervisor_id=supervisor_keypair.principal_id,
        cost_center=cost_center,
        reason_code=reason_code,
        nonce=nonce or secrets.token_hex(16),
        issued_at_utc=issued,
        expires_at_utc=issued + timedelta(seconds=ttl_seconds),
        quarantine_load_at_trigger=quarantine_load_at_trigger,
        quarantine_capacity=quarantine_capacity,
        supervisor_signature_ed25519="0" * 88,
    )
    signature = supervisor_keypair.sign(DOMAIN_BREAK_GLASS, unsigned.signing_body())
    return unsigned.model_copy(update={"supervisor_signature_ed25519": signature})


# -- the node ------------------------------------------------------------------------------------


class ServerLink(Protocol):
    """The server as the site node sees it."""

    def ingest_site_envelope(self, env: SiteToServerEnvelope, *, now_utc: datetime) -> list[str]: ...

    def site_disposition(self, site_id: str, seq_no: int) -> ServerDisposition: ...


class SiteEdgeNode:
    """Persistent site-side receiving controller that keeps working through a WAN outage."""

    def __init__(
        self,
        db: DbTarget,
        *,
        site_id: str,
        device_key: bytes,
        site_gateway_key: bytes,
        supervisor_keys: PublicKeyRegistry,
        catalog_unit_weight_grams: dict[str, int],
        dock_profile: DockProfile,
        quarantine_capacity: int = 10,
        max_event_age_seconds: int = 300,
    ) -> None:
        self._conn, self._owns_conn = open_wal(db, _SCHEMA)
        self.site_id = site_id
        self._device_key = device_key
        self._site_key = site_gateway_key
        self._supervisor_keys = supervisor_keys
        self._catalog_weights_g = dict(catalog_unit_weight_grams)
        self._dock_profile = dock_profile
        self.quarantine_capacity = quarantine_capacity
        self.max_event_age_seconds = max_event_age_seconds
        self.link_online: bool = True
        with closing_on_error(self):
            self._claim_database()

    def _claim_database(self) -> None:
        """A site database belongs to one site: its outbox and its spent permits are that site's evidence."""
        with sqlite_tx(self._conn):
            self._conn.execute("INSERT OR IGNORE INTO site_identity (id, site_id) VALUES (1, ?)", (self.site_id,))
            owner = self._conn.execute("SELECT site_id FROM site_identity WHERE id = 1").fetchone()[0]
        if owner != self.site_id:
            raise SiteGuardrailError("SITE_DATABASE_MISMATCH", f"This database belongs to site {owner!r}.")

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    def close(self) -> None:
        if self._owns_conn:
            self._conn.close()

    # -- reads ---------------------------------------------------------------------------------

    def quarantine_occupancy(self) -> int:
        row = self._conn.execute(
            f"SELECT COUNT(*) FROM deliveries WHERE state IN ({_IN_QUARANTINE_SQL})"  # noqa: S608  (fixed states)
        ).fetchone()
        return int(row[0])

    def quarantine_metrics(self, *, incoming: int = 0) -> QuarantineMetrics:
        """Docks and floor as they stand, or as they would stand with `incoming` more deliveries retained."""
        return classify_quarantine(
            profile=self._dock_profile,
            buffer_positions=self.quarantine_capacity,
            current_occupants=self.quarantine_occupancy() + incoming,
        )

    def get_delivery_state(self, delivery_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT delivery_id, po_number, state, truck_departed, last_event_ts FROM deliveries WHERE delivery_id = ?",
            (delivery_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "delivery_id": row[0],
            "po_number": row[1],
            "state": row[2],
            "truck_departed": bool(row[3]),
            "last_event_ts": row[4],
            "in_quarantine": row[2] in IN_QUARANTINE_STATES,
        }

    def pending_outbox(self) -> list[SiteToServerEnvelope]:
        rows = self._conn.execute(
            "SELECT envelope_json FROM site_outbox WHERE synced = 0 ORDER BY seq_no ASC"
        ).fetchall()
        return [SiteToServerEnvelope.model_validate_json(row[0]) for row in rows]

    def overflow_events(self) -> list[dict]:
        rows = self._conn.execute(
            f"SELECT {', '.join(_OVERFLOW_COLUMNS)} FROM overflow_log ORDER BY id ASC"  # noqa: S608  (fixed columns)
        ).fetchall()
        return [dict(zip(_OVERFLOW_COLUMNS, row, strict=True)) for row in rows]

    def server_rejections(self) -> list[dict]:
        """Envelopes of this site that the server recorded and rejected."""
        rows = self._conn.execute(
            "SELECT seq_no, event_id, delivery_id, server_reject_code FROM site_outbox "
            "WHERE server_outcome = 'REJECTED' ORDER BY seq_no ASC"
        ).fetchall()
        keys = ("seq_no", "event_id", "delivery_id", "reject_code")
        return [dict(zip(keys, row, strict=True)) for row in rows]

    # -- device events ----------------------------------------------------------------------------

    def ingest_event(
        self,
        envelope: SiteToServerEnvelope,
        *,
        now_utc: datetime,
        break_glass: BreakGlassPayload | None = None,
    ) -> SiteToServerEnvelope:
        """Validate one device event, move its delivery and chain the sealed envelope, in one transaction."""
        now = ensure_utc(now_utc)
        self._require_authentic_device_event(envelope, now)
        with sqlite_tx(self._conn):
            replay = self._conn.execute(
                "SELECT 1 FROM consumed_events WHERE event_id = ?", (envelope.event_id,)
            ).fetchone()
            if replay is not None:
                raise SiteGuardrailError("REPLAY_BLOCKED", f"event_id {envelope.event_id!r} already consumed.")
            delivery = self._delivery_for(envelope)
            new_state, departed = self._next_state(envelope, delivery, break_glass, now)
            return self._chain(envelope, new_state, departed)

    def _require_authentic_device_event(self, envelope: SiteToServerEnvelope, now: datetime) -> None:
        if not envelope.verify_device_hmac(self._device_key):
            raise SiteGuardrailError("HMAC_VERIFICATION_FAILED", "Not signed with this site's device key, or altered.")
        if envelope.site_id != self.site_id:
            raise SiteGuardrailError(
                "SITE_ID_MISMATCH", f"Event is for {envelope.site_id!r}; this is {self.site_id!r}."
            )
        if envelope.offline_buffered or envelope.seq_no != 0 or envelope.prev_event_hash:
            raise SiteGuardrailError(
                "FORGED_GATEWAY_METADATA", "Only the site node sets offline_buffered, seq_no and prev_event_hash."
            )
        if envelope.payload.kind != expected_payload_kind(envelope.event_type):
            raise SiteGuardrailError(
                "WRONG_PAYLOAD", f"{envelope.event_type.value} cannot carry a {envelope.payload.kind} payload."
            )
        ceiling = min(envelope.max_age_seconds, self.max_event_age_seconds)
        age_s = (now - envelope.event_ts_utc).total_seconds()
        if age_s < -ceiling:
            raise SiteGuardrailError("FUTURE_TIMESTAMP_ANOMALY", f"Event timestamp is {-age_s:.1f}s in the future.")
        if age_s > ceiling:
            raise SiteGuardrailError("STALE_EVENT_REJECTED", f"Event age {age_s:.1f}s exceeds {ceiling}s.")

    def _delivery_for(self, envelope: SiteToServerEnvelope) -> dict:
        """The delivery this event belongs to (announced on its first event), bound to one PO and one clock."""
        self._conn.execute(
            "INSERT OR IGNORE INTO deliveries (delivery_id, po_number, state) VALUES (?, ?, 'ANNOUNCED')",
            (envelope.delivery_id, envelope.po_number),
        )
        delivery = cast(dict, self.get_delivery_state(envelope.delivery_id))
        if delivery["po_number"] != envelope.po_number:
            raise SiteGuardrailError(
                "PO_BINDING_MISMATCH",
                f"Delivery {envelope.delivery_id} bound to {delivery['po_number']}, got {envelope.po_number}.",
            )
        last_ts = delivery["last_event_ts"]
        if last_ts is not None and envelope.event_ts_utc <= datetime.fromisoformat(last_ts):
            raise SiteGuardrailError(
                "TIMESTAMP_NON_MONOTONIC", f"Event ts {envelope.event_ts_utc.isoformat()} <= last {last_ts}."
            )
        return delivery

    def _next_state(
        self, envelope: SiteToServerEnvelope, delivery: dict, break_glass: BreakGlassPayload | None, now: datetime
    ) -> tuple[str, bool]:
        """`(state after, truck departed)` if this event is legal for the delivery right now."""
        event, state, departed = envelope.event_type, delivery["state"], delivery["truck_departed"]
        if break_glass is not None and event != SiteEventType.BLOCKED_103:
            raise SiteGuardrailError("BREAK_GLASS_NOT_REQUIRED", "A break-glass permit only applies to BLOCKED_103.")
        if event in _YARD_PATH:
            return self._yard_step(envelope, state, break_glass, now), departed
        if event == SiteEventType.DEPART:
            if departed:
                raise SiteGuardrailError("ALREADY_DEPARTED", "Carrier truck already departed.")
            if state in _BEFORE_QUARANTINE_STATES:
                raise SiteGuardrailError(
                    "NO_DEPARTURE_WITHOUT_103", f"Truck cannot depart before BLOCKED_103 quarantine (state={state})."
                )
            return state, True
        if state not in IN_QUARANTINE_STATES:
            raise SiteGuardrailError(
                "ILLEGAL_TRANSITION", f"{event.value} needs the delivery in quarantine, got {state}."
            )
        if event == SiteEventType.SCRAP:
            self._require_scrap_weight(cast(ScrapPayload, envelope.payload))
        return _QUARANTINE_EVENTS[event], departed

    def _yard_step(
        self, envelope: SiteToServerEnvelope, state: str, break_glass: BreakGlassPayload | None, now: datetime
    ) -> str:
        """Gate, weighbridge, unloading and blocked receipt happen in that order, each exactly once."""
        required, after = _YARD_PATH[envelope.event_type]
        if state != required:
            raise SiteGuardrailError("ILLEGAL_TRANSITION", f"Cannot transition {state} -> {after}.")
        telemetry = cast(YardTelemetryPayload, envelope.payload)
        sensors_agree = telemetry.is_transponder_active and telemetry.optical_plate_scan_match
        if envelope.event_type == SiteEventType.GATE_ARRIVED and not sensors_agree:
            raise SiteGuardrailError("DUAL_SENSOR_FAILURE", "Both RF transponder and optical plate match required.")
        if envelope.event_type == SiteEventType.BLOCKED_103:
            self._admit_to_quarantine(envelope.delivery_id, break_glass, now)
        return after

    def _require_scrap_weight(self, scrap: ScrapPayload) -> None:
        unit_g = self._catalog_weights_g.get(scrap.sku)
        if unit_g is None:
            raise SiteGuardrailError("UNKNOWN_CATALOG_SKU", f"SKU {scrap.sku!r} missing from weight catalog.")
        expected_g = Decimal(unit_g) * parse_decimal(scrap.units_decimal)
        measured_g = Decimal(scrap.scale_measured_grams)
        if abs(measured_g - expected_g) > expected_g * SCRAP_WEIGHT_TOLERANCE:
            raise SiteGuardrailError(
                "SCRAP_WEIGHT_PARITY_FAILED",
                f"Measured {measured_g}g diverges more than {SCRAP_WEIGHT_TOLERANCE:.0%} from catalog {expected_g}g.",
            )

    # -- quarantine admission and break-glass -----------------------------------------------------

    def _admit_to_quarantine(self, delivery_id: str, permit: BreakGlassPayload | None, now: datetime) -> None:
        occupancy = self.quarantine_occupancy()
        metrics = self.quarantine_metrics(incoming=1)
        if not metrics.break_glass_required:
            if permit is not None:
                raise SiteGuardrailError(
                    "BREAK_GLASS_NOT_REQUIRED", "The quarantine floor has room; no permit is used."
                )
            return
        if permit is None:
            raise SiteGuardrailError(
                "QUARANTINE_FLOOR_OVERFLOW",
                f"Quarantine is {metrics.state} ({occupancy}/{self.quarantine_capacity}); "
                "a signed break-glass is required.",
            )
        self._verify_break_glass(permit, delivery_id, occupancy, now)
        self._conn.execute(
            "INSERT INTO used_break_glass_nonces (nonce, supervisor_id, delivery_id, used_at_utc) VALUES (?, ?, ?, ?)",
            (permit.nonce, permit.supervisor_id, delivery_id, now.isoformat()),
        )
        logged = (
            delivery_id,
            permit.cost_center,
            permit.supervisor_id,
            permit.reason_code,
            permit.nonce,
            permit.issued_at_utc.isoformat(),
            permit.expires_at_utc.isoformat(),
            permit.supervisor_signature_ed25519,
            occupancy + 1,
            self.quarantine_capacity,
            metrics.state,
            OVERFLOW_IMPUTED,
            now.isoformat(),
        )
        marks = ", ".join("?" for _ in _OVERFLOW_COLUMNS)
        self._conn.execute(
            f"INSERT INTO overflow_log ({', '.join(_OVERFLOW_COLUMNS)}) VALUES ({marks})",  # noqa: S608  (fixed columns)
            logged,
        )

    def _verify_break_glass(self, permit: BreakGlassPayload, delivery_id: str, occupancy: int, now: datetime) -> None:
        spent = self._conn.execute("SELECT 1 FROM used_break_glass_nonces WHERE nonce = ?", (permit.nonce,)).fetchone()
        if spent is not None:
            raise SiteGuardrailError("BREAK_GLASS_REPLAY", "This break-glass permit was already used.")
        lifetime_s = (permit.expires_at_utc - permit.issued_at_utc).total_seconds()
        signed = self._supervisor_keys.verify_principal(
            permit.supervisor_id, DOMAIN_BREAK_GLASS, permit.signing_body(), permit.supervisor_signature_ed25519
        )
        checks = (
            (permit.site_id == self.site_id, "BREAK_GLASS_SITE_MISMATCH", f"Permit is for site {permit.site_id!r}."),
            (
                permit.delivery_id == delivery_id,
                "BREAK_GLASS_DELIVERY_MISMATCH",
                f"Permit is for {permit.delivery_id!r}.",
            ),
            (
                permit.quarantine_capacity == self.quarantine_capacity,
                "BREAK_GLASS_CAPACITY_MISMATCH",
                f"Permit states capacity {permit.quarantine_capacity}; the floor holds {self.quarantine_capacity}.",
            ),
            (
                permit.quarantine_load_at_trigger == occupancy,
                "BREAK_GLASS_LOAD_MISMATCH",
                f"Permit states load {permit.quarantine_load_at_trigger}; the floor holds {occupancy}.",
            ),
            (
                lifetime_s <= MAX_BREAK_GLASS_TTL_SECONDS,
                "BREAK_GLASS_TTL_EXCEEDED",
                f"Permit lives {lifetime_s:.0f}s; the limit is {MAX_BREAK_GLASS_TTL_SECONDS:.0f}s.",
            ),
            (permit.issued_at_utc <= now < permit.expires_at_utc, "BREAK_GLASS_EXPIRED", "Permit outside its window."),
            (signed, "BREAK_GLASS_SIGNATURE_INVALID", f"Invalid Ed25519 signature for {permit.supervisor_id!r}."),
        )
        for holds, code, detail in checks:
            if not holds:
                raise SiteGuardrailError(code, detail)

    # -- outbox and server dispositions ------------------------------------------------------------

    def _chain(self, envelope: SiteToServerEnvelope, new_state: str, departed: bool) -> SiteToServerEnvelope:
        """Seal the event as the next link of the outbox and move the delivery; the caller holds the transaction."""
        last = self._conn.execute("SELECT seq_no, event_hash FROM site_outbox ORDER BY seq_no DESC LIMIT 1").fetchone()
        seq_no, prev_hash = (int(last[0]) + 1, str(last[1])) if last else (1, "GENESIS")
        sealed = SiteToServerEnvelope.seal_as_gateway(
            site_gateway_key=self._site_key,
            source=envelope,
            offline_buffered=not self.link_online,
            seq_no=seq_no,
            prev_event_hash=prev_hash,
        )
        event_ts = sealed.event_ts_utc.isoformat()
        self._conn.execute(
            "INSERT INTO consumed_events (event_id, delivery_id, event_type, event_ts_utc) VALUES (?, ?, ?, ?)",
            (sealed.event_id, sealed.delivery_id, sealed.event_type.value, event_ts),
        )
        self._conn.execute(
            "UPDATE deliveries SET state = ?, truck_departed = ?, last_event_ts = ? WHERE delivery_id = ?",
            (new_state, int(departed), event_ts, sealed.delivery_id),
        )
        self._conn.execute(
            "INSERT INTO site_outbox (seq_no, event_id, delivery_id, prev_hash, event_hash, envelope_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                seq_no,
                sealed.event_id,
                sealed.delivery_id,
                prev_hash,
                canonical_hash(sealed.signing_body()),
                sealed.model_dump_json(),
            ),
        )
        return sealed

    def apply_server_disposition(self, disposition: ServerDisposition) -> bool:
        """Apply the server's signed verdict on one outbox envelope, in sequence. False if already applied."""
        if not disposition.verify(self._site_key):
            raise SiteGuardrailError("DISPOSITION_HMAC_INVALID", "Disposition is not signed by the server.")
        if disposition.site_id != self.site_id:
            raise SiteGuardrailError("DISPOSITION_SITE_MISMATCH", f"Disposition is for {disposition.site_id!r}.")
        with sqlite_tx(self._conn):
            row = self._conn.execute(
                "SELECT event_id, delivery_id, event_hash, synced FROM site_outbox WHERE seq_no = ?",
                (disposition.seq_no,),
            ).fetchone()
            answered = (disposition.event_id, disposition.delivery_id, disposition.envelope_hash)
            if row is None or tuple(row[:3]) != answered:
                raise SiteGuardrailError(
                    "DISPOSITION_BINDING_MISMATCH", f"No outbox envelope {disposition.seq_no} with that content."
                )
            if row[3]:
                return False
            earlier = self._conn.execute(
                "SELECT 1 FROM site_outbox WHERE seq_no < ? AND synced = 0 LIMIT 1", (disposition.seq_no,)
            ).fetchone()
            if earlier is not None:
                raise SiteGuardrailError("DISPOSITION_OUT_OF_ORDER", "An earlier envelope has no disposition yet.")
            self._conn.execute(
                "UPDATE site_outbox SET synced = 1, server_outcome = ?, server_reject_code = ? WHERE seq_no = ?",
                (disposition.outcome, disposition.reject_code, disposition.seq_no),
            )
            if disposition.delivery_state in (READY_FOR_SERVER_105, DISCREPANCY_HOLD):
                self._conn.execute(  # only a delivery still in quarantine is held or released
                    f"UPDATE deliveries SET state = ? WHERE delivery_id = ? AND state IN ({_IN_QUARANTINE_SQL})",  # noqa: S608
                    (disposition.delivery_state, disposition.delivery_id),
                )
        return True

    def drain_outbox(self, server: ServerLink, *, now_utc: datetime) -> list[ServerDisposition]:
        """Send every unsynced envelope in order and apply the server's signed disposition of each.

        Safe to repeat after a crash at any point: the server acknowledges an envelope it already
        holds, and a disposition already applied changes nothing.
        """
        if not self.link_online:
            raise SiteGuardrailError("LINK_OFFLINE", "The WAN link is down; the outbox stays buffered.")
        applied: list[ServerDisposition] = []
        for envelope in self.pending_outbox():
            server.ingest_site_envelope(envelope, now_utc=now_utc)
            disposition = server.site_disposition(self.site_id, envelope.seq_no)
            self.apply_server_disposition(disposition)
            applied.append(disposition)
        return applied
