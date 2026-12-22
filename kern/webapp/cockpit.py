"""Decision Cockpit (Nivel 1): el flujo de una planilla en cuatro pasos.

    ingesta -> plan -> aprobacion T2 (y deshacer) -> libro gemelo

Este modulo no calcula: conecta la pagina ``/cockpit`` con piezas que ya existen.

* ``jobs/excel_replenishment_job``: lee la planilla, planifica y deja el cambio
  preparado (la misma funcion que envuelve la herramienta ``excel_replenishment``
  del orquestador), mas su compuerta de calidad ``verify``. Sin modelo de lenguaje.
* ``src/planilla_mirror``: el espejo de calidad (higiene + saneador + tipos).
* ``webapp/preflight``: el Pre-Flight de Nivel 0 sobre la planilla (lo que es imposible a la
  vista y cuanto pediria de mas la regla por eso). La vista del paso 3 vive en ``webapp/vistas``.
* ``nosilo_core/writeback`` y ``src/connectors/excel``: firma HMAC con vencimiento,
  chequeo de que la planilla no cambio, respaldo, escritura atomica y deshacer.
* ``src/excel_twin``: el libro gemelo ``.narvi.xlsx``.

Que se escribe y que no. Cada sesion vive en su carpeta bajo ``SESSIONS_DIR``,
que el servidor NO publica (a diferencia de ``JOBS_OUTPUT_DIR``, montada en
``/jobs-output``): una copia intacta de lo que entro (``original/``) y una copia de
trabajo (``work/``). Una aprobacion solo puede escribir esa copia de trabajo: el
archivo del usuario nunca llega al servidor mas que como copia. Por eso esta puerta
es distinta de ``POST /api/approvals/{id}`` (la del Control Tower), que escribe en
sistemas reales y exige una persona autenticada; aca quien firma sin identidad
queda registrado como ``sin autenticar: <nombre>``.

Lo que NO se relaja:

* la firma: sin ``LINCHPIN_APPROVAL_SECRET`` la escritura se niega (503);
* el umbral financiero: lo fija el servidor (``KERN_COCKPIT_FINANCIAL_THRESHOLD``,
  o el valor por omision del motor), nunca quien llama. Sobre ese valor el plan no
  se firma aca (409): ese nivel es de Finanzas;
* el valor: si una linea con pedido no tiene costo (vacio, cero o negativo), el
  valor del plan es una cota inferior y no prueba que este bajo el umbral. Tampoco
  se firma aca (409) hasta completar el costo o excluir esa linea;
* el orden: los pedidos sobre una misma sesion pasan de a uno (candado por sesion,
  dentro de un proceso).

Antes de planificar se mide la planilla (``_refuse_oversized``): una hoja con una
celda perdida en la fila un millon cuesta segundos y cientos de megas por lectura.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, NoReturn

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from openpyxl import load_workbook

from jobs import excel_replenishment_job as job
from nosilo_core import writeback
from nosilo_core.guided import ESCALATED
from nosilo_core.writeback_store import TIPO_APLICADO, TIPO_DESHECHO, AppendOnlyJournal, SqliteAuditLedger
from src.connectors.excel import ExcelWorkbookStore, ExcelWritebackError
from src.data_paths import resolve_state_path
from src.excel_twin import TwinDecision, build_twin, fmt_number, twin_name
from src.planilla_mirror import build_mirror
from webapp import cockpit_samples as samples
from webapp import security
from webapp.cockpit_plan import (
    COCKPIT_DECISION_MACHINE,
    STATE_APPROVED,
    STATE_PROPOSED,
    STATE_UNDONE,
    blocked_reason,
    build_cockpit_lifecycle,
    lines_without_cost,
    plan_to_dict,
    refuse_oversized,
)
from webapp.cockpit_sim import (
    MAX_OVERRIDES,
    ApproveIn,
    OverrideIn,
    PlanIn,
    SessionIn,
    Sku,
)
from webapp.cockpit_sim import (
    router as sim_router,
)
from webapp.preflight import archivo_stock, informe_desde_payload

router = APIRouter(
    prefix="/api/cockpit",
    tags=["cockpit"],
    dependencies=[Depends(security.rate_limit), Depends(security.require_api_key)],
)

#: Carpeta de las sesiones. Hermana de ``_jobs_output``, a proposito fuera de ella:
#: lo que vive ahi adentro se sirve por ``/jobs-output``.
SESSIONS_DIR = Path(__file__).resolve().parent / "_cockpit_sessions"
MAX_SESSIONS = 100
#: Topes de lo que se acepta leer. Medido sobre esta rama: 20.000 filas son 6 s de
#: ingesta, 5 s de plan y 25 s de gemelo, y el costo crece en proporcion a las filas.
MAX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_SHEET_ROWS = 50_000
MAX_SHEET_CELLS = 2_000_000
THRESHOLD_ENV = "KERN_COCKPIT_FINANCIAL_THRESHOLD"
#: El valor por omision de ``excel_replenishment_job.run(financial_threshold=...)``.
#: ``tests/test_webapp_cockpit.py`` falla si dejan de coincidir.
ENGINE_FINANCIAL_THRESHOLD = 50_000.0

#: Cuanto dura RESALTADO el boton de deshacer. Deshacer no vence a los 15 s: sigue
#: disponible mientras exista la sesion (el respaldo y el registro viven en su carpeta).
UNDO_WINDOW_SECONDS = 15
_PREVIEW_ROWS = 500
_SESSION_ID = re.compile(r"[0-9a-f]{32}")
_SESSION_PREFIX = "cockpit-"
_STATE_FILE, _LEDGER_FILE = "session.json", "ledger.sqlite3"
_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_UNKNOWN_SESSION = "Sesión desconocida o vencida: volvé a cargar la planilla."
_DEFAULT_PLAN = {"cover_periods": 8.0, "order_up_to_factor": 2.0, "overrides": {}}
_HEADER_UNSAFE = re.compile(r'[\x00-\x1f"]')

_locks_guard = threading.Lock()
_locks: dict[str, threading.Lock] = {}


def _host():
    """``webapp.app``, importado tarde: ese modulo importa a este para enchufar el router.

    De ahi salen, sin copiarlos, los controles que ya existen: tope de subida, nombre
    de archivo reducido a su base, rechazo de pedidos desde otro sitio, la identidad
    de quien firma y el plazo de vida de una carpeta de trabajo.
    """
    from webapp import app as host

    return host


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _engine_said(exc: ValueError) -> str:
    """El motor explica en ingles por que no pudo leer o planificar: se muestra tal cual, con su contexto."""
    return f"Kern no pudo leer o planificar esta planilla. Mensaje del motor: {exc}"


def _public(exc: Exception, session_dir: Path) -> str:
    """El mensaje de un error del conector, sin la ruta de la sesion en el servidor."""
    return str(exc).replace(str(session_dir), "[sesion]")


def _header_safe(name: str) -> str:
    """Un nombre de archivo que no puede cortar la cabecera ``Content-Disposition``."""
    return _HEADER_UNSAFE.sub("_", name)


def _signing_configured() -> bool:
    # El mismo secreto que lee ``nosilo_core.writeback`` al firmar, leido en el momento.
    return bool(os.environ.get("LINCHPIN_APPROVAL_SECRET", "").strip())


def _financial_threshold() -> float:
    """El umbral sobre el cual un plan pide firma de Finanzas. Lo fija el servidor.

    Si viniera en el pedido, quien llama apagaria el control mandando un numero
    enorme. Una variable mal escrita no cae en silencio al valor por omision: 503.
    """
    raw = os.environ.get(THRESHOLD_ENV, "").strip()
    if not raw:
        return ENGINE_FINANCIAL_THRESHOLD
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value <= 0:
        raise HTTPException(
            status_code=503,
            detail=f"{THRESHOLD_ENV} tiene que ser un número mayor que 0 y vale {raw!r}: corregilo en el servidor.",
        )
    return value


# ---- sesiones ------------------------------------------------------------------------


def _session_lock(session: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(session, threading.Lock())


def _session_dir(session: str) -> Path:
    """La carpeta de la sesion, o 404. Usarla la refresca: la limpieza mira su fecha."""
    if not _SESSION_ID.fullmatch(session or ""):
        raise HTTPException(status_code=404, detail=_UNKNOWN_SESSION)
    path = SESSIONS_DIR / f"{_SESSION_PREFIX}{session}"
    if not path.is_dir():
        raise HTTPException(status_code=404, detail=_UNKNOWN_SESSION)
    try:
        os.utime(path)
    except OSError:
        pass  # si no se pudo refrescar, la sesion vence a su hora: no es motivo para fallar el pedido
    return path


@contextmanager
def _locked(session: str) -> Iterator[Path]:
    """La carpeta de la sesion con su candado tomado: leer, calcular y escribir pasan de a uno.

    Sin esto, un ``solve`` que leyo "propuesto" podia escribirlo despues de que un
    ``approve`` aplicara el plan, y la copia quedaba escrita sin forma de deshacerla.
    El candado vive en el proceso: con varios procesos sirviendo, no alcanza.
    """
    session_dir = _session_dir(session)  # valida antes de crear un candado para un id cualquiera
    with _session_lock(session):
        if not session_dir.is_dir():  # la limpieza la borro mientras esperaba
            raise HTTPException(status_code=404, detail=_UNKNOWN_SESSION)
        yield session_dir


def _prune_file_entry(entry: Path) -> None:
    sid = entry.name.removeprefix(_SESSION_PREFIX)
    with _locks_guard:
        lock = _locks.get(sid)
    if lock is None:
        shutil.rmtree(entry, ignore_errors=True)
        return
    if not lock.acquire(blocking=False):
        return  # una operacion sigue corriendo sobre esta sesion: no borrar bajo sus pies
    try:
        shutil.rmtree(entry, ignore_errors=True)
        with _locks_guard:
            _locks.pop(sid, None)
    finally:
        lock.release()


def _prune_sessions(now: float | None = None) -> None:
    """Borra las sesiones ociosas hace mas del plazo, y las mas viejas si al entrar otra pasarian el tope."""
    try:
        aged = sorted((entry.stat().st_mtime, entry) for entry in SESSIONS_DIR.iterdir() if entry.is_dir())
    except OSError:
        return  # todavia no hay carpeta de sesiones, o alguien la esta tocando
    cutoff = (time.time() if now is None else now) - _host().JOBS_TTL_SECONDS
    stale = [entry for mtime, entry in aged if mtime < cutoff]
    fresh = [entry for mtime, entry in aged if mtime >= cutoff]
    stale += fresh[: max(0, len(fresh) - (MAX_SESSIONS - 1))]
    for entry in stale:
        _prune_file_entry(entry)


def _read_state(session_dir: Path) -> dict:
    try:
        return json.loads((session_dir / _STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=_UNKNOWN_SESSION) from exc


def _write_state(session_dir: Path, state: dict) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=session_dir, prefix=".session-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=1)
        os.replace(tmp_name, session_dir / _STATE_FILE)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


# ---- lectura --------------------------------------------------------------------------


def _compute(session_dir: Path, state: dict, threshold: float, *, source: str = "work"):
    """``prepare`` + ``run`` sobre la copia de trabajo (o sobre ``original``, para el gemelo)."""
    plan = state["plan"]
    try:
        payload = job.prepare(str(session_dir / source / state["filename"]), {})
        report = job.run(
            payload,
            cover_periods=plan["cover_periods"],
            order_up_to_factor=plan["order_up_to_factor"],
            financial_threshold=threshold,
            overrides={sku: item["qty"] for sku, item in plan["overrides"].items()},
        )
    except FileNotFoundError as exc:  # la sesion se borro por ociosa
        raise HTTPException(status_code=404, detail=_UNKNOWN_SESSION) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=_engine_said(exc)) from exc
    return payload, report


def _reasons(state: dict) -> dict[str, str]:
    return {sku: item["reason"] for sku, item in state["plan"]["overrides"].items() if item.get("reason")}


def _preview(payload: dict, labels: dict) -> list[dict]:
    return [
        {"row": row.row, "sku": row.sku, "name": labels.get(row.row, ""), "on_hand": row.on_hand,
         "reorder_point": row.reorder_point, "demand_per_period": row.demand_per_period,
         "cost": row.cost, "on_order": row.on_order}
        for row in payload["rows"][:_PREVIEW_ROWS]
    ]


def _open_session(staged: Path | None, sample_id: str | None) -> dict:
    """Arma la carpeta de la sesion desde un archivo ya subido o desde una muestra."""
    session = secrets.token_hex(16)
    session_dir = SESSIONS_DIR / f"{_SESSION_PREFIX}{session}"
    try:
        (session_dir / "original").mkdir(parents=True)
        (session_dir / "work").mkdir()
        if staged is not None:
            original = Path(shutil.move(str(staged), session_dir / "original" / staged.name))
            refuse_oversized(
                original,
                max_uncompressed_bytes=MAX_UNCOMPRESSED_BYTES,
                max_rows=MAX_SHEET_ROWS,
                max_cells=MAX_SHEET_CELLS,
            )
        else:
            original = samples.build_sample(sample_id, session_dir / "original")
        shutil.copy2(original, session_dir / "work" / original.name)
        payload = job.prepare(str(session_dir / "work" / original.name), {})
        mirror = build_mirror(original, payload)
        preflight = informe_desde_payload(payload, cover_periods=_DEFAULT_PLAN["cover_periods"],
                                          order_up_to_factor=_DEFAULT_PLAN["order_up_to_factor"],
                                          archivo=archivo_stock(original, payload))
        state = {
            "filename": original.name, "source": "upload" if staged is not None else "sample",
            "sample": sample_id, "created_at": _now(), "plan": dict(_DEFAULT_PLAN),
            "labels": {str(row): name for row, name in mirror.labels.items()},
            "decision": {"state": STATE_PROPOSED},
        }
        _write_state(session_dir, state)
    except ValueError as exc:
        shutil.rmtree(session_dir, ignore_errors=True)
        raise HTTPException(status_code=422, detail=_engine_said(exc)) from exc
    except BaseException:
        shutil.rmtree(session_dir, ignore_errors=True)
        raise
    finally:
        if staged is not None:
            shutil.rmtree(staged.parent, ignore_errors=True)
    mirror_data = mirror.to_dict()
    mirror_data.pop("labels")
    return {
        "session": session, "source": state["source"], "sample": sample_id, "filename": original.name,
        "mirror": mirror_data, "preflight": preflight.to_dict(), "preview": _preview(payload, mirror.labels),
        "defaults": {key: value for key, value in _DEFAULT_PLAN.items() if key != "overrides"},
        "expires_in_seconds": _host().JOBS_TTL_SECONDS,
    }


# ---- direcciones ----------------------------------------------------------------------


@router.get("/samples")
def list_samples() -> dict:
    """Las planillas de muestra, si este servidor puede firmar una aprobacion y sus topes."""
    host = _host()
    try:
        threshold: float | None = _financial_threshold()
    except HTTPException:
        threshold = None  # mal configurado: la pagina lo muestra y ``/solve`` lo explica con su 503
    return {
        "samples": [{"id": s.id, "title": s.title, "description": s.description, "filename": s.filename}
                    for s in samples.SAMPLES],
        "signing": {"configured": _signing_configured(),
                    "unsigned_allowed": writeback.unsigned_approvals_allowed()},
        "limits": {"max_upload_bytes": host.MAX_UPLOAD_BYTES, "session_ttl_seconds": host.JOBS_TTL_SECONDS,
                   "financial_threshold": threshold},
    }


@router.post("/intake")
async def intake(file: UploadFile | None = File(None), sample: str | None = Form(None)) -> dict:
    """Paso 1 y 2: recibe una planilla (o una muestra) y devuelve su espejo de calidad.

    413 si la planilla es demasiado grande para leerla; 422 con el mensaje del motor
    si no es un Excel que se pueda planificar (sin columna de codigo, codigos
    duplicados, CSV). Si falla, no queda sesion en disco.
    """
    host = _host()
    has_file = file is not None and bool(file.filename)
    if has_file == bool(sample):
        raise HTTPException(status_code=400, detail="Subí una planilla o elegí una muestra: una de las dos.")
    host._prune_old_jobs()
    _prune_sessions()
    if not has_file:
        if sample not in {s.id for s in samples.SAMPLES}:
            raise HTTPException(status_code=404, detail=f"No existe la muestra {sample!r}.")
        return await asyncio.to_thread(_open_session, None, sample)
    staged, _safe_name = await host._stage_table_upload(file)
    return await asyncio.to_thread(_open_session, staged, None)


def _cockpit_error(status_code: int, detail: str, reason_code: str) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail=detail,
        headers={"X-Kern-Reason-Code": reason_code},
    )


def _lifecycle(
    decision_state: str,
    *,
    payload: dict | None = None,
    report=None,
    issues: tuple[str, ...] | list[str] = (),
    threshold: float = ENGINE_FINANCIAL_THRESHOLD,
):
    return build_cockpit_lifecycle(
        decision_state,
        payload=payload,
        report=report,
        issues=issues,
        threshold=threshold,
        signing_configured=_signing_configured(),
        unsigned_allowed=writeback.unsigned_approvals_allowed(),
    )


@router.post("/solve")
def solve(body: PlanIn) -> dict:
    """Paso 3: el plan, la bandeja ordenada, el cambio preparado celda por celda y la regla de cada linea."""
    threshold = _financial_threshold()
    with _locked(body.session) as session_dir:
        state = _read_state(session_dir)
        if state["decision"]["state"] == STATE_APPROVED:
            raise _cockpit_error(
                409,
                "Hay un plan aplicado en esta sesión: deshacelo antes de recalcular.",
                "already_approved",
            )
        plan = {
            "cover_periods": body.cover_periods, "order_up_to_factor": body.order_up_to_factor,
            "overrides": {sku: {"qty": item.qty, "reason": item.reason.strip()}
                          for sku, item in body.overrides.items()},
        }
        state = {**state, "plan": plan, "decision": {"state": STATE_PROPOSED}}
        payload, report = _compute(session_dir, state, threshold)
        _write_state(session_dir, state)
    issues = job.verify(report)
    out = plan_to_dict(
        body.session, payload, report, labels=state["labels"], reasons=_reasons(state),
        financial_threshold=threshold, issues=issues,
    )
    out["lifecycle"] = _lifecycle(
        STATE_PROPOSED, payload=payload, report=report, issues=issues, threshold=threshold
    ).to_dict()
    return out


def _refuse_unapprovable(body: ApproveIn, payload: dict, report, threshold: float) -> None:
    changeset = report.changeset
    issues = job.verify(report)
    if issues:
        raise _cockpit_error(422, blocked_reason(report, issues, None, 0.0), "qa_failed")
    if changeset is None:
        raise _cockpit_error(409, "No hay nada que escribir en este plan.", "empty_changeset")
    if (body.changeset_key, body.content_hash) != (changeset.idempotency_key, changeset.content_hash):
        raise _cockpit_error(
            409,
            "El plan cambió desde que lo viste (la planilla o los ajustes son otros): recalculá antes de aprobar.",
            "stale_changeset",
        )
    if report.outcome.status == ESCALATED:
        raise _cockpit_error(
            409,
            "Supera el umbral financiero: requiere firma de Finanzas. El cockpit no firma ese nivel. "
            f"({report.outcome.escalation.reason})",
            "financial_threshold_escalated",
        )
    without_cost = lines_without_cost(payload, report)
    if without_cost:
        raise _cockpit_error(
            409,
            blocked_reason(report, [], None, threshold, without_cost=without_cost),
            "missing_unit_cost",
        )


@router.post("/approve-t2")
def approve_t2(body: ApproveIn, request: Request) -> dict:
    """Aprobacion T2 de un clic: firma y aplica el cambio sobre la copia de trabajo de la sesion."""
    host = _host()
    host._refuse_cross_site(request)
    threshold = _financial_threshold()
    with _locked(body.session) as session_dir:
        state = _read_state(session_dir)
        if state["decision"]["state"] == STATE_APPROVED:
            raise _cockpit_error(409, "Ya hay un plan aplicado en esta sesión.", "already_approved")
        payload, report = _compute(session_dir, state, threshold)
        _refuse_unapprovable(body, payload, report, threshold)
        changeset = report.changeset

        person = host._named_person(request)
        signer = person.id if person else f"sin autenticar: {host._clean_name(body.approved_by)}"
        approval = writeback.approve(
            changeset,
            signer,
            ttl_seconds=writeback.APPROVAL_TTL_SECONDS,
            ttl_policy=writeback.RISK_TIER_TTL_POLICY,
        )
        n_writes = sum(1 for c in changeset.changes if not c.is_noop)
        n_guards = sum(1 for c in changeset.changes if c.is_noop)
        decision = {
            "state": STATE_APPROVED, "key": changeset.idempotency_key, "content_hash": changeset.content_hash,
            "approved_by": signer, "authenticated": person is not None, "signed": _signing_configured(),
            "signature": approval.signature[:16], "approved_at": _now(),
            "expires_at": datetime.fromtimestamp(approval.expires_at, timezone.utc).isoformat(timespec="seconds"),
            "writes": n_writes, "guards": n_guards,
        }
        _aplicar_anotado(session_dir, state, changeset, approval, decision)
        _write_state(session_dir, {**state, "decision": decision})
    snap = _lifecycle(STATE_APPROVED)
    return {
        **decision, "status": "applied",
        "undo_window_seconds": UNDO_WINDOW_SECONDS,
        "lifecycle": snap.to_dict(),
    }


# ---- bitacora durable: el renglon y el paso irreversible, los dos o ninguno ----------------

_SIN_BITACORA = ("La bitácora del cockpit no se puede escribir: no se tocó la planilla. Revisá "
                 "LINCHPIN_COCKPIT_BITACORA_PATH y probá de nuevo.")


def _reservar_bitacora() -> AppendOnlyJournal:
    """La bitacora durable abierta y con su escritura tomada ANTES del paso irreversible.

    La sesion (y el registro que vive en su carpeta) se borra a los 60 minutos; la bitacora
    queda. Aplicar o deshacer sin su renglon la dejaria contando otra cosa que la copia: si no
    abre o esta tomada (ruta mal configurada, volumen sin montar, otro proceso escribiendo mas de
    30 s), 503 sin tocar la planilla. Guarda clave, huella, quien y cuando: ningun valor de la
    planilla, para que la sesion siga siendo efimera. Ruta en ``src/data_paths.py``.
    """
    try:
        bitacora = AppendOnlyJournal(resolve_state_path("cockpit_bitacora"))
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(status_code=503, detail=_SIN_BITACORA) from exc
    try:
        bitacora.reservar()
    except sqlite3.Error as exc:
        bitacora.close()
        raise HTTPException(status_code=503, detail=_SIN_BITACORA) from exc
    return bitacora


def _aplicar(session_dir: Path, filename: str, changeset, approval):
    ledger = SqliteAuditLedger(session_dir / _LEDGER_FILE)
    try:
        store = ExcelWorkbookStore(session_dir / "work" / filename, ledger=ledger)
        return writeback.apply(store, changeset, approval=approval)
    except writeback.ApprovalSecretNotConfigured as exc:
        raise _cockpit_error(503, str(exc), "secret_not_configured") from exc
    except (writeback.WritebackRefused, ExcelWritebackError) as exc:
        code = getattr(exc, "reason_code", "writeback_refused")
        raise _cockpit_error(409, _public(exc, session_dir), str(code)) from exc
    finally:
        ledger.close()


def _restaurar(session_dir: Path, filename: str, key: str):
    """Restaura en la copia de trabajo lo aplicado con ``key`` y lo olvida del registro de la sesion."""
    ledger = SqliteAuditLedger(session_dir / _LEDGER_FILE)
    try:
        entry = ledger.get(key)
        ExcelWorkbookStore(session_dir / "work" / filename, ledger=ledger).rollback(key)
    except KeyError as exc:
        raise HTTPException(status_code=409, detail="No hay registro de esa aplicación: no se puede deshacer.") from exc
    except ExcelWritebackError as exc:
        raise HTTPException(status_code=409, detail=_public(exc, session_dir)) from exc
    finally:
        ledger.close()
    return entry


def _aplicar_anotado(session_dir: Path, state: dict, changeset, approval, decision: dict) -> None:
    """Aplica el cambio con su renglon "aplicado" en la bitacora durable: los dos, o ninguno.

    El renglon se agrega antes de escribir, dentro de la transaccion reservada, y se confirma
    despues. Si la confirmacion falla, se deshace la escritura (503).
    """
    bitacora = _reservar_bitacora()
    try:
        bitacora.append(TIPO_APLICADO, changeset.idempotency_key, target="cockpit", actor=decision["approved_by"],
                        content_hash=changeset.content_hash)
        if not _aplicar(session_dir, state["filename"], changeset, approval).applied:
            raise HTTPException(status_code=409, detail="Ese cambio ya estaba aplicado.")
        try:
            bitacora.confirmar()
        except sqlite3.Error as exc:
            _compensar_aplicacion(session_dir, state, decision, exc)
    except BaseException:
        bitacora.descartar()
        raise
    finally:
        bitacora.close()


def _compensar_aplicacion(session_dir: Path, state: dict, decision: dict, causa: Exception) -> NoReturn:
    """La bitacora no confirmo la aprobacion: se deshace la escritura y se contesta 503.

    Si tampoco se puede deshacer, la sesion queda "aprobado", que es lo que tiene la copia, para
    que se pueda deshacer despues desde la pagina.
    """
    try:
        _restaurar(session_dir, state["filename"], decision["key"])
    except HTTPException as fallo:
        _write_state(session_dir, {**state, "decision": decision})
        raise HTTPException(status_code=503, detail=(
            f"La bitácora no anotó la aprobación y no se pudo deshacer la escritura ({fallo.detail}): el "
            "plan quedó aplicado sin su renglón. Deshacelo desde esta pantalla.")) from causa
    raise HTTPException(status_code=503, detail=(
        "La bitácora no anotó la aprobación, así que se deshizo la escritura: la planilla quedó como "
        "estaba. Probá de nuevo.")) from causa


def _deshacer_anotado(session_dir: Path, state: dict, actor: str):
    """Deshace el plan aplicado con su renglon "deshecho" en la bitacora durable.

    Si la confirmacion falla despues de restaurar, la sesion igual queda "deshecho", que es lo
    que tiene la copia, y se contesta 503 diciendo que falto el renglon.
    """
    decision = state["decision"]
    bitacora = _reservar_bitacora()
    try:
        bitacora.append(TIPO_DESHECHO, decision["key"], target="cockpit", actor=actor,
                        content_hash=decision.get("content_hash", ""))
        entry = _restaurar(session_dir, state["filename"], decision["key"])
        _write_state(session_dir, {**state, "decision": {**decision, "state": STATE_UNDONE, "undone_at": _now()}})
        try:
            bitacora.confirmar()
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail=(
                "El plan se deshizo y la sesión lo dice, pero la bitácora no anotó el renglón de deshacer: "
                "avisá a quien la administra.")) from exc
        return entry
    except BaseException:
        bitacora.descartar()
        raise
    finally:
        bitacora.close()


@router.post("/rollback")
def rollback(body: SessionIn, request: Request) -> dict:
    """Deshace el plan aplicado: restaura celda por celda lo que habia y borra el respaldo.

    Antes de tocar la copia se toma la bitacora durable: si no se puede escribir, 503 y nada cambia.
    """
    host = _host()
    host._refuse_cross_site(request)
    person = host._named_person(request)
    with _locked(body.session) as session_dir:
        state = _read_state(session_dir)
        decision = state["decision"]
        if decision["state"] != STATE_APPROVED:
            raise _cockpit_error(409, "No hay un plan aplicado para deshacer.", "not_approved")
        entry = _deshacer_anotado(session_dir, state, person.id if person else "sin autenticar")
        updated = _read_state(session_dir)
        payload, report = _compute(session_dir, updated, _financial_threshold())
        snap = _lifecycle(
            STATE_UNDONE, payload=payload, report=report, issues=job.verify(report), threshold=_financial_threshold()
        )
    return {
        "status": "rolled_back",
        "key": decision["key"],
        "restored": len(entry.restore) if entry else 0,
        "lifecycle": snap.to_dict(),
    }


def _twin_decision(state: dict) -> TwinDecision:
    decision = state["decision"]
    return TwinDecision(
        state=decision["state"], approved_by=decision.get("approved_by", ""),
        at=decision.get("approved_at", ""), signature=decision.get("signature", ""), reasons=_reasons(state),
    )


@router.get("/session")
def get_session_state(session: str = Query(..., max_length=64)) -> dict:
    """Estado actual de la sesion y su decision, para resincronizar la vista tras un fallo parcial (503/409)."""
    threshold = _financial_threshold()
    with _locked(session) as session_dir:
        state = _read_state(session_dir)
        decision = state["decision"]
        if decision["state"] == STATE_APPROVED:
            snap = _lifecycle(STATE_APPROVED)
        else:
            payload, report = _compute(session_dir, state, threshold)
            snap = _lifecycle(
                decision["state"], payload=payload, report=report, issues=job.verify(report), threshold=threshold
            )
    return {
        "session": session,
        "filename": state["filename"],
        "plan": state["plan"],
        "decision": decision,
        "lifecycle": snap.to_dict(),
    }


@router.get("/export-twin")
def export_twin(
    session: str = Query(..., max_length=64),
    variant: Literal["gemelo", "aplicada"] = Query("gemelo"),
) -> FileResponse:
    """Paso 4. ``gemelo``: la planilla ORIGINAL intacta mas las hojas ``Narvi_*``, sin macros.
    ``aplicada``: la copia de trabajo con el pedido escrito, solo si hay un plan aprobado.

    409 con el mensaje del conector si el archivo no se puede escribir (nada cambia).
    """
    threshold = _financial_threshold()
    with _locked(session) as session_dir:
        state = _read_state(session_dir)
        name = Path(state["filename"])
        if variant == "aplicada":
            if state["decision"]["state"] != STATE_APPROVED:
                raise _cockpit_error(409, "No hay un plan aplicado: aprobalo primero.", "not_approved")
            return FileResponse(session_dir / "work" / name, media_type=_XLSX,
                                filename=_header_safe(f"{name.stem}.aplicada{name.suffix}"))
        original = session_dir / "original" / name
        payload, report = _compute(session_dir, state, threshold, source="original")
        try:
            result = build_twin(
                original, session_dir / "twin" / twin_name(name.name), payload=payload, report=report,
                mirror=build_mirror(original, payload), decision=_twin_decision(state),
                financial_threshold=threshold,
            )
        except ExcelWritebackError as exc:
            raise HTTPException(status_code=409, detail=_public(exc, session_dir)) from exc
        return FileResponse(result.path, media_type=_XLSX, filename=_header_safe(result.path.name),
                            headers={"X-Narvi-Sha256": result.sha256})


router.include_router(sim_router)
