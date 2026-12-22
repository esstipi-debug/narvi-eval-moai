"""Autonomy controller: persistent route tiers, exception-pressure breaker and signed re-arm.

State lives in SQLite, so a restart can never silently promote an operation back to T1 or
re-enable the LLM: both only happen through `rearm_and_promote`, which needs an executive
Ed25519 signature and calm conditions. That is the asymmetry: degrading is automatic and
immediate, promoting is deliberate and signed.

Exception pressure is  B = (lam_per_hour * p_e_total * h) / n : exceptions arriving per hour
times hours per exception, over the staff who resolve them.

  B >= 0.80, or the quarantine floor/dock overflowing  -> CIRCUIT_BREAKER: the LLM is switched off
      and T1 is put on hold (`t1_paused`). Unattended drafts wait; they are NOT converted into
      extra review work for the humans who are already saturated.
  General-ledger drift != 0, or a rubber-stamp alert    -> T1 is degraded to T2 and promotion frozen:
      here human judgement is exactly what is wanted.
  B >= 0.65 or the quarantine frontier under stress     -> STRESS: promotion frozen; a noisy
      extractor (p_e_agent >= 0.15) is switched off.

Promotion frozen means that a signed re-arm is refused (`REARM_PROMOTION_FROZEN`). Every trip
freezes it and only the controller's own reading thaws it: B below 0.50, no drift, quarantine in
order. What a re-arm request claims about B and drift is checked as well, but it is never enough.
"""

from __future__ import annotations

import json
import math
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from .charter import TIER_T1, TIER_T2, GovernanceError, SignedCharter
from .crypto import DOMAIN_PROMOTION, MAX_IRREVERSIBLE_TTL_SECONDS, KeyPair, PublicKeyRegistry
from .tx import DbTarget, closing_on_error, open_wal, sqlite_tx
from .wire import LedgerOperation, PromotionProof, RiskTier, derive_risk_tier, ensure_utc

if TYPE_CHECKING:
    from .site_edge import QuarantineMetrics

B_CIRCUIT_BREAKER = 0.80
B_STRESS = 0.65
B_REARM_CEILING = 0.50
NOISY_AGENT_RATE = 0.15

_SCHEMA = """
CREATE TABLE IF NOT EXISTS autonomy_tiers (
    operation TEXT PRIMARY KEY,
    tier TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS autonomy_flags (
    flag TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS degradation_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action TEXT NOT NULL,
    reason TEXT NOT NULL,
    affected_ops_json TEXT NOT NULL,
    ts_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rubber_stamp_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    operation TEXT NOT NULL,
    rule TEXT NOT NULL,
    ts_epoch REAL NOT NULL,
    ts_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS promotion_nonces (
    nonce TEXT PRIMARY KEY,
    principal_id TEXT NOT NULL,
    signature_ed25519 TEXT NOT NULL,
    consumed_at_utc TEXT NOT NULL
);
"""

_DEFAULT_TIERS: dict[LedgerOperation, str] = {
    LedgerOperation.CREATE_DRAFT_PO: TIER_T1,
    LedgerOperation.POST_VENDOR_BILL: TIER_T2,
}
_DEFAULT_FLAGS = {"t1_paused": "0", "promotion_frozen": "0", "llm_enabled": "1"}


@dataclass(frozen=True)
class PressureSnapshot:
    lam_per_shift: float
    p_e_physical: float
    p_e_agent: float
    p_e_total: float
    h_hours_per_exception: float
    n_staff: float
    b_pressure: float
    regime: str  # NORMAL | STRESS | CIRCUIT_BREAKER
    llm_allowed: bool
    t1_paused: bool


def sign_promotion(
    *,
    executive_keypair: KeyPair,
    charter: SignedCharter,
    operations: tuple[LedgerOperation, ...],
    reason_code: str,
    issued_at_utc: datetime,
    ttl_seconds: float = MAX_IRREVERSIBLE_TTL_SECONDS,
    nonce: str | None = None,
) -> PromotionProof:
    """Executive-side helper: sign the re-arm of the given operations under the current Charter."""
    issued = ensure_utc(issued_at_utc)
    unsigned = {
        "charter_hash_sha256": charter.charter_hash(),
        "operations": tuple(operations),
        "principal_id": executive_keypair.principal_id,
        "nonce": nonce or f"p-{uuid.uuid4().hex}",
        "issued_at_utc": issued,
        "expires_at_utc": issued + timedelta(seconds=ttl_seconds),
        "reason_code": reason_code,
    }
    stub = PromotionProof(**unsigned, signature_ed25519="0" * 88)
    return PromotionProof(**unsigned, signature_ed25519=executive_keypair.sign(DOMAIN_PROMOTION, stub.signing_body()))


def exception_pressure(lam_per_hour: float, p_e_total: float, h_hours_per_exception: float, n_staff: float) -> float:
    """B = lam * p_e * h / n: exception-hours arriving per hour, per person able to resolve them."""
    inputs = (lam_per_hour, p_e_total, h_hours_per_exception, n_staff)
    senseless = any(not math.isfinite(value) or value < 0 for value in inputs) or p_e_total > 1
    if n_staff <= 0 or senseless:
        return math.inf  # fail closed: numbers that make no sense are read as overload, never as calm
    return (lam_per_hour * p_e_total * h_hours_per_exception) / n_staff


class AutonomyController:
    """Persistent route tiers (T1 unattended / T2 human) with automatic degradation and signed promotion."""

    def __init__(
        self,
        db: DbTarget,
        initial_tiers: dict[LedgerOperation, str] | None = None,
        *,
        cooldown_seconds: float = 3600.0,
        alert_window_seconds: float = 86400.0,
    ) -> None:
        self._conn, self._owns_conn = open_wal(db, _SCHEMA)
        self._cooldown_seconds = cooldown_seconds
        self._alert_window_seconds = alert_window_seconds
        seed = {**_DEFAULT_TIERS, **(initial_tiers or {})}
        with closing_on_error(self), sqlite_tx(self._conn):
            for operation, tier in seed.items():  # seeds only what was never persisted: a restart cannot promote
                self._conn.execute(
                    "INSERT INTO autonomy_tiers (operation, tier) VALUES (?, ?) ON CONFLICT(operation) DO NOTHING",
                    (operation.value, tier),
                )
            for flag, value in _DEFAULT_FLAGS.items():
                self._conn.execute(
                    "INSERT INTO autonomy_flags (flag, value) VALUES (?, ?) ON CONFLICT(flag) DO NOTHING",
                    (flag, value),
                )

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    def close(self) -> None:
        if self._owns_conn:
            self._conn.close()

    # -- state ---------------------------------------------------------------

    def _flag(self, flag: str) -> str | None:
        row = self._conn.execute("SELECT value FROM autonomy_flags WHERE flag = ?", (flag,)).fetchone()
        return None if row is None else str(row[0])

    def _set_flag(self, flag: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO autonomy_flags (flag, value) VALUES (?, ?) "
            "ON CONFLICT(flag) DO UPDATE SET value = excluded.value",
            (flag, value),
        )

    def get_tier(self, operation: LedgerOperation) -> str:
        row = self._conn.execute("SELECT tier FROM autonomy_tiers WHERE operation = ?", (operation.value,)).fetchone()
        return TIER_T2 if row is None else str(row[0])

    @property
    def t1_paused(self) -> bool:
        return self._flag("t1_paused") == "1"

    @property
    def promotion_frozen(self) -> bool:
        return self._flag("promotion_frozen") == "1"

    @property
    def llm_enabled(self) -> bool:
        return self._flag("llm_enabled") == "1"

    @property
    def degradation_log(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT action, reason, affected_ops_json, ts_utc FROM degradation_log ORDER BY id ASC"
        ).fetchall()
        return [{"action": r[0], "reason": r[1], "affected_ops": json.loads(r[2]), "ts_utc": r[3]} for r in rows]

    def rubber_stamp_alerts(self) -> list[dict]:
        rows = self._conn.execute("SELECT operation, rule, ts_utc FROM rubber_stamp_alerts ORDER BY id ASC").fetchall()
        return [{"operation": r[0], "rule": r[1], "ts_utc": r[2]} for r in rows]

    def has_rubber_stamp_alert_since(self, operation: str, since_epoch: float) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM rubber_stamp_alerts WHERE operation = ? AND ts_epoch >= ? LIMIT 1",
            (operation, since_epoch),
        ).fetchone()
        return row is not None

    # -- automatic degradation -------------------------------------------------

    def _log(self, action: str, reason: str, operations: list[LedgerOperation], now: datetime) -> None:
        self._conn.execute(
            "INSERT INTO degradation_log (action, reason, affected_ops_json, ts_utc) VALUES (?, ?, ?, ?)",
            (action, reason, json.dumps([op.value for op in operations]), now.isoformat()),
        )
        self._set_flag("last_trip_epoch", repr(now.timestamp()))

    def force_degrade_all(self, reason: str, now_utc: datetime) -> list[LedgerOperation]:
        """T1 -> T2 for every operation and freeze promotion (GL drift, rubber-stamp suspicion)."""
        now = ensure_utc(now_utc)
        with sqlite_tx(self._conn):
            rows = self._conn.execute("SELECT operation FROM autonomy_tiers WHERE tier = ?", (TIER_T1,)).fetchall()
            degraded = [LedgerOperation(r[0]) for r in rows]
            self._conn.execute("UPDATE autonomy_tiers SET tier = ? WHERE tier = ?", (TIER_T2, TIER_T1))
            self._set_flag("promotion_frozen", "1")
            self._log("DEGRADED_TO_T2", reason, degraded, now)
        return degraded

    def pause_t1(self, reason: str, now_utc: datetime) -> None:
        """PAUSED_HOLD: unattended commands wait instead of becoming human review work."""
        now = ensure_utc(now_utc)
        with sqlite_tx(self._conn):
            self._set_flag("t1_paused", "1")
            self._set_flag("promotion_frozen", "1")
            self._log("PAUSED_HOLD", reason, [], now)

    def record_rubber_stamp_alert(self, operation: str, rule: str, now_utc: datetime) -> None:
        now = ensure_utc(now_utc)
        with sqlite_tx(self._conn):
            self._conn.execute(
                "INSERT INTO rubber_stamp_alerts (operation, rule, ts_epoch, ts_utc) VALUES (?, ?, ?, ?)",
                (operation, rule, now.timestamp(), now.isoformat()),
            )
            self.force_degrade_all(f"RUBBER_STAMP_SUSPECTED:{operation}:{rule}", now)

    def evaluate_pressure(
        self,
        *,
        lam_per_shift: float,
        p_e_physical: float,
        p_e_agent: float,
        h_hours_per_exception: float,
        n_staff: float,
        shift_hours: float = 8.0,
        quarantine: "QuarantineMetrics | None" = None,
        reconciliation_drift_minor: int = 0,
        now_utc: datetime,
    ) -> PressureSnapshot:
        """Compute B and apply the breaker; the returned snapshot reflects the persisted state."""
        now = ensure_utc(now_utc)
        p_e_total = 1.0 - (1.0 - p_e_physical) * (1.0 - p_e_agent)
        lam_per_hour = lam_per_shift / shift_hours if shift_hours > 0 else math.inf
        b_val = exception_pressure(lam_per_hour, p_e_total, h_hours_per_exception, n_staff)
        with sqlite_tx(self._conn):
            regime = self._apply_reading(b_val, p_e_agent, quarantine, reconciliation_drift_minor, now)

        return PressureSnapshot(
            lam_per_shift=lam_per_shift,
            p_e_physical=p_e_physical,
            p_e_agent=p_e_agent,
            p_e_total=round(p_e_total, 4),
            h_hours_per_exception=h_hours_per_exception,
            n_staff=n_staff,
            b_pressure=round(b_val, 4) if math.isfinite(b_val) else math.inf,
            regime=regime,
            llm_allowed=self.llm_enabled,
            t1_paused=self.t1_paused,
        )

    def _apply_reading(
        self, b_val: float, p_e_agent: float, quarantine: "QuarantineMetrics | None", drift_minor: int, now: datetime
    ) -> str:
        """Persist what one reading means and name its regime; only a calm reading thaws promotion."""
        overloaded = b_val >= B_CIRCUIT_BREAKER
        floor_breach = quarantine is not None and quarantine.break_glass_required
        if overloaded or floor_breach or drift_minor != 0:
            self._set_flag("llm_enabled", "0")
            if overloaded:
                self.pause_t1(f"B={b_val:.3f}>={B_CIRCUIT_BREAKER:.2f}", now)
            if floor_breach and quarantine is not None:
                self.pause_t1(f"QUARANTINE={quarantine.state}", now)
            if drift_minor != 0:
                self.force_degrade_all(f"GL_DRIFT={drift_minor}", now)
            return "CIRCUIT_BREAKER"
        if b_val >= B_STRESS or (quarantine is not None and quarantine.state == "FRONTIER_STRESS"):
            self._set_flag("promotion_frozen", "1")
            if p_e_agent >= NOISY_AGENT_RATE:
                self._set_flag("llm_enabled", "0")
            return "STRESS"
        if b_val < B_REARM_CEILING:  # between the ceiling and the stress line nothing thaws
            self._set_flag("promotion_frozen", "0")
        return "NORMAL"

    # -- signed promotion ------------------------------------------------------

    def rearm_and_promote(
        self,
        *,
        proof: PromotionProof,
        charter: SignedCharter,
        executive_keys: PublicKeyRegistry,
        b_pressure: float,
        gl_drift_minor: int,
        now_utc: datetime,
    ) -> list[LedgerOperation]:
        """Lift the hold, re-enable the LLM and promote the named operations back to T1."""
        now = ensure_utc(now_utc)
        self._verify_promotion_proof(proof, charter, executive_keys, now)
        with sqlite_tx(self._conn):
            self._require_calm(b_pressure, gl_drift_minor, now)
            if self._conn.execute("SELECT 1 FROM promotion_nonces WHERE nonce = ?", (proof.nonce,)).fetchone():
                raise GovernanceError("NONCE_REPLAY_DETECTED", f"Nonce {proof.nonce!r} already consumed.")
            for operation in proof.operations:
                envelope = charter.envelope_for(operation)
                unattended_ok = envelope is not None and envelope.allow_t1_straight_through
                if not unattended_ok or derive_risk_tier(operation) == RiskTier.IRREVERSIBLE:
                    raise GovernanceError(
                        "PROMOTION_NOT_ALLOWED_BY_CHARTER", f"{operation.value} may not run unattended."
                    )
            self._conn.execute(
                "INSERT INTO promotion_nonces (nonce, principal_id, signature_ed25519, consumed_at_utc) "
                "VALUES (?, ?, ?, ?)",
                (proof.nonce, proof.principal_id, proof.signature_ed25519, now.isoformat()),
            )
            for operation in proof.operations:
                self._conn.execute("UPDATE autonomy_tiers SET tier = ? WHERE operation = ?", (TIER_T1, operation.value))
            for flag, value in _DEFAULT_FLAGS.items():
                self._set_flag(flag, value)
            self._conn.execute(
                "INSERT INTO degradation_log (action, reason, affected_ops_json, ts_utc) VALUES (?, ?, ?, ?)",
                ("REARMED", proof.reason_code, json.dumps([op.value for op in proof.operations]), now.isoformat()),
            )
        return list(proof.operations)

    def _require_calm(self, b_pressure: float, gl_drift_minor: int, now: datetime) -> None:
        """What a re-arm needs besides its signature: calm claimed, calm measured, the cooldown, no recent alert."""
        if not 0 <= b_pressure < B_REARM_CEILING:  # also refuses NaN
            raise GovernanceError("REARM_PRESSURE_TOO_HIGH", f"B={b_pressure:.3f} must be below {B_REARM_CEILING}.")
        if gl_drift_minor != 0:
            raise GovernanceError("REARM_GL_DRIFT_NONZERO", f"General-ledger drift is {gl_drift_minor}, not 0.")
        if self.promotion_frozen:
            raise GovernanceError(
                "REARM_PROMOTION_FROZEN", "The controller has not read calm conditions since the last trip."
            )
        last_trip = self._flag("last_trip_epoch")
        if last_trip is not None and now.timestamp() - float(last_trip) < self._cooldown_seconds:
            raise GovernanceError("REARM_COOLDOWN_NOT_MET", f"Cooldown of {self._cooldown_seconds:.0f}s not met.")
        if self._recent_alert_count(now) > 0:
            raise GovernanceError("REARM_RUBBER_STAMP_ALERTS", "Rubber-stamp alerts inside the recent window.")

    def _recent_alert_count(self, now: datetime) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM rubber_stamp_alerts WHERE ts_epoch >= ?",
            (now.timestamp() - self._alert_window_seconds,),
        ).fetchone()
        return int(row[0])

    def _verify_promotion_proof(
        self, proof: PromotionProof, charter: SignedCharter, executive_keys: PublicKeyRegistry, now: datetime
    ) -> None:
        if proof.principal_id != charter.signed_by:
            raise GovernanceError("PROMOTION_REQUIRES_EXECUTIVE", "Only the Charter's signing executive may re-arm.")
        if proof.charter_hash_sha256 != charter.charter_hash():
            raise GovernanceError("CHARTER_HASH_MISMATCH", "Promotion proof is bound to another Charter.")
        ttl = (proof.expires_at_utc - proof.issued_at_utc).total_seconds()
        if ttl <= 0 or ttl > MAX_IRREVERSIBLE_TTL_SECONDS:
            raise GovernanceError("PROMOTION_TTL_EXCEEDED", f"Proof TTL {ttl:.0f}s outside (0, 120].")
        if now < proof.issued_at_utc or now >= proof.expires_at_utc:
            raise GovernanceError("PROMOTION_PROOF_EXPIRED", "Promotion proof outside its validity window.")
        if not executive_keys.verify_principal(
            proof.principal_id, DOMAIN_PROMOTION, proof.signing_body(), proof.signature_ed25519
        ):
            raise GovernanceError("PROMOTION_SIGNATURE_INVALID", "Invalid Ed25519 promotion signature.")
