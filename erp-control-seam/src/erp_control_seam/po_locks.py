"""Reconciliation locks on purchase orders: an append-only log of LOCKED and UNLOCKED events.

The state in force is the last event. A lock is placed by the reconciler for a stated reason; it
is released only by a Charter signer's Ed25519 proof (`DOMAIN_UNLOCK`, single-use nonce, at most
120 s), and only while the purchase order shows no open difference against the external ledger.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import datetime

from .charter import SignedCharter, is_reserved_principal
from .crypto import DOMAIN_UNLOCK, MAX_IRREVERSIBLE_TTL_SECONDS, PublicKeyRegistry
from .ledger_types import SubledgerInvariantError
from .tx import sqlite_tx
from .wire import UnlockProof, ensure_utc

LOCKED, UNLOCKED = "LOCKED", "UNLOCKED"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS reconciliation_lock_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    po_number TEXT NOT NULL,
    event TEXT NOT NULL,
    reason TEXT NOT NULL,
    drift_minor INTEGER NOT NULL,
    principal_id TEXT,
    signature_ed25519 TEXT,
    nonce TEXT,
    ts_utc TEXT NOT NULL
);
"""


class ReconciliationLocks:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._conn.executescript(_SCHEMA)

    def lock(self, po_number: str, reason: str, drift_minor: int, now_utc: datetime) -> None:
        """Append a LOCKED event, unless this same reason already locks the PO since its last unlock."""
        with sqlite_tx(self._conn):
            already = self._conn.execute(
                "SELECT 1 FROM reconciliation_lock_events WHERE po_number = ? AND event = ? AND reason = ? "
                "AND id > COALESCE((SELECT MAX(id) FROM reconciliation_lock_events "
                "                   WHERE po_number = ? AND event = ?), 0) LIMIT 1",
                (po_number, LOCKED, reason, po_number, UNLOCKED),
            ).fetchone()
            if already is not None:
                return
            self._conn.execute(
                "INSERT INTO reconciliation_lock_events (po_number, event, reason, drift_minor, ts_utc) "
                "VALUES (?, ?, ?, ?, ?)",
                (po_number, LOCKED, reason, drift_minor, ensure_utc(now_utc).isoformat()),
            )

    def is_locked(self, po_number: str) -> bool:
        row = self._conn.execute(
            "SELECT event FROM reconciliation_lock_events WHERE po_number = ? ORDER BY id DESC LIMIT 1", (po_number,)
        ).fetchone()
        return row is not None and row[0] == LOCKED

    def history(self, po_number: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT event, reason, drift_minor, principal_id, signature_ed25519, ts_utc "
            "FROM reconciliation_lock_events WHERE po_number = ? ORDER BY id ASC",
            (po_number,),
        ).fetchall()
        keys = ("event", "reason", "drift_minor", "principal_id", "signature_ed25519", "ts_utc")
        return [dict(zip(keys, row, strict=True)) for row in rows]

    def unlock(
        self,
        po_number: str,
        *,
        auth_proof: UnlockProof,
        verifier_keys: PublicKeyRegistry,
        charter: SignedCharter,
        open_findings: Callable[[], list[str]],
        now_utc: datetime,
    ) -> None:
        """Append a signed UNLOCKED event; `open_findings` says, right now, what still differs for this PO."""
        now = ensure_utc(now_utc)
        self._verify_proof(po_number, auth_proof, verifier_keys, charter, now)
        with sqlite_tx(self._conn):
            if not self.is_locked(po_number):
                raise SubledgerInvariantError("PO_NOT_LOCKED", f"PO {po_number} is not locked.")
            replayed = self._conn.execute(
                "SELECT 1 FROM reconciliation_lock_events WHERE nonce = ? LIMIT 1", (auth_proof.nonce,)
            ).fetchone()
            if replayed is not None:
                raise SubledgerInvariantError("NONCE_REPLAY_DETECTED", f"Nonce {auth_proof.nonce!r} already consumed.")
            drift = open_findings()
            if drift:
                raise SubledgerInvariantError(
                    "UNLOCK_DRIFT_NONZERO", f"PO {po_number} still differs from the ledger: {sorted(drift)}."
                )
            self._conn.execute(
                "INSERT INTO reconciliation_lock_events (po_number, event, reason, drift_minor, principal_id, "
                " signature_ed25519, nonce, ts_utc) VALUES (?, ?, ?, 0, ?, ?, ?, ?)",
                (
                    po_number,
                    UNLOCKED,
                    auth_proof.reason_code,
                    auth_proof.principal_id,
                    auth_proof.signature_ed25519,
                    auth_proof.nonce,
                    now.isoformat(),
                ),
            )

    @staticmethod
    def _verify_proof(
        po_number: str, proof: UnlockProof, verifier_keys: PublicKeyRegistry, charter: SignedCharter, now: datetime
    ) -> None:
        pid = proof.principal_id
        if is_reserved_principal(pid) or pid not in charter.signers:
            raise SubledgerInvariantError("UNAUTHORIZED_SIGNER", f"{pid!r} is not a Charter signer.")
        if proof.po_number != po_number:
            raise SubledgerInvariantError("UNLOCK_BINDING_MISMATCH", "Unlock proof was signed for another PO.")
        ttl = (proof.expires_at_utc - proof.issued_at_utc).total_seconds()
        if ttl <= 0 or ttl > MAX_IRREVERSIBLE_TTL_SECONDS:
            raise SubledgerInvariantError("UNLOCK_TTL_EXCEEDED", f"Unlock proof TTL {ttl:.0f}s outside (0, 120].")
        if now < proof.issued_at_utc or now >= proof.expires_at_utc:
            raise SubledgerInvariantError("UNLOCK_PROOF_EXPIRED", "Unlock proof outside its validity window.")
        if not verifier_keys.verify_principal(pid, DOMAIN_UNLOCK, proof.signing_body(), proof.signature_ed25519):
            raise SubledgerInvariantError("UNLOCK_SIGNATURE_INVALID", f"Invalid Ed25519 unlock signature for {pid!r}.")
