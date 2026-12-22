"""Server side of the site seam: blind-count challenges and the ingestion of gateway envelopes.

What the server accepts
  Only envelopes sealed by a site gateway (`seq_no >= 1`, gateway MAC), in strict sequence per
  site. An envelope is applied in one transaction and recorded by `(site_id, seq_no)` with its
  hash, so delivering it again is acknowledged without doing anything twice. An envelope whose
  content breaks a business rule (`SubledgerInvariantError`) is undone completely and recorded as
  a dead letter, and the sequence moves on: a refused envelope never blocks a site. Any other
  failure (a database error) rolls the whole transaction back and the envelope is retried.

Blind count
  The server issues one challenge per delivery and SKU and keeps the expected quantity to itself.
  A count is taken only if the challenge's HMAC verifies, it has not been answered before, it is
  bound to the same delivery, PO, bin, SKU and unit, and it has not expired by the server's clock.
  The gateway's own timestamp counts only for an envelope it buffered offline, for at most
  `MAX_OFFLINE_BUFFER_HOURS`.
  The receipt is released (movement 105) when counted + returned (124) + scrapped (555) for that
  delivery and SKU equals the expected quantity, within `count_tolerance_pct`. Otherwise the
  challenge is held (`DISCREPANCY_HOLD`) and nothing is released until a NEW challenge is counted.
  A count that is evaluated spends its challenge, whether it releases or holds, so the expected
  quantity cannot be found by trying; a count refused before evaluation (tampered, bound to
  something else, expired) spends nothing and tells nothing about the quantity.

Returns and scrap
  A return (124) or a scrap (555) is taken only for a delivery the server expects (it has a
  challenge for that SKU) and never beyond the expected quantity. It never releases a held count:
  if it did, a device could find the expected quantity by scrapping one unit at a time.

Disposition
  For every recorded envelope the server signs a `ServerDisposition` on request. It is the only
  message that tells the site node a delivery is held or has left quarantine.

Movements are keyed `site:event:slot:code:sku`, one per counted pallet, so one count can carry
several pallets of the same SKU.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Protocol

from .crypto import canonical_hash
from .ledger_types import SubledgerInvariantError
from .tx import sqlite_savepoint, sqlite_tx
from .wire import (
    DISCREPANCY_HOLD,
    READY_FOR_SERVER_105,
    BlindCountChallenge,
    BlindCountPayload,
    Return124Payload,
    ScrapPayload,
    ServerDisposition,
    SiteEventType,
    SiteToServerEnvelope,
    ensure_utc,
    expected_payload_kind,
    normalize_decimal_str,
    parse_decimal,
)

MAX_OFFLINE_BUFFER_HOURS = 24
CHALLENGE_ISSUED, CHALLENGE_SUPERSEDED = "ISSUED", "SUPERSEDED"
ENVELOPE_APPLIED, ENVELOPE_REJECTED = "APPLIED", "REJECTED"
_RECEIPT_EVENTS = (SiteEventType.BLIND_COUNT, SiteEventType.RETURN_124, SiteEventType.SCRAP)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS blind_challenges (
    challenge_id TEXT PRIMARY KEY,
    delivery_id TEXT NOT NULL,
    po_number TEXT NOT NULL,
    bin_location TEXT NOT NULL,
    sku TEXT NOT NULL,
    uom_code TEXT NOT NULL,
    nonce TEXT NOT NULL,
    issued_at_utc TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL,
    server_hmac TEXT NOT NULL,
    expected_qty_decimal TEXT NOT NULL,
    counted_qty_decimal TEXT,
    counter_badge_id TEXT,
    outcome TEXT NOT NULL,
    consumed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS site_ingested_envelopes (
    site_id TEXT NOT NULL,
    seq_no INTEGER NOT NULL,
    event_id TEXT NOT NULL,
    delivery_id TEXT NOT NULL,
    envelope_hash TEXT NOT NULL,
    outcome TEXT NOT NULL,
    reject_code TEXT,
    reject_detail TEXT,
    delivery_state TEXT,
    notes_json TEXT NOT NULL,
    ingested_at_utc TEXT NOT NULL,
    PRIMARY KEY (site_id, seq_no)
);
CREATE TABLE IF NOT EXISTS site_chain_state (
    site_id TEXT PRIMARY KEY,
    last_seq_no INTEGER NOT NULL,
    last_event_hash TEXT NOT NULL
);
"""

_CHALLENGE_COLUMNS = (
    "challenge_id, delivery_id, po_number, bin_location, sku, uom_code, nonce, issued_at_utc, expires_at_utc, "
    "expected_qty_decimal, outcome, consumed"
)


class ReceiptLedger(Protocol):
    """What the receiving desk needs from the subledger."""

    @property
    def connection(self) -> sqlite3.Connection: ...

    def receivable_quantity(self, po_number: str, sku: str, uom_code: str) -> Decimal: ...

    def line_balances(self, po_number: str, sku: str, *, delivery_id: str | None = None) -> dict[str, Decimal]: ...

    def record_movement(
        self,
        *,
        event_id: str,
        po_number: str,
        delivery_id: str,
        sku: str,
        uom_code: str,
        movement_code: str,
        qty_decimal: str | Decimal,
        ts_utc: datetime,
        counter_badge_id: str | None = None,
        source_envelope: tuple[str, int] | None = None,
    ) -> None: ...


@dataclass(frozen=True)
class _Challenge:
    """One row of `blind_challenges`: what the handheld was told, plus what only the server knows."""

    challenge_id: str
    delivery_id: str
    po_number: str
    bin_location: str
    sku: str
    uom_code: str
    nonce: str
    issued_at: datetime
    expires_at: datetime
    expected: Decimal
    outcome: str
    consumed: bool

    def as_issued(self, server_hmac: str) -> BlindCountChallenge:
        """The challenge as it was handed out, carrying the HMAC a handheld now presents."""
        return BlindCountChallenge(
            challenge_id=self.challenge_id,
            delivery_id=self.delivery_id,
            bin_location=self.bin_location,
            sku=self.sku,
            uom_code=self.uom_code,
            nonce=self.nonce,
            issued_at_utc=self.issued_at,
            expires_at_utc=self.expires_at,
            server_hmac=server_hmac,
        )


def _as_challenge(row: tuple) -> _Challenge:
    return _Challenge(
        challenge_id=row[0],
        delivery_id=row[1],
        po_number=row[2],
        bin_location=row[3],
        sku=row[4],
        uom_code=row[5],
        nonce=row[6],
        issued_at=datetime.fromisoformat(row[7]),
        expires_at=datetime.fromisoformat(row[8]),
        expected=Decimal(row[9]),
        outcome=row[10],
        consumed=bool(row[11]),
    )


@dataclass(frozen=True)
class _Verdict:
    outcome: str
    notes: list[str]
    reject_code: str | None
    reject_detail: str | None
    delivery_state: str | None


class SiteReceivingDesk:
    """Issues blind-count challenges and turns gateway envelopes into subledger movements."""

    def __init__(
        self,
        ledger: ReceiptLedger,
        *,
        site_gateway_key: bytes,
        challenge_secret: bytes,
        count_tolerance_pct: Decimal,
    ) -> None:
        self._ledger = ledger
        self._conn = ledger.connection
        self._site_key = site_gateway_key
        self._challenge_secret = challenge_secret
        self._tolerance = count_tolerance_pct
        self._conn.executescript(_SCHEMA)

    # -- challenges ----------------------------------------------------------------------

    def issue_blind_challenge(
        self,
        *,
        challenge_id: str,
        delivery_id: str,
        po_number: str,
        bin_location: str,
        sku: str,
        uom_code: str,
        expected_qty_decimal: str | Decimal,
        issued_at_utc: datetime,
        expires_at_utc: datetime,
        nonce: str | None = None,
    ) -> BlindCountChallenge:
        """One challenge per delivery and SKU. A new one voids any earlier one still unanswered."""
        expected = normalize_decimal_str(expected_qty_decimal, allow_zero=False)
        challenge = BlindCountChallenge.mint(
            challenge_secret=self._challenge_secret,
            challenge_id=challenge_id,
            delivery_id=delivery_id,
            bin_location=bin_location,
            sku=sku,
            uom_code=uom_code,
            nonce=nonce or secrets.token_hex(16),
            issued_at_utc=issued_at_utc,
            expires_at_utc=expires_at_utc,
        )
        with sqlite_tx(self._conn):
            latest = self._latest_challenge(challenge.delivery_id, challenge.sku)
            if latest is not None and latest.outcome == READY_FOR_SERVER_105:
                raise SubledgerInvariantError(
                    "RECEIPT_ALREADY_RELEASED", f"Delivery {delivery_id} already released {sku}; open a new delivery."
                )
            received_here = self._ledger.line_balances(po_number, challenge.sku, delivery_id=challenge.delivery_id)
            headroom = self._ledger.receivable_quantity(po_number, challenge.sku, challenge.uom_code)
            if Decimal(expected) > headroom + received_here["103_net"]:
                raise SubledgerInvariantError(
                    "BLIND_EXPECTED_EXCEEDS_PO", f"PO {po_number} cannot take {expected} more of {sku}."
                )
            self._conn.execute(
                "UPDATE blind_challenges SET consumed = 1, outcome = ? "
                "WHERE delivery_id = ? AND sku = ? AND consumed = 0",
                (CHALLENGE_SUPERSEDED, challenge.delivery_id, challenge.sku),
            )
            self._insert_challenge(challenge, po_number, expected)
        return challenge

    def _insert_challenge(self, challenge: BlindCountChallenge, po_number: str, expected: str) -> None:
        try:
            self._conn.execute(
                "INSERT INTO blind_challenges (challenge_id, delivery_id, po_number, bin_location, sku, uom_code, "
                " nonce, issued_at_utc, expires_at_utc, server_hmac, expected_qty_decimal, outcome, consumed) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (
                    challenge.challenge_id,
                    challenge.delivery_id,
                    po_number,
                    challenge.bin_location,
                    challenge.sku,
                    challenge.uom_code,
                    challenge.nonce,
                    challenge.issued_at_utc.isoformat(),
                    challenge.expires_at_utc.isoformat(),
                    challenge.server_hmac,
                    expected,
                    CHALLENGE_ISSUED,
                ),
            )
        except sqlite3.IntegrityError as error:
            raise SubledgerInvariantError(
                "BLIND_CHALLENGE_ALREADY_ISSUED", f"Challenge {challenge.challenge_id!r} already exists."
            ) from error

    def _challenge(self, challenge_id: str) -> _Challenge:
        row = self._conn.execute(
            f"SELECT {_CHALLENGE_COLUMNS} FROM blind_challenges WHERE challenge_id = ?",  # noqa: S608  (fixed columns)
            (challenge_id,),
        ).fetchone()
        if row is None:
            raise SubledgerInvariantError("UNKNOWN_BLIND_CHALLENGE", f"Unknown challenge {challenge_id}.")
        return _as_challenge(row)

    def _latest_challenge(self, delivery_id: str, sku: str) -> _Challenge | None:
        row = self._conn.execute(
            f"SELECT {_CHALLENGE_COLUMNS} FROM blind_challenges "  # noqa: S608  (fixed column list)
            "WHERE delivery_id = ? AND sku = ? ORDER BY rowid DESC LIMIT 1",
            (delivery_id, sku),
        ).fetchone()
        return None if row is None else _as_challenge(row)

    # -- ingestion --------------------------------------------------------------------------

    def ingest(self, env: SiteToServerEnvelope, *, now_utc: datetime) -> list[str]:
        """Record and apply one gateway envelope; an envelope already recorded is only acknowledged."""
        now = ensure_utc(now_utc)
        if env.seq_no < 1:
            raise SubledgerInvariantError(
                "UNSIGNED_RAW_DEVICE_ENVELOPE", "Only an envelope chained and sealed by a site gateway is ingested."
            )
        if not env.verify_gateway_hmac(self._site_key):
            raise SubledgerInvariantError("SITE_HMAC_INVALID", "Envelope is not sealed with the site gateway key.")
        envelope_hash = canonical_hash(env.signing_body())
        with sqlite_tx(self._conn):
            recorded = self._conn.execute(
                "SELECT envelope_hash FROM site_ingested_envelopes WHERE site_id = ? AND seq_no = ?",
                (env.site_id, env.seq_no),
            ).fetchone()
            if recorded is not None:
                if recorded[0] == envelope_hash:
                    return ["IDEMPOTENT_REPLAY_ACK"]
                raise SubledgerInvariantError(
                    "SITE_CHAIN_BROKEN", f"Sequence {env.seq_no} of {env.site_id} already holds another envelope."
                )
            self._require_next_in_chain(env)
            verdict = self._apply_or_dead_letter(env, now)
            self._record(env, envelope_hash, verdict, now)
        return verdict.notes

    def _require_next_in_chain(self, env: SiteToServerEnvelope) -> None:
        chain = self._conn.execute(
            "SELECT last_seq_no, last_event_hash FROM site_chain_state WHERE site_id = ?", (env.site_id,)
        ).fetchone()
        expected = (int(chain[0]) + 1, chain[1]) if chain else (1, "GENESIS")
        if (env.seq_no, env.prev_event_hash) != expected:
            raise SubledgerInvariantError(
                "SITE_CHAIN_BROKEN", f"Expected seq/prev {expected}, got {env.seq_no}/{env.prev_event_hash}."
            )

    def _apply_or_dead_letter(self, env: SiteToServerEnvelope, now: datetime) -> _Verdict:
        """Apply the envelope inside a savepoint: a business rejection undoes all of it and is recorded."""
        moves_stock = env.event_type in _RECEIPT_EVENTS
        try:
            with sqlite_savepoint(self._conn, "site_envelope"):
                notes = self._apply(env, now)
                state = self._delivery_state(env.delivery_id) if moves_stock else None
        except SubledgerInvariantError as rejection:
            held = DISCREPANCY_HOLD if moves_stock else None
            notes = [f"ENVELOPE_REJECTED:{rejection.code}"]
            return _Verdict(ENVELOPE_REJECTED, notes, rejection.code, rejection.detail, held)
        return _Verdict(ENVELOPE_APPLIED, notes, None, None, state)

    def _record(self, env: SiteToServerEnvelope, envelope_hash: str, verdict: _Verdict, now: datetime) -> None:
        self._conn.execute(
            "INSERT INTO site_ingested_envelopes (site_id, seq_no, event_id, delivery_id, envelope_hash, outcome, "
            " reject_code, reject_detail, delivery_state, notes_json, ingested_at_utc) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                env.site_id,
                env.seq_no,
                env.event_id,
                env.delivery_id,
                envelope_hash,
                verdict.outcome,
                verdict.reject_code,
                verdict.reject_detail,
                verdict.delivery_state,
                json.dumps(verdict.notes),
                now.isoformat(),
            ),
        )
        self._conn.execute(
            "INSERT INTO site_chain_state (site_id, last_seq_no, last_event_hash) VALUES (?, ?, ?) "
            "ON CONFLICT(site_id) DO UPDATE SET last_seq_no = excluded.last_seq_no, "
            " last_event_hash = excluded.last_event_hash",
            (env.site_id, env.seq_no, envelope_hash),
        )

    def _apply(self, env: SiteToServerEnvelope, now: datetime) -> list[str]:
        payload = env.payload
        if payload.kind != expected_payload_kind(env.event_type):
            raise SubledgerInvariantError(
                "WRONG_PAYLOAD", f"{env.event_type.value} cannot carry a {payload.kind} payload."
            )
        if isinstance(payload, BlindCountPayload):
            return self._apply_blind_count(env, payload, now)
        if isinstance(payload, Return124Payload):
            return self._apply_removal(
                env, payload.sku, payload.uom_code, payload.rejected_decimal, "124", payload.inspector_badge_id
            )
        if isinstance(payload, ScrapPayload):
            return self._apply_removal(
                env, payload.sku, payload.uom_code, payload.units_decimal, "555", payload.operator_badge_id
            )
        return []  # yard and departure events move no stock

    # -- blind count ----------------------------------------------------------------------------

    def _apply_blind_count(self, env: SiteToServerEnvelope, payload: BlindCountPayload, now: datetime) -> list[str]:
        challenge = self._challenge(payload.challenge_id)
        if challenge.consumed:
            raise SubledgerInvariantError("BLIND_CHALLENGE_REPLAY", "This challenge was already answered or voided.")
        if payload.challenge_nonce != challenge.nonce or not self._is_authentic(challenge, payload.challenge_hmac):
            raise SubledgerInvariantError("BLIND_CHALLENGE_TAMPERED", "Challenge nonce or server HMAC does not verify.")
        self._require_binding(env, payload, challenge)
        self._require_within_window(env, challenge, now)

        counted = sum((parse_decimal(line.counted_decimal) for line in payload.lines), Decimal("0"))
        if self._accounts_for(challenge, counted):
            for index, line in enumerate(payload.lines):
                pallet = parse_decimal(line.counted_decimal)
                if pallet > 0:
                    self._post(
                        env, f"L{index}", challenge.sku, challenge.uom_code, pallet, "105", payload.counter_badge_id
                    )
            outcome, note = READY_FOR_SERVER_105, f"BLIND_VERIFIED_105:{challenge.sku}={counted}"
        else:
            outcome, note = DISCREPANCY_HOLD, f"BLIND_COUNT_HELD:{challenge.sku}={counted}"
        self._conn.execute(
            "UPDATE blind_challenges SET consumed = 1, outcome = ?, counted_qty_decimal = ?, counter_badge_id = ? "
            "WHERE challenge_id = ?",
            (outcome, str(counted), payload.counter_badge_id, challenge.challenge_id),
        )
        return [note]

    def _is_authentic(self, challenge: _Challenge, presented_hmac: str) -> bool:
        """The stored challenge, rebuilt field by field, still carries the HMAC the server minted for it."""
        try:
            return challenge.as_issued(presented_hmac).verify(self._challenge_secret)
        except ValueError:  # the stored row no longer forms a valid challenge
            return False

    @staticmethod
    def _require_binding(env: SiteToServerEnvelope, payload: BlindCountPayload, challenge: _Challenge) -> None:
        same_place = (challenge.delivery_id, challenge.po_number, challenge.bin_location) == (
            env.delivery_id,
            env.po_number,
            payload.bin_location,
        )
        same_item = all((line.sku, line.uom_code) == (challenge.sku, challenge.uom_code) for line in payload.lines)
        if not (same_place and same_item):
            raise SubledgerInvariantError(
                "BLIND_CHALLENGE_BINDING",
                f"Challenge {challenge.challenge_id} is for {challenge.sku} [{challenge.uom_code}] at "
                f"{challenge.bin_location}, delivery {challenge.delivery_id}, PO {challenge.po_number}.",
            )

    @staticmethod
    def _require_within_window(env: SiteToServerEnvelope, challenge: _Challenge, now: datetime) -> None:
        """Judge the count by the server's clock; trust the gateway's only for a bounded offline buffer."""
        age = now - env.event_ts_utc
        gateway_clock_counts = env.offline_buffered and timedelta(0) <= age <= timedelta(hours=MAX_OFFLINE_BUFFER_HOURS)
        counted_at = env.event_ts_utc if gateway_clock_counts else now
        if counted_at < challenge.issued_at:
            raise SubledgerInvariantError("BLIND_CHALLENGE_NOT_YET_VALID", "Count is dated before its challenge.")
        if counted_at >= challenge.expires_at:
            raise SubledgerInvariantError("BLIND_CHALLENGE_EXPIRED", "Count arrived after the challenge expired.")

    def _accounts_for(self, challenge: _Challenge, counted: Decimal) -> bool:
        """Counted + returned + scrapped for the delivery and SKU equals what was expected, within tolerance."""
        balances = self._ledger.line_balances(challenge.po_number, challenge.sku, delivery_id=challenge.delivery_id)
        accounted = counted + balances["124_net"] + balances["555_net"]
        return abs(accounted - challenge.expected) <= challenge.expected * self._tolerance

    # -- returns and scrap --------------------------------------------------------------------------

    def _apply_removal(
        self, env: SiteToServerEnvelope, sku: str, uom_code: str, qty_raw: str, code: str, badge: str
    ) -> list[str]:
        """Post a return (124) or a scrap (555) out of blocked receipt, inside what the server expects."""
        challenge = self._latest_challenge(env.delivery_id, sku)
        if challenge is None:
            raise SubledgerInvariantError(
                "REMOVAL_WITHOUT_CHALLENGE", f"The server expects no {sku} on delivery {env.delivery_id}."
            )
        if challenge.po_number != env.po_number:
            raise SubledgerInvariantError(
                "DELIVERY_PO_MISMATCH",
                f"Delivery {env.delivery_id} is being received against PO {challenge.po_number}.",
            )
        self._post(env, "L0", sku, uom_code, parse_decimal(qty_raw), code, badge)
        balances = self._ledger.line_balances(env.po_number, sku, delivery_id=env.delivery_id)
        accounted = balances["105_net"] + balances["124_net"] + balances["555_net"]
        if accounted > challenge.expected * (Decimal("1") + self._tolerance):
            raise SubledgerInvariantError(
                "REMOVAL_EXCEEDS_EXPECTED", f"Delivery {env.delivery_id} would account for more {sku} than expected."
            )
        return [f"REMOVED_{code}:{sku}={qty_raw}"]

    def _post(
        self, env: SiteToServerEnvelope, slot: str, sku: str, uom_code: str, qty: Decimal, code: str, badge: str | None
    ) -> None:
        """Post `qty` as `code`, first topping up the delivery's blocked receipt (103) it is drawn from."""
        balances = self._ledger.line_balances(env.po_number, sku, delivery_id=env.delivery_id)
        blocked = balances["103_net"] - balances["105_net"] - balances["124_net"] - balances["555_net"]
        key = f"{env.site_id}:{env.event_id}:{slot}"
        common = {
            "po_number": env.po_number,
            "delivery_id": env.delivery_id,
            "sku": sku,
            "uom_code": uom_code,
            "ts_utc": env.event_ts_utc,
            "counter_badge_id": badge,
            "source_envelope": (env.site_id, env.seq_no),
        }
        if blocked < qty:
            self._ledger.record_movement(
                event_id=f"{key}:103:{sku}", movement_code="103", qty_decimal=qty - blocked, **common
            )
        self._ledger.record_movement(event_id=f"{key}:{code}:{sku}", movement_code=code, qty_decimal=qty, **common)

    # -- what the site is told ----------------------------------------------------------------------

    def _delivery_state(self, delivery_id: str) -> str | None:
        """Held if any SKU of the delivery is held; released once every challenged SKU is released."""
        rows = self._conn.execute(
            "SELECT sku, outcome FROM blind_challenges WHERE delivery_id = ? ORDER BY rowid", (delivery_id,)
        ).fetchall()
        latest_by_sku = dict(rows)
        outcomes = set(latest_by_sku.values())
        if DISCREPANCY_HOLD in outcomes:
            return DISCREPANCY_HOLD
        return READY_FOR_SERVER_105 if outcomes == {READY_FOR_SERVER_105} else None

    def disposition(self, site_id: str, seq_no: int) -> ServerDisposition:
        row = self._conn.execute(
            "SELECT event_id, delivery_id, envelope_hash, outcome, reject_code, delivery_state "
            "FROM site_ingested_envelopes WHERE site_id = ? AND seq_no = ?",
            (site_id, seq_no),
        ).fetchone()
        if row is None:
            raise SubledgerInvariantError("UNKNOWN_SITE_ENVELOPE", f"No envelope {seq_no} recorded for {site_id}.")
        return ServerDisposition.mint(
            site_gateway_key=self._site_key,
            site_id=site_id,
            seq_no=seq_no,
            event_id=row[0],
            delivery_id=row[1],
            envelope_hash=row[2],
            outcome=row[3],
            reject_code=row[4],
            delivery_state=row[5],
        )

    def dead_letters(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT site_id, seq_no, event_id, delivery_id, reject_code, reject_detail, ingested_at_utc "
            "FROM site_ingested_envelopes WHERE outcome = ? ORDER BY site_id, seq_no",
            (ENVELOPE_REJECTED,),
        ).fetchall()
        keys = ("site_id", "seq_no", "event_id", "delivery_id", "reject_code", "reject_detail", "ingested_at_utc")
        return [dict(zip(keys, row, strict=True)) for row in rows]
