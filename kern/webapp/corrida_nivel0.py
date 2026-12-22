"""Self-serve pay-per-run Level-0 forensic audit ("Corrida Unica Nivel 0", USD 99).

Closes the gap between ``gratis`` (USD 0, 1 file, watermark) and
``diagnostico-arranque`` (USD 1,500-2,500, 2-week assisted sprint) by exposing
``scripts/trunk_demo.py`` over HTTP with a strict fail-closed payment gate:

1. Upload cold CSVs (``stock`` + ``demand``, plus optional ``receipts``,
   ``space``, ``agreed_prices``) or run the bundled sample dataset.
2. Run deterministic Level-0 evaluation (0 LLMs on numbers, 0 ERP writes,
   honest ``NOT_EVALUABLE`` degradation) in an ephemeral temp directory; raw
   uploaded CSVs are discarded as soon as the bundle is computed.
3. Persist a watermarked preview summary (laws, missing columns, NEG_L0 status,
   ``sha256_report``) and lock the 4 output artifacts behind ``402`` until a
   verified Stripe Checkout payment (or authenticated operator unlock) flips the
   SQLite state machine to ``paid_unlocked``.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from nosilo_core.state_machine import StateMachineSpec, StateSnapshot  # noqa: E402
from src.negotiation.contracts import DataFencingViolation  # noqa: E402
from webapp import security  # noqa: E402
from webapp import trunk_demo_bundle as trunk_demo  # noqa: E402
from webapp.billing import create_checkout_session  # noqa: E402

RUN_ID_PREFIX = "c0_"
_RUN_ID_RE = re.compile(r"^c0_[A-Za-z0-9_-]{8,64}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

STATUS_PREVIEW = "preview_ready"
STATUS_UNLOCKED = "paid_unlocked"
STATUS_EXPIRED = "expired"

CORRIDA_NIVEL0_MACHINE = StateMachineSpec(
    name="corrida_nivel0",
    states=(STATUS_PREVIEW, STATUS_UNLOCKED, STATUS_EXPIRED),
    initial=STATUS_PREVIEW,
    transitions={
        STATUS_PREVIEW: (STATUS_UNLOCKED, STATUS_EXPIRED),
        STATUS_UNLOCKED: (STATUS_EXPIRED,),
        STATUS_EXPIRED: (),
    },
    terminal=frozenset({STATUS_EXPIRED}),
    actions={
        "unlock": ((STATUS_PREVIEW,), STATUS_UNLOCKED),
        "expire": ((STATUS_PREVIEW, STATUS_UNLOCKED), STATUS_EXPIRED),
    },
)

PREVIEW_TTL_SECONDS = 72 * 3600
UNLOCKED_TTL_SECONDS = 30 * 24 * 3600
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_CSV_ROWS = 50_000
MAX_CORRIDA_RUNS = 500

ALLOWED_ARTIFACTS: dict[str, tuple[str, str]] = {
    "html": ("trunk_demo.html", "text/html; charset=utf-8"),
    "md": ("trunk_demo.md", "text/markdown; charset=utf-8"),
    "json": ("trunk_demo.json", "application/json; charset=utf-8"),
    "events": ("events.jsonl", "application/x-ndjson; charset=utf-8"),
}

SAMPLE_STOCK_FILE = _REPO_ROOT / "data" / "sample_stock_snapshot.csv"
SAMPLE_DEMAND_FILE = _REPO_ROOT / "data" / "sample_pricing.csv"
SAMPLE_RECEIPTS_FILE = _REPO_ROOT / "data" / "sample_receipts_portfolio.csv"

CORRIDA_DB_PATH = (
    os.environ.get("LINCHPIN_CORRIDA_N0_DB_PATH", "").strip()
    or str(_REPO_ROOT / "webapp" / "_corrida_n0_state" / "corrida_nivel0.sqlite3")
)
CORRIDA_OUTPUT_DIR = Path(
    os.environ.get("LINCHPIN_CORRIDA_N0_OUTPUT_DIR", "").strip()
    or (_REPO_ROOT / "deliverables" / "corrida_n0")
)

_CORRIDA_STORE: CorridaNivel0Store | None = None

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS corridas (
    run_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    email TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    n_skus INTEGER NOT NULL,
    sha256_report TEXT NOT NULL,
    head_hash TEXT NOT NULL,
    passed_laws INTEGER NOT NULL,
    violated_laws INTEGER NOT NULL,
    unevaluable_laws INTEGER NOT NULL,
    summary_json TEXT NOT NULL,
    artifacts_dir TEXT NOT NULL,
    payment_ref TEXT,
    unlocked_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_corridas_payment_ref
    ON corridas(payment_ref) WHERE payment_ref IS NOT NULL;
"""


@dataclass(frozen=True)
class CorridaRecord:
    """Persisted metadata for one Level-0 pay-per-run audit."""

    run_id: str
    status: str
    email: str
    created_at: float
    expires_at: float
    n_skus: int
    sha256_report: str
    head_hash: str
    passed_laws: int
    violated_laws: int
    unevaluable_laws: int
    summary: dict[str, Any]
    artifacts_dir: str
    payment_ref: str | None = None
    unlocked_at: float | None = None

    def lifecycle(self) -> StateSnapshot:
        """Canonical state snapshot for UX/DX/AX."""
        return CORRIDA_NIVEL0_MACHINE.snapshot(self.status)


def _row_to_record(row: sqlite3.Row) -> CorridaRecord:
    return CorridaRecord(
        run_id=row["run_id"],
        status=row["status"],
        email=row["email"],
        created_at=float(row["created_at"]),
        expires_at=float(row["expires_at"]),
        n_skus=int(row["n_skus"]),
        sha256_report=row["sha256_report"],
        head_hash=row["head_hash"],
        passed_laws=int(row["passed_laws"]),
        violated_laws=int(row["violated_laws"]),
        unevaluable_laws=int(row["unevaluable_laws"]),
        summary=json.loads(row["summary_json"]),
        artifacts_dir=row["artifacts_dir"],
        payment_ref=row["payment_ref"],
        unlocked_at=float(row["unlocked_at"]) if row["unlocked_at"] is not None else None,
    )


def _remove_artifacts_dir(path_str: str) -> None:
    if not path_str:
        return
    try:
        shutil.rmtree(path_str, ignore_errors=True)
    except OSError:
        pass


class CorridaNivel0Store:
    """Thread-safe SQLite store backing Level-0 preview and payment unlock."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        raw = str(db_path)
        if raw != ":memory:":
            Path(raw).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(raw, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        if raw != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA_SQL)
        self._conn.commit()

    def _prune_locked(self, now: float) -> None:
        expired = self._conn.execute(
            "SELECT run_id, artifacts_dir FROM corridas WHERE expires_at < ?",
            (now,),
        ).fetchall()
        for row in expired:
            _remove_artifacts_dir(row["artifacts_dir"])
        if expired:
            self._conn.execute("DELETE FROM corridas WHERE expires_at < ?", (now,))

        overflow = self._conn.execute(
            "SELECT run_id, artifacts_dir FROM corridas WHERE status = ? "
            "ORDER BY created_at DESC LIMIT -1 OFFSET ?",
            (STATUS_PREVIEW, MAX_CORRIDA_RUNS),
        ).fetchall()
        for row in overflow:
            _remove_artifacts_dir(row["artifacts_dir"])
            self._conn.execute("DELETE FROM corridas WHERE run_id = ?", (row["run_id"],))

    def create_preview(
        self,
        *,
        run_id: str,
        email: str,
        n_skus: int,
        sha256_report: str,
        head_hash: str,
        passed_laws: int,
        violated_laws: int,
        unevaluable_laws: int,
        summary: dict[str, Any],
        artifacts_dir: str,
        now: float | None = None,
    ) -> CorridaRecord:
        ts = time.time() if now is None else float(now)
        expires_at = ts + PREVIEW_TTL_SECONDS
        summary_json = json.dumps(summary, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._prune_locked(ts)
            self._conn.execute(
                """
                INSERT INTO corridas (
                    run_id, status, email, created_at, expires_at, n_skus,
                    sha256_report, head_hash, passed_laws, violated_laws,
                    unevaluable_laws, summary_json, artifacts_dir
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    STATUS_PREVIEW,
                    email,
                    ts,
                    expires_at,
                    n_skus,
                    sha256_report,
                    head_hash,
                    passed_laws,
                    violated_laws,
                    unevaluable_laws,
                    summary_json,
                    artifacts_dir,
                ),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM corridas WHERE run_id = ?", (run_id,)).fetchone()
            assert row is not None
            return _row_to_record(row)

    def get(self, run_id: str, *, now: float | None = None) -> CorridaRecord | None:
        ts = time.time() if now is None else float(now)
        with self._lock:
            row = self._conn.execute("SELECT * FROM corridas WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                return None
            rec = _row_to_record(row)
            if rec.status == STATUS_EXPIRED or ts > rec.expires_at:
                _remove_artifacts_dir(rec.artifacts_dir)
                self._conn.execute(
                    "UPDATE corridas SET status = ? WHERE run_id = ?",
                    (STATUS_EXPIRED, run_id),
                )
                self._conn.commit()
                return None
            return rec

    def unlock_for_payment(
        self,
        run_id: str,
        payment_ref: str,
        *,
        now: float | None = None,
    ) -> tuple[str, CorridaRecord | None]:
        """Atomically transition ``preview_ready`` -> ``paid_unlocked`` once per payment_ref."""
        clean_ref = payment_ref.strip()
        if not clean_ref:
            raise ValueError("payment_ref must be non-empty")
        ts = time.time() if now is None else float(now)
        with self._lock:
            row = self._conn.execute("SELECT * FROM corridas WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                return "not_found", None
            rec = _row_to_record(row)
            if rec.status == STATUS_EXPIRED or ts > rec.expires_at:
                _remove_artifacts_dir(rec.artifacts_dir)
                self._conn.execute(
                    "UPDATE corridas SET status = ? WHERE run_id = ?",
                    (STATUS_EXPIRED, run_id),
                )
                self._conn.commit()
                return "not_found", None
            if rec.status == STATUS_UNLOCKED:
                return "already_unlocked", rec

            other = self._conn.execute(
                "SELECT run_id FROM corridas WHERE payment_ref = ? AND run_id != ?",
                (clean_ref, run_id),
            ).fetchone()
            if other is not None:
                return "payment_ref_used", None

            new_expires = max(rec.expires_at, ts + UNLOCKED_TTL_SECONDS)
            try:
                self._conn.execute(
                    """
                    UPDATE corridas
                    SET status = ?, payment_ref = ?, unlocked_at = ?, expires_at = ?
                    WHERE run_id = ?
                    """,
                    (STATUS_UNLOCKED, clean_ref, ts, new_expires, run_id),
                )
                self._conn.commit()
            except sqlite3.IntegrityError:
                return "payment_ref_used", None
            updated = self._conn.execute("SELECT * FROM corridas WHERE run_id = ?", (run_id,)).fetchone()
            assert updated is not None
            return "unlocked", _row_to_record(updated)


def _get_corrida_store() -> CorridaNivel0Store:
    global _CORRIDA_STORE
    if _CORRIDA_STORE is None:
        _CORRIDA_STORE = CorridaNivel0Store(CORRIDA_DB_PATH)
    return _CORRIDA_STORE


def _validate_run_id(run_id: str) -> str:
    if not _RUN_ID_RE.match(run_id or ""):
        raise HTTPException(status_code=404, detail="corrida no encontrada")
    return run_id


def _validate_email(raw_email: str) -> str:
    addr = (raw_email or "").strip().lower()
    if not addr or len(addr) > 254 or not _EMAIL_RE.match(addr):
        raise HTTPException(status_code=400, detail="email invalido")
    return addr


def _safe_csv_basename(filename: str) -> str:
    raw = (filename or "").replace("\\", "/")
    name = os.path.basename(raw)
    if not name or name in (".", "..") or not name.lower().endswith(".csv"):
        raise HTTPException(status_code=400, detail="solo se aceptan archivos .csv validos")
    return name


async def _read_csv_upload(upload: UploadFile | None, label: str) -> tuple[str, bytes] | None:
    if upload is None or not upload.filename:
        return None
    safe_name = _safe_csv_basename(upload.filename)
    data = await upload.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"{label}: archivo supera el limite de {MAX_UPLOAD_BYTES} bytes",
        )
    if not data.strip():
        raise HTTPException(status_code=400, detail=f"{label}: archivo vacio")
    text = data.decode("utf-8-sig", errors="replace")
    reader = csv.reader(io.StringIO(text))
    row_count = sum(1 for idx, _ in enumerate(reader) if idx > 0)
    if row_count > MAX_CSV_ROWS:
        raise HTTPException(
            status_code=413,
            detail=f"{label}: excede el tope de {MAX_CSV_ROWS} filas por corrida",
        )
    return safe_name, data


def build_corrida_checkout(run_id: str, email: str, sku_count: int) -> dict[str, Any]:
    """Build payment URL bound to ``run_id`` via ``client_reference_id`` (Stripe) or mailto."""
    session = create_checkout_session("corrida-unica-nivel-0", sku_count=sku_count)
    url = str(session["checkout_url"])
    kind = str(session["checkout_kind"])

    if kind == "stripe":
        parts = urllib.parse.urlsplit(url)
        params = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
        params["client_reference_id"] = run_id
        params["prefilled_email"] = email
        url = urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(params), parts.fragment)
        )
    else:
        body = (
            f"Solicito desbloqueo de Corrida Unica Nivel 0 (USD 99).\n"
            f"run_id: {run_id}\nemail: {email}\nskus: {sku_count}"
        )
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}body={urllib.parse.quote(body)}"

    return {
        "offer_slug": "corrida-unica-nivel-0",
        "price": session["offer"].price,
        "kind": kind,
        "url": url,
    }


def _download_links(run_id: str) -> dict[str, str]:
    return {
        artifact: f"/api/corrida-nivel-0/{run_id}/download/{artifact}"
        for artifact in ALLOWED_ARTIFACTS
    }


def _build_preview_summary(report: dict[str, Any]) -> dict[str, Any]:
    pd = report["primary_dossier"]
    audit = report.get("level0_negotiation_audit")
    audit_rows = []
    if audit:
        audit_rows = [
            {
                "name": a["name"],
                "status": a["status"],
                "evaluated": bool(a["evaluated"]),
                "finding_count": int(a["finding_count"]),
                "reason": a.get("reason") or "",
            }
            for a in audit.get("assertions", [])
        ]
    return {
        "mode": report["mode"],
        "timestamp_utc": report["timestamp_utc"],
        "source_files": list(report["source_files"]),
        "n_skus": int(report["n_skus"]),
        "guided_status": pd["guided_status"],
        "conservation_delta_e6": int(pd["conservation_delta_e6"]),
        "sha256_report": report["sha256_report"],
        "head_hash": report["event_stream"]["head_hash"],
        "verdicts": [
            {
                "law_id": v["law_id"],
                "status": v["status"],
                "evidence_chip": v["evidence_chip"],
                "missing_columns": list(v["missing_columns"]),
                "risk_if_skipped": v["risk_if_skipped"],
            }
            for v in pd["verdicts"]
        ],
        "negotiation_audit": audit_rows,
    }


def _serialize_run_response(rec: CorridaRecord) -> dict[str, Any]:
    unlocked = rec.status == STATUS_UNLOCKED
    return {
        "run_id": rec.run_id,
        "status": rec.status,
        "lifecycle": rec.lifecycle().to_dict(),
        "preview_watermark": not unlocked,
        "downloads_unlocked": unlocked,
        "n_skus": rec.n_skus,
        "sha256_report": rec.sha256_report,
        "head_hash": rec.head_hash,
        "laws_counts": {
            "passed": rec.passed_laws,
            "violated": rec.violated_laws,
            "not_evaluable": rec.unevaluable_laws,
        },
        "summary": rec.summary,
        "checkout": None if unlocked else build_corrida_checkout(rec.run_id, rec.email, rec.n_skus),
        "downloads": _download_links(rec.run_id) if unlocked else {},
    }


def execute_corrida_preview(
    *,
    email: str,
    use_sample: bool,
    uploads: dict[str, tuple[str, bytes] | None],
) -> CorridaRecord:
    """Run ``trunk_demo.build_cold_csv_bundle`` offline and persist locked outputs."""
    run_id = f"{RUN_ID_PREFIX}{secrets.token_urlsafe(12)}"
    timestamp_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    out_dir = CORRIDA_OUTPUT_DIR / run_id

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            if use_sample:
                stock_path = SAMPLE_STOCK_FILE
                demand_path = SAMPLE_DEMAND_FILE
                receipts_path: Path | None = SAMPLE_RECEIPTS_FILE if SAMPLE_RECEIPTS_FILE.is_file() else None
                space_path: Path | None = None
                agreed_path: Path | None = None
            else:
                stock_entry = uploads.get("stock")
                demand_entry = uploads.get("demand")
                if stock_entry is None or demand_entry is None:
                    raise HTTPException(
                        status_code=400,
                        detail="debes subir stock.csv y demand.csv o marcar use_sample",
                    )

                def _stage(slot: str, entry: tuple[str, bytes] | None) -> Path | None:
                    if entry is None:
                        return None
                    name, content = entry
                    target = tmp_path / f"{slot}_{name}"
                    target.write_bytes(content)
                    return target

                stock_path = _stage("stock", stock_entry)  # type: ignore[assignment]
                demand_path = _stage("demand", demand_entry)  # type: ignore[assignment]
                receipts_path = _stage("receipts", uploads.get("receipts"))
                space_path = _stage("space", uploads.get("space"))
                agreed_path = _stage("agreed_prices", uploads.get("agreed_prices"))

            report, envelopes, vault = trunk_demo.build_cold_csv_bundle(
                stock_csv=stock_path,
                demand_csv=demand_path,
                receipts_csv=receipts_path,
                space_csv=space_path,
                agreed_prices_csv=agreed_path,
                timestamp_utc=timestamp_utc,
                tenant_id=f"corrida-n0:{run_id}",
            )
            trunk_demo.write_trunk_demo_outputs(out_dir, report, envelopes, vault=vault)
    except HTTPException:
        _remove_artifacts_dir(str(out_dir))
        raise
    except (ValueError, FileNotFoundError, DataFencingViolation, UnicodeDecodeError) as exc:
        _remove_artifacts_dir(str(out_dir))
        raise HTTPException(status_code=400, detail=f"no se pudo procesar la corrida: {exc}") from exc

    pd = report["primary_dossier"]
    violated = len(pd["violated_laws"])
    unevaluable = len(pd["unevaluable_laws"])
    passed = max(len(pd["verdicts"]) - violated - unevaluable, 0)
    summary = _build_preview_summary(report)

    return _get_corrida_store().create_preview(
        run_id=run_id,
        email=email,
        n_skus=int(report["n_skus"]),
        sha256_report=str(report["sha256_report"]),
        head_hash=str(report["event_stream"]["head_hash"]),
        passed_laws=passed,
        violated_laws=violated,
        unevaluable_laws=unevaluable,
        summary=summary,
        artifacts_dir=str(out_dir),
    )


def render_corrida_page_html() -> str:
    """Self-contained dark-theme UI for ``GET /corrida-nivel-0``."""
    return """<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Corrida Unica Nivel 0 (USD 99) - Kern</title>
<link rel="icon" href="data:,">
<style>
  :root{
    --ink:#080b11; --panel:#111722; --panel-2:#0f141d;
    --line:#1e2733; --line-2:#283341;
    --txt:#e7eef6; --txt-2:#c4cfdb; --muted:#9aa7b6; --faint:#5e6b7a;
    --accent:#4fd1c5; --accent-bright:#5eead4; --accent-soft:rgba(79,209,197,.14); --accent-bd:rgba(79,209,197,.45);
    --warn:#ffb545; --bad:#f0564a; --ok:#3fb950;
    --mono:ui-monospace,SFMono-Regular,Menlo,monospace;
    --sans:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--ink);color:var(--txt);font-family:var(--sans);font-size:15px;line-height:1.5}
  a{color:var(--accent-bright);text-decoration:none}
  .wrap{max-width:1040px;margin:0 auto;padding:0 22px 48px}
  header{border-bottom:1px solid var(--line);background:rgba(8,11,17,.85)}
  header .wrap{display:flex;align-items:center;justify-content:space-between;height:60px;padding-bottom:0}
  .brand{font:700 17px/1 var(--mono)}
  .brand span{color:var(--accent)}
  nav{display:flex;gap:16px;font-size:14px;color:var(--txt-2)}
  .eyebrow{font:600 12px/1 var(--mono);letter-spacing:.1em;text-transform:uppercase;color:var(--accent-bright)}
  .panel{background:var(--panel);border:1px solid var(--line);border-radius:13px;padding:22px;margin-top:20px}
  .grid{display:grid;grid-template-columns:1fr 1fr;gap:14px}
  @media(max-width:740px){.grid{grid-template-columns:1fr}}
  label{display:block;font-size:12.5px;font-weight:600;color:var(--txt-2);margin-bottom:6px}
  input[type=email],input[type=file]{width:100%;background:var(--panel-2);border:1px solid var(--line-2);border-radius:8px;color:var(--txt);padding:9px 11px;font-size:13.5px}
  .btn{display:inline-flex;align-items:center;gap:8px;font:600 14px/1 var(--sans);padding:11px 18px;border-radius:999px;border:1px solid transparent;cursor:pointer}
  .btn-primary{background:linear-gradient(150deg,#ffb545,#ff8a5c);color:#2a1200}
  .btn-ghost{background:transparent;color:var(--txt);border-color:var(--line-2)}
  .btn-ghost:hover{border-color:var(--accent-bd);background:var(--accent-soft)}
  .watermark{position:relative;border:1px dashed var(--warn);background:repeating-linear-gradient(-25deg,rgba(255,181,69,.04),rgba(255,181,69,.04) 14px,transparent 14px,transparent 28px)}
  .badge{display:inline-block;font:600 11px/1 var(--mono);padding:4px 9px;border-radius:999px;text-transform:uppercase}
  .badge-warn{background:rgba(255,181,69,.16);color:var(--warn)}
  .badge-ok{background:rgba(63,185,80,.16);color:var(--ok)}
  table{width:100%;border-collapse:collapse;font-size:13px;margin-top:12px}
  th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);color:var(--txt-2)}
  th{color:var(--muted);font:600 11px/1 var(--mono);text-transform:uppercase}
  .hidden{display:none}
  .mono{font-family:var(--mono);font-size:12.5px}
</style>
</head>
<body>
<header>
  <div class="wrap">
    <div class="brand"><span>&#9672;</span> Kern</div>
    <nav><a href="/paquetes">Paquetes</a><a href="/paquetes/corrida-unica-nivel-0">Detalle</a><a href="/demo">Demo gratis</a><a href="/">Dashboard</a></nav>
  </div>
</header>
<main class="wrap">
  <section style="padding-top:28px">
    <span class="eyebrow">Nivel 0 &middot; Pago unico por corrida &middot; Sin suscripcion</span>
    <h1 style="margin:10px 0 8px">Corrida Unica Nivel 0 &mdash; USD 99</h1>
    <p style="color:var(--txt-2);max-width:72ch;margin:0">
      Corre el tronco determinista de Kern sobre tus CSVs reales (0 LLMs calculando dinero, 0 escritura en tu ERP,
      degradacion honesta <code>NOT_EVALUABLE</code> cuando falten columnas). Ves el preview con marca de agua al instante;
      desbloqueas los 4 artefactos completos (HTML interactivo, Markdown, JSON con SHA-256 y stream <code>events.jsonl</code>)
      con un pago unico de USD 99.
    </p>
  </section>

  <section class="panel">
    <form id="corrida-form">
      <div class="grid">
        <div>
          <label for="c-email">Tu email (para identificar el recibo y desbloqueo)</label>
          <input id="c-email" name="email" type="email" required placeholder="operaciones@empresa.com">
        </div>
        <div style="display:flex;align-items:flex-end;padding-bottom:6px">
          <label style="display:flex;align-items:center;gap:8px;margin:0;cursor:pointer">
            <input id="c-sample" name="use_sample" type="checkbox">
            <span>Usar dataset de muestra del tronco (stock + demanda + recepciones)</span>
          </label>
        </div>
        <div>
          <label for="c-stock">stock.csv (obligatorio si no usas muestra)</label>
          <input id="c-stock" name="stock" type="file" accept=".csv">
        </div>
        <div>
          <label for="c-demand">demand.csv (obligatorio si no usas muestra)</label>
          <input id="c-demand" name="demand" type="file" accept=".csv">
        </div>
        <div>
          <label for="c-receipts">receipts.csv (opcional &mdash; activa auditoria NEG_L0_1..4)</label>
          <input id="c-receipts" name="receipts" type="file" accept=".csv">
        </div>
        <div>
          <label for="c-space">space.csv (opcional &mdash; capacidad m3 bodega)</label>
          <input id="c-space" name="space" type="file" accept=".csv">
        </div>
        <div>
          <label for="c-agreed">agreed_prices.csv (opcional &mdash; precios acordados)</label>
          <input id="c-agreed" name="agreed_prices" type="file" accept=".csv">
        </div>
      </div>
      <div style="margin-top:18px;display:flex;gap:12px;align-items:center;flex-wrap:wrap">
        <button type="submit" class="btn btn-primary" id="c-submit">Generar preview auditable</button>
        <span id="c-status" class="mono" style="color:var(--muted)"></span>
      </div>
    </form>
  </section>

  <section id="c-result" class="panel watermark hidden">
    <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px">
      <div>
        <span id="r-badge" class="badge badge-warn">PREVIEW &mdash; DESCARGA BLOQUEADA HASTA PAGO</span>
        <h2 style="margin:8px 0 4px">Run <code id="r-id"></code></h2>
        <div class="mono" style="color:var(--muted)">SKUs: <span id="r-skus"></span> &middot; SHA-256: <span id="r-sha"></span></div>
      </div>
      <div style="display:flex;gap:10px;flex-wrap:wrap">
        <a id="r-pay" class="btn btn-primary" href="#" target="_blank" rel="noopener">Desbloquear descarga completa &mdash; USD 99</a>
        <button id="r-refresh" type="button" class="btn btn-ghost">Verificar desbloqueo</button>
      </div>
    </div>

    <div id="r-downloads" class="hidden" style="margin-top:16px;display:flex;gap:10px;flex-wrap:wrap"></div>

    <table>
      <thead><tr><th>Ley</th><th>Estado</th><th>Evidencia</th><th>Columnas faltantes / Riesgo</th></tr></thead>
      <tbody id="r-laws"></tbody>
    </table>
    <div id="r-audit" style="margin-top:14px"></div>
  </section>
</main>
<script>
(function () {
  var currentRunId = "";
  var form = document.getElementById("corrida-form");
  var statusEl = document.getElementById("c-status");
  var resultEl = document.getElementById("c-result");

  function esc(s) {
    return String(s || "").replace(/[&<>"]/g, function (c) {
      return {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c];
    });
  }

  function renderRun(data) {
    currentRunId = data.run_id;
    resultEl.classList.remove("hidden");
    document.getElementById("r-id").textContent = data.run_id;
    document.getElementById("r-skus").textContent = data.n_skus;
    document.getElementById("r-sha").textContent = String(data.sha256_report || "").slice(0, 16) + "...";

    var badge = document.getElementById("r-badge");
    var payBtn = document.getElementById("r-pay");
    var dlBox = document.getElementById("r-downloads");

    if (data.downloads_unlocked) {
      resultEl.classList.remove("watermark");
      badge.className = "badge badge-ok";
      badge.textContent = "PAGO CONFIRMADO — DESCARGAS HABILITADAS";
      payBtn.classList.add("hidden");
      dlBox.classList.remove("hidden");
      dlBox.innerHTML = Object.keys(data.downloads || {}).map(function (k) {
        return '<a class="btn btn-ghost" href="' + esc(data.downloads[k]) + '">Descargar ' + esc(k.toUpperCase()) + '</a>';
      }).join("");
    } else {
      resultEl.classList.add("watermark");
      badge.className = "badge badge-warn";
      badge.textContent = "PREVIEW — DESCARGA BLOQUEADA HASTA PAGO";
      payBtn.classList.remove("hidden");
      payBtn.href = (data.checkout && data.checkout.url) ? data.checkout.url : "/paquetes/corrida-unica-nivel-0";
      dlBox.classList.add("hidden");
      dlBox.innerHTML = "";
    }

    var rows = (data.summary && data.summary.verdicts || []).map(function (v) {
      var miss = (v.missing_columns || []).join(", ");
      var info = miss ? (miss + " (" + (v.risk_if_skipped || "") + ")") : "-";
      return "<tr><td class='mono'>" + esc(v.law_id) + "</td><td>" + esc(v.status) + "</td><td class='mono'>" + esc(v.evidence_chip) + "</td><td>" + esc(info) + "</td></tr>";
    }).join("");
    document.getElementById("r-laws").innerHTML = rows;

    var audit = (data.summary && data.summary.negotiation_audit) || [];
    document.getElementById("r-audit").innerHTML = audit.length
      ? "<div class='mono'>NEG_L0: " + audit.map(function (a) { return esc(a.name) + "=" + esc(a.status); }).join(" | ") + "</div>"
      : "";
  }

  form.addEventListener("submit", function (ev) {
    ev.preventDefault();
    statusEl.textContent = "Ejecutando tronco determinista Nivel 0...";
    var fd = new FormData(form);
    if (!document.getElementById("c-sample").checked) {
      fd.set("use_sample", "false");
    } else {
      fd.set("use_sample", "true");
    }
    fetch("/api/corrida-nivel-0/preview", { method: "POST", body: fd })
      .then(function (r) { return r.json().then(function (b) { return { ok: r.ok, body: b }; }); })
      .then(function (res) {
        if (!res.ok) {
          statusEl.textContent = "Error: " + (res.body.detail || "fallo la corrida");
          return;
        }
        statusEl.textContent = "Preview listo (" + String(res.body.run_id || "") + ").";
        renderRun(res.body);
      })
      .catch(function () { statusEl.textContent = "Error de red ejecutando preview."; });
  });

  document.getElementById("r-refresh").addEventListener("click", function () {
    if (!currentRunId) return;
    fetch("/api/corrida-nivel-0/" + encodeURIComponent(currentRunId))
      .then(function (r) { return r.json().then(function (b) { return { ok: r.ok, body: b }; }); })
      .then(function (res) {
        if (!res.ok) { statusEl.textContent = res.body.detail || "No encontrado"; return; }
        renderRun(res.body);
      });
  });
})();
</script>
</body>
</html>
"""


router = APIRouter()


@router.get("/corrida-nivel-0", response_class=HTMLResponse)
def corrida_nivel0_page() -> HTMLResponse:
    """Public self-serve Level-0 pay-per-run landing and preview console."""
    return HTMLResponse(render_corrida_page_html())


@router.post("/api/corrida-nivel-0/preview", dependencies=[Depends(security.rate_limit)])
async def api_corrida_preview(
    email: str = Form(...),
    use_sample: bool = Form(False),
    stock: UploadFile | None = File(None),
    demand: UploadFile | None = File(None),
    receipts: UploadFile | None = File(None),
    space: UploadFile | None = File(None),
    agreed_prices: UploadFile | None = File(None),
) -> dict[str, Any]:
    """Run deterministic Level-0 audit and return a watermarked preview locked behind USD 99."""
    addr = _validate_email(email)
    uploads: dict[str, tuple[str, bytes] | None] = {}
    if not use_sample:
        uploads["stock"] = await _read_csv_upload(stock, "stock")
        uploads["demand"] = await _read_csv_upload(demand, "demand")
        uploads["receipts"] = await _read_csv_upload(receipts, "receipts")
        uploads["space"] = await _read_csv_upload(space, "space")
        uploads["agreed_prices"] = await _read_csv_upload(agreed_prices, "agreed_prices")
        if uploads["stock"] is None or uploads["demand"] is None:
            raise HTTPException(
                status_code=400,
                detail="debes subir stock.csv y demand.csv o marcar use_sample",
            )

    record = await asyncio.to_thread(
        execute_corrida_preview,
        email=addr,
        use_sample=use_sample,
        uploads=uploads,
    )
    return _serialize_run_response(record)


@router.get("/api/corrida-nivel-0/{run_id}", dependencies=[Depends(security.rate_limit)])
def api_corrida_status(run_id: str) -> dict[str, Any]:
    """Return current run status and unlockable artifact links once paid."""
    clean_id = _validate_run_id(run_id)
    rec = _get_corrida_store().get(clean_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="corrida no encontrada o expirada")
    return _serialize_run_response(rec)


@router.get(
    "/api/corrida-nivel-0/{run_id}/download/{artifact}",
    dependencies=[Depends(security.rate_limit)],
)
def api_corrida_download(run_id: str, artifact: str):
    """Serve one verified Level-0 artifact strictly when ``status == paid_unlocked``."""
    clean_id = _validate_run_id(run_id)
    if artifact not in ALLOWED_ARTIFACTS:
        raise HTTPException(status_code=404, detail="artefacto no valido")

    rec = _get_corrida_store().get(clean_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="corrida no encontrada o expirada")

    if rec.status != STATUS_UNLOCKED:
        checkout = build_corrida_checkout(clean_id, rec.email, rec.n_skus)
        return JSONResponse(
            status_code=402,
            content={
                "detail": "Pago requerido para descargar el dossier completo sin marca de agua.",
                "run_id": clean_id,
                "checkout_url": checkout["url"],
                "checkout_kind": checkout["kind"],
            },
        )

    filename, media_type = ALLOWED_ARTIFACTS[artifact]
    base_dir = Path(rec.artifacts_dir).resolve()
    target = (base_dir / filename).resolve()
    try:
        target.relative_to(base_dir)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="artefacto no disponible") from exc
    if not target.is_file():
        raise HTTPException(status_code=404, detail="artefacto no disponible")

    return FileResponse(
        target,
        media_type=media_type,
        filename=f"kern_nivel0_{clean_id}_{filename}",
    )


@router.post(
    "/api/corrida-nivel-0/{run_id}/unlock",
    dependencies=[Depends(security.rate_limit), Depends(security.require_api_key)],
)
def api_corrida_operator_unlock(
    run_id: str,
    payload: dict[str, Any] = Body(...),
) -> dict[str, Any]:
    """Authenticated operator endpoint to unlock a paid run manually (e.g. bank transfer)."""
    clean_id = _validate_run_id(run_id)
    payment_ref = str((payload or {}).get("payment_ref") or "").strip()
    if not payment_ref:
        raise HTTPException(status_code=400, detail="payment_ref es obligatorio")

    outcome, rec = _get_corrida_store().unlock_for_payment(clean_id, payment_ref)
    if outcome == "payment_ref_used":
        raise HTTPException(status_code=409, detail="payment_ref ya utilizado en otra corrida")
    if outcome == "not_found" or rec is None:
        raise HTTPException(status_code=404, detail="corrida no encontrada o expirada")

    return {
        "status": outcome,
        "run_id": rec.run_id,
        "payment_ref": rec.payment_ref,
        "downloads": _download_links(rec.run_id),
    }
