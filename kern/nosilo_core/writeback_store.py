"""Persistent audit/idempotency ledger for the writeback plane (SQLite, stdlib).

Real connectors (Odoo, etc.) already persist *records* in their own system of
record. What they do NOT persist on their own is the writeback plane's own
audit/idempotency bookkeeping - today a plain process-memory dict
(``applied_keys()`` / ``commit()`` / ``rollback()``) that is lost on restart,
letting the same ``idempotency_key`` re-apply after a crash or redeploy, and
destroying the data needed to roll a change back.

``SqliteAuditLedger`` is a drop-in replacement for that in-memory dict, shared
by ``InMemoryStore`` and any real connector's system-of-record wrapper (see
``src.connectors.odoo._ReorderRuleStore`` / ``_DraftPoStore``). It is optional
and additive: nothing that already worked without a ledger changes behavior.

Bitacora que solo agrega (plan ``specs/004-preflight``, 2026-11-19). La tabla ``applied``
es la de idempotencia: se pisa al reaplicar y se borra al deshacer, y por eso no sirve de
rastro. Ademas de ella, cada ``record()`` agrega un renglon ``aplicado`` y cada ``forget()``
que encuentra la clave agrega un renglon ``deshecho`` a ``eventos``, en la misma transaccion.
Cada renglon lleva la huella del anterior (:func:`_huella_evento`): alterar o borrar uno del
medio hace fallar :meth:`AppendOnlyJournal.verify_chain`. Dos disparadores de SQLite frenan un
``UPDATE`` o un ``DELETE`` sobre la tabla. Es evidencia de manipulacion, no imposibilidad:
quien controla el archivo puede reescribirlo entero. ``forget()`` no sabe quien deshace, asi
que su renglon sale sin autor; quien lo sabe lo anota en su propia :class:`AppendOnlyJournal`
(el cockpit, ``webapp/cockpit.py``).
"""

from __future__ import annotations

import hashlib
import json
import random
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from .state_machine import StateSnapshot
from .writeback import (
    ABSENT,
    STATE_APPLIED,
    STATE_CLAIMED,
    STATE_ROLLED_BACK,
    STATE_UNSEEN,
    WRITEBACK_MACHINE,
    AuditEntry,
    LeaseRevoked,
    NonceReplayDetected,
)

DEFAULT_PATH = "data/writeback_ledger.sqlite3"

TIPO_APLICADO = "aplicado"
TIPO_DESHECHO = "deshecho"
TIPOS_EVENTO = (TIPO_APLICADO, TIPO_DESHECHO)
#: La huella previa del primer renglon.
HUELLA_INICIAL = "0" * 64

_ESQUEMA_EVENTOS = (
    "CREATE TABLE IF NOT EXISTS eventos ("
    " seq INTEGER PRIMARY KEY,"
    " tipo TEXT NOT NULL,"
    " idempotency_key TEXT NOT NULL,"
    " target TEXT NOT NULL,"
    " actor TEXT NOT NULL,"
    " content_hash TEXT NOT NULL,"
    " at REAL NOT NULL,"
    " prev_hash TEXT NOT NULL,"
    " hash TEXT NOT NULL"
    ")",
    "CREATE TRIGGER IF NOT EXISTS eventos_sin_cambios BEFORE UPDATE ON eventos"
    " BEGIN SELECT RAISE(ABORT, 'la bitacora solo agrega'); END",
    "CREATE TRIGGER IF NOT EXISTS eventos_sin_borrar BEFORE DELETE ON eventos"
    " BEGIN SELECT RAISE(ABORT, 'la bitacora solo agrega'); END",
)


@dataclass(frozen=True)
class JournalEvent:
    """Un renglon de la bitacora: que paso, con que clave, quien, cuando y su lugar en la cadena."""

    seq: int
    tipo: str
    idempotency_key: str
    target: str
    actor: str
    content_hash: str
    at: float
    prev_hash: str
    hash: str


def _huella_evento(seq: int, tipo: str, key: str, target: str, actor: str, content_hash: str,
                   at: float, prev_hash: str) -> str:
    payload = json.dumps([seq, tipo, key, target, actor, content_hash, at, prev_hash],
                         ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _is_sqlite_busy(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _open_sqlite(path: str) -> sqlite3.Connection:
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30.0, isolation_level=None, check_same_thread=False)
    conn.execute("PRAGMA busy_timeout=30000")
    if path != ":memory:":
        deadline = time.monotonic() + 10.0
        while True:
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                break
            except sqlite3.OperationalError as exc:
                if not _is_sqlite_busy(exc) or time.monotonic() >= deadline:
                    conn.close()
                    raise
                time.sleep(random.uniform(0.005, 0.025))
    return conn


@contextmanager
def _sqlite_tx(conn: sqlite3.Connection, lock: threading.RLock | None = None) -> Iterator[None]:
    """Immediate-write SQLite transaction compatible with ``isolation_level=None``."""
    ctx_lock = lock if lock is not None else _NULL_LOCK
    with ctx_lock:
        if conn.in_transaction:
            yield
            return
        deadline = time.monotonic() + 30.0
        while True:
            try:
                conn.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                if not _is_sqlite_busy(exc) or time.monotonic() >= deadline:
                    raise
                time.sleep(random.uniform(0.005, 0.025))
        try:
            yield
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        if conn.in_transaction:
            conn.execute("COMMIT")


class _NullLock:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *_exc: object) -> None:
        return None


_NULL_LOCK = _NullLock()

open_sqlite = _open_sqlite
sqlite_tx = _sqlite_tx


class AppendOnlyJournal:
    """Una tabla ``eventos`` que solo agrega, encadenada por huella.

    Se abre sobre una ruta (y entonces cierra su conexion) o sobre la conexion de otro
    (``SqliteAuditLedger``), y en ese caso escribe dentro de la transaccion de quien la llama.
    """

    def __init__(self, path_or_conn: str | Path | sqlite3.Connection, *, lock: threading.RLock | None = None) -> None:
        self._lock = lock or threading.RLock()
        if isinstance(path_or_conn, sqlite3.Connection):
            self._conn, self._propia = path_or_conn, False
        else:
            path = str(path_or_conn)
            self._conn, self._propia = _open_sqlite(path), True
        with _sqlite_tx(self._conn, self._lock):
            for sentencia in _ESQUEMA_EVENTOS:
                self._conn.execute(sentencia)

    def append(self, tipo: str, idempotency_key: str, *, target: str = "", actor: str = "",
               content_hash: str = "", at: float | None = None) -> JournalEvent:
        """Agrega un renglon. Si no hay transaccion abierta, abre una inmediata y la confirma."""
        if tipo not in TIPOS_EVENTO:
            raise ValueError(f"tipo de evento desconocido: {tipo!r}; conocidos: {TIPOS_EVENTO}")
        with _sqlite_tx(self._conn, self._lock):
            ultimo = self._conn.execute("SELECT seq, hash FROM eventos ORDER BY seq DESC LIMIT 1").fetchone()
            seq, previa = (ultimo[0] + 1, ultimo[1]) if ultimo else (1, HUELLA_INICIAL)
            momento = time.time() if at is None else float(at)
            huella = _huella_evento(seq, tipo, idempotency_key, target, actor, content_hash, momento, previa)
            self._conn.execute(
                "INSERT INTO eventos (seq, tipo, idempotency_key, target, actor, content_hash, at, prev_hash, hash)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (seq, tipo, idempotency_key, target, actor, content_hash, momento, previa, huella),
            )
        return JournalEvent(seq, tipo, idempotency_key, target, actor, content_hash, momento, previa, huella)

    def reservar(self) -> None:
        """Toma la escritura antes de un paso irreversible (``BEGIN IMMEDIATE``).

        Los renglones que se agreguen despues quedan en esta transaccion hasta ``confirmar()``;
        ``descartar()`` los deshace. Si la bitacora esta tomada por otro o no se puede escribir,
        falla aca, antes del paso irreversible, y no despues.
        """
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")

    def confirmar(self) -> None:
        with self._lock:
            if self._conn.in_transaction:
                self._conn.execute("COMMIT")

    def descartar(self) -> None:
        """Deshace lo agregado desde ``reservar()``. Sin transaccion abierta, no hace nada."""
        with self._lock:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")

    def events(self) -> list[JournalEvent]:
        with self._lock:
            filas = self._conn.execute(
                "SELECT seq, tipo, idempotency_key, target, actor, content_hash, at, prev_hash, hash"
                " FROM eventos ORDER BY seq"
            ).fetchall()
        return [JournalEvent(*fila) for fila in filas]

    def verify_chain(self) -> list[str]:
        """Lo que no cierra en la cadena, renglon por renglon. Vacia: la cadena cierra."""
        problemas: list[str] = []
        previa, esperado = HUELLA_INICIAL, 1
        for evento in self.events():
            if evento.seq != esperado:
                problemas.append(f"renglon {evento.seq}: falta el renglon {esperado}")
            if evento.prev_hash != previa:
                problemas.append(f"renglon {evento.seq}: no apunta a la huella del renglon anterior")
            calculada = _huella_evento(evento.seq, evento.tipo, evento.idempotency_key, evento.target,
                                       evento.actor, evento.content_hash, evento.at, evento.prev_hash)
            if calculada != evento.hash:
                problemas.append(f"renglon {evento.seq}: su contenido no coincide con su huella")
            previa, esperado = evento.hash, evento.seq + 1
        return problemas

    def close(self) -> None:
        if self._propia:
            self._conn.close()

# How long a claim() may sit unrecorded before a fresh claim() is allowed to steal
# it. Bounds how long a hard crash (SIGKILL/OOM-kill/power loss - anything that
# skips apply()'s except/release()) can strand an idempotency_key: without this, an
# orphaned claims row would block every future retry of that key forever. Set well
# above any realistic single commit() duration (OdooClient's own socket timeout is
# 30s per RPC call, and a multi-supplier draft-PO commit() makes several) so a claim
# is never stolen out from under a caller that is still genuinely working.
CLAIM_STALE_SECONDS = 300.0

_ABSENT_MARKER = {"__writeback_absent__": True}


def _to_json_safe(value: object) -> object:
    return _ABSENT_MARKER if value is ABSENT else value


def _from_json_safe(value: object) -> object:
    return ABSENT if isinstance(value, dict) and value.get("__writeback_absent__") else value


class SqliteAuditLedger:
    """Persists applied ``AuditEntry`` rows keyed by ``idempotency_key``.

    Pass ``:memory:`` for a ledger that behaves like the old in-memory dict but
    still exercises the same code path (useful in tests). Pass a real file path
    (the default) for a ledger that survives a process restart.
    """

    def __init__(self, path: str | Path = DEFAULT_PATH) -> None:
        self._path = str(path)
        self._lock = threading.RLock()
        self._conn = _open_sqlite(self._path)
        with _sqlite_tx(self._conn, self._lock):
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS applied ("
                " idempotency_key TEXT PRIMARY KEY,"
                " target TEXT NOT NULL,"
                " approved_by TEXT NOT NULL,"
                " restore_json TEXT NOT NULL,"
                " applied_at REAL NOT NULL,"
                " applied_json TEXT NOT NULL DEFAULT '[]'"
                ")"
            )
            applied_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(applied)").fetchall()}
            if "applied_json" not in applied_cols:
                self._conn.execute("ALTER TABLE applied ADD COLUMN applied_json TEXT NOT NULL DEFAULT '[]'")
            # In-flight (claimed but not yet recorded) keys. Kept in its own table -
            # never queried by applied_keys()/get() - so a claim in progress is invisible
            # to every existing reader, exactly as an unfinished commit() was before
            # claim() existed (e.g. rollback() on a key that hasn't finished applying
            # still cleanly raises KeyError instead of seeing a half-written row).
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS claims ("
                " idempotency_key TEXT PRIMARY KEY,"
                " claimed_at REAL NOT NULL,"
                " fencing_token INTEGER NOT NULL DEFAULT 0"
                ")"
            )
            claim_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(claims)").fetchall()}
            if "fencing_token" not in claim_cols:
                self._conn.execute("ALTER TABLE claims ADD COLUMN fencing_token INTEGER NOT NULL DEFAULT 0")
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS fencing_counter ("
                " id INTEGER PRIMARY KEY CHECK (id = 1),"
                " next_token INTEGER NOT NULL"
                ")"
            )
            self._conn.execute("INSERT OR IGNORE INTO fencing_counter (id, next_token) VALUES (1, 1)")
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS used_nonces ("
                " nonce TEXT PRIMARY KEY,"
                " used_at REAL NOT NULL,"
                " expires_at REAL NOT NULL"
                ")"
            )
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_used_nonces_expires ON used_nonces (expires_at)")
        # La bitacora vive en el mismo archivo y escribe en la misma transaccion que applied.
        self._journal = AppendOnlyJournal(self._conn, lock=self._lock)

    def applied_keys(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute("SELECT idempotency_key FROM applied").fetchall()
        return {r[0] for r in rows}

    def claim_fenced(
        self,
        idempotency_key: str,
        *,
        now: float | None = None,
        stale_after: float = CLAIM_STALE_SECONDS,
    ) -> int | None:
        """Atomically reserve ``idempotency_key`` and return a monotonic fencing token.

        Returns ``None`` if the key is already recorded in ``applied`` or held by a
        non-stale active claim. Stealing a claim older than ``stale_after`` assigns a
        strictly higher ``fencing_token`` so any late worker still holding the previous
        token is rejected on ``release_fenced()`` and ``record_fenced()``.
        """
        now_val = time.time() if now is None else float(now)
        stale_before = now_val - float(stale_after)
        with _sqlite_tx(self._conn, self._lock):
            if self._conn.execute(
                "SELECT 1 FROM applied WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone() is not None:
                return None
            existing = self._conn.execute(
                "SELECT claimed_at FROM claims WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            if existing is not None and float(existing[0]) > stale_before:
                return None
            self._conn.execute("UPDATE fencing_counter SET next_token = next_token + 1 WHERE id = 1")
            next_row = self._conn.execute("SELECT next_token FROM fencing_counter WHERE id = 1").fetchone()
            token = int(next_row[0]) - 1
            self._conn.execute(
                "INSERT INTO claims (idempotency_key, claimed_at, fencing_token) VALUES (?, ?, ?)"
                " ON CONFLICT(idempotency_key) DO UPDATE SET"
                " claimed_at = excluded.claimed_at,"
                " fencing_token = excluded.fencing_token",
                (idempotency_key, now_val, token),
            )
            return token

    def claim(self, idempotency_key: str, *, now: float | None = None) -> bool:
        """Atomically reserve ``idempotency_key`` (bool wrapper over ``claim_fenced``)."""
        return self.claim_fenced(idempotency_key, now=now) is not None

    def claim_token(self, idempotency_key: str) -> int | None:
        """Return the current fencing token for an active claim, or ``None``."""
        with self._lock:
            row = self._conn.execute(
                "SELECT fencing_token FROM claims WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
        return int(row[0]) if row is not None else None

    def release_fenced(self, idempotency_key: str, fencing_token: int) -> bool:
        """Release ``idempotency_key`` only if ``fencing_token`` still matches the active claim."""
        with _sqlite_tx(self._conn, self._lock):
            cur = self._conn.execute(
                "DELETE FROM claims WHERE idempotency_key = ? AND fencing_token = ?",
                (idempotency_key, int(fencing_token)),
            )
            return cur.rowcount == 1

    def release(self, idempotency_key: str) -> None:
        """Release a claim that will NOT be followed by ``record()`` (unconditional legacy path)."""
        with _sqlite_tx(self._conn, self._lock):
            self._conn.execute("DELETE FROM claims WHERE idempotency_key = ?", (idempotency_key,))

    def nonce_used(self, nonce: str) -> bool:
        with self._lock:
            return (
                self._conn.execute("SELECT 1 FROM used_nonces WHERE nonce = ?", (nonce,)).fetchone()
                is not None
            )

    def consume_nonce(self, nonce: str, *, expires_at: float, now: float | None = None) -> bool:
        now_val = time.time() if now is None else float(now)
        with _sqlite_tx(self._conn, self._lock):
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO used_nonces (nonce, used_at, expires_at) VALUES (?, ?, ?)",
                (nonce, now_val, float(expires_at)),
            )
            return cur.rowcount == 1

    def record_fenced(
        self,
        entry: AuditEntry,
        fencing_token: int,
        *,
        nonce: str | None = None,
        nonce_expires_at: float | None = None,
        applied_at: float | None = None,
    ) -> None:
        """Persist ``entry`` only if ``fencing_token`` owns the active claim (and consume ``nonce``)."""
        applied_val = time.time() if applied_at is None else float(applied_at)
        safe_restore = [[eid, fld, _to_json_safe(val)] for eid, fld, val in entry.restore]
        safe_applied = [[eid, fld, _to_json_safe(val)] for eid, fld, val in entry.applied]
        with _sqlite_tx(self._conn, self._lock):
            claim_row = self._conn.execute(
                "SELECT fencing_token FROM claims WHERE idempotency_key = ?", (entry.idempotency_key,)
            ).fetchone()
            if claim_row is None or int(claim_row[0]) != int(fencing_token):
                raise LeaseRevoked(
                    f"lease lost for {entry.idempotency_key!r} (held token {fencing_token}, "
                    f"active token {claim_row[0] if claim_row is not None else None})"
                )
            if nonce:
                exp_val = float(nonce_expires_at) if nonce_expires_at is not None else (applied_val + 120.0)
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO used_nonces (nonce, used_at, expires_at) VALUES (?, ?, ?)",
                    (nonce, applied_val, exp_val),
                )
                if cur.rowcount == 0:
                    raise NonceReplayDetected(f"approval nonce {nonce!r} was already consumed")
            self._conn.execute(
                "INSERT OR REPLACE INTO applied"
                " (idempotency_key, target, approved_by, restore_json, applied_at, applied_json)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    entry.idempotency_key,
                    entry.target,
                    entry.approved_by,
                    json.dumps(safe_restore),
                    applied_val,
                    json.dumps(safe_applied),
                ),
            )
            self._journal.append(
                TIPO_APLICADO,
                entry.idempotency_key,
                target=entry.target,
                actor=entry.approved_by,
                at=applied_val,
            )
            self._conn.execute(
                "DELETE FROM claims WHERE idempotency_key = ? AND fencing_token = ?",
                (entry.idempotency_key, int(fencing_token)),
            )

    def record(self, entry: AuditEntry, *, applied_at: float | None = None) -> None:
        """Persist ``entry``. ``applied_at`` defaults to the real clock."""
        applied_val = time.time() if applied_at is None else float(applied_at)
        safe_restore = [[eid, fld, _to_json_safe(val)] for eid, fld, val in entry.restore]
        safe_applied = [[eid, fld, _to_json_safe(val)] for eid, fld, val in entry.applied]
        with _sqlite_tx(self._conn, self._lock):
            self._conn.execute(
                "INSERT OR REPLACE INTO applied"
                " (idempotency_key, target, approved_by, restore_json, applied_at, applied_json)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    entry.idempotency_key,
                    entry.target,
                    entry.approved_by,
                    json.dumps(safe_restore),
                    applied_val,
                    json.dumps(safe_applied),
                ),
            )
            # Ya con la escritura tomada por el INSERT: el renglon entra en la misma transaccion.
            self._journal.append(
                TIPO_APLICADO,
                entry.idempotency_key,
                target=entry.target,
                actor=entry.approved_by,
                at=applied_val,
            )
            self._conn.execute("DELETE FROM claims WHERE idempotency_key = ?", (entry.idempotency_key,))

    def get(self, idempotency_key: str) -> AuditEntry | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT idempotency_key, target, approved_by, restore_json, applied_json"
                " FROM applied WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        if row is None:
            return None
        key, target, approved_by, restore_json, applied_json = row
        restore = tuple((eid, fld, _from_json_safe(val)) for eid, fld, val in json.loads(restore_json))
        applied = tuple((eid, fld, _from_json_safe(val)) for eid, fld, val in json.loads(applied_json or "[]"))
        return AuditEntry(key, target, approved_by, restore, applied=applied)

    def forget(self, idempotency_key: str) -> None:
        """Libera la clave (un rollback). Si estaba aplicada, deja el renglon ``deshecho`` en la
        misma transaccion: el rastro no se va con la fila de idempotencia."""
        with _sqlite_tx(self._conn, self._lock):
            fila = self._conn.execute(
                "DELETE FROM applied WHERE idempotency_key = ? RETURNING target", (idempotency_key,)
            ).fetchone()
            if fila is not None:
                self._journal.append(TIPO_DESHECHO, idempotency_key, target=fila[0])

    def events(self) -> list[JournalEvent]:
        """Los renglones de la bitacora, en orden: cada aplicar y cada deshacer."""
        return self._journal.events()

    def verify_chain(self) -> list[str]:
        """Lo que no cierra en la cadena de la bitacora. Vacia: cierra."""
        return self._journal.verify_chain()

    def status_snapshot(self, idempotency_key: str, *, now: float | None = None) -> StateSnapshot:
        """Inspect canonical writeback state across ``applied``, ``claims``, and ``eventos``."""
        moment = time.time() if now is None else now
        with self._lock:
            if self._conn.execute(
                "SELECT 1 FROM applied WHERE idempotency_key = ? LIMIT 1", (idempotency_key,)
            ).fetchone() is not None:
                return WRITEBACK_MACHINE.snapshot(STATE_APPLIED)
            claim_row = self._conn.execute(
                "SELECT claimed_at FROM claims WHERE idempotency_key = ? LIMIT 1", (idempotency_key,)
            ).fetchone()
            if claim_row is not None and (moment - float(claim_row[0])) < CLAIM_STALE_SECONDS:
                return WRITEBACK_MACHINE.snapshot(STATE_CLAIMED)
            last_evt = self._conn.execute(
                "SELECT tipo FROM eventos WHERE idempotency_key = ? ORDER BY seq DESC LIMIT 1",
                (idempotency_key,),
            ).fetchone()
        if last_evt is not None and last_evt[0] == TIPO_DESHECHO:
            return WRITEBACK_MACHINE.snapshot(STATE_ROLLED_BACK)
        return WRITEBACK_MACHINE.snapshot(STATE_UNSEEN)

    def close(self) -> None:
        with self._lock:
            self._conn.close()
