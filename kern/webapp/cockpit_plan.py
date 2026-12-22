"""El plan del cockpit como datos: lo que devolvio el motor, listo para la pagina.

Aca no se calcula ningun numero del negocio. Se ordena, se etiqueta y se
serializa lo que devolvieron ``excel_replenishment_job.prepare`` y ``run``. La
unica cuenta propia es cantidad x costo por linea, la misma que usa el motor
para el umbral financiero (``restock_value`` en ``run``).
"""

from __future__ import annotations

import zipfile
from pathlib import Path

from fastapi import HTTPException
from openpyxl import load_workbook

from nosilo_core import writeback
from nosilo_core.guided import ESCALATED
from nosilo_core.state_machine import StateMachineSpec, StateSnapshot
from src.excel_twin import fmt_number, line_evidence
from src.preflight import costo_valido

STATUS_ORDER, STATUS_OUT_OF_STOCK, STATUS_EXCLUDED, STATUS_IN_BAND = "pedir", "sin_stock", "excluida", "en_banda"
STATE_PROPOSED, STATE_APPROVED, STATE_UNDONE = "propuesto", "aprobado", "deshecho"

COCKPIT_DECISION_MACHINE = StateMachineSpec(
    name="cockpit_session_decision",
    states=(STATE_PROPOSED, STATE_APPROVED, STATE_UNDONE),
    initial=STATE_PROPOSED,
    transitions={
        STATE_PROPOSED: (STATE_PROPOSED, STATE_APPROVED),
        STATE_APPROVED: (STATE_APPROVED, STATE_UNDONE),
        STATE_UNDONE: (STATE_PROPOSED, STATE_APPROVED, STATE_UNDONE),
    },
    actions={
        "solve": ((STATE_PROPOSED, STATE_UNDONE), STATE_PROPOSED),
        "approve_t2": ((STATE_PROPOSED, STATE_UNDONE), STATE_APPROVED),
        "rollback": ((STATE_APPROVED,), STATE_UNDONE),
        "export_gemelo": ((STATE_PROPOSED, STATE_APPROVED, STATE_UNDONE), None),
        "export_aplicada": ((STATE_APPROVED,), STATE_APPROVED),
    },
)


def sheet_size(sheet, *, max_rows: int, max_cells: int) -> tuple[int, int]:
    """Filas y columnas REALES de una hoja abierta en solo lectura."""
    sheet.reset_dimensions()
    rows = columns = visited = 0
    for row in sheet.rows:
        rows += 1
        columns = max(columns, len(row))
        visited += len(row)
        if rows > max_rows or visited > max_cells:
            break
    return rows, columns


def refuse_oversized(path: Path, *, max_uncompressed_bytes: int, max_rows: int, max_cells: int) -> None:
    """413 si leer esta planilla costaría minutos o gigas. Se mide ANTES de planificar."""
    try:
        with zipfile.ZipFile(path) as archive:
            inflated = sum(info.file_size for info in archive.infolist())
    except (zipfile.BadZipFile, OSError):
        return  # no es un .xlsx: el motor lo dice con su propio mensaje
    if inflated > max_uncompressed_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"La planilla ocupa {inflated // 1048576} MB al descomprimirse; el cockpit lee hasta "
                   f"{max_uncompressed_bytes // 1048576} MB.",
        )
    try:
        workbook = load_workbook(path, read_only=True)
    except Exception:  # noqa: BLE001 - un libro que no abre lo explica el motor al leerlo
        return
    try:
        for sheet in workbook.worksheets:
            rows, columns = sheet_size(sheet, max_rows=max_rows, max_cells=max_cells)
            if rows > max_rows:
                raise HTTPException(
                    status_code=413,
                    detail=f"La hoja «{sheet.title}» pasa de las {fmt_number(max_rows)} filas que lee el "
                           "cockpit. Si la tabla es más corta, borrá las celdas sueltas de más abajo.",
                )
            if rows * columns > max_cells:
                raise HTTPException(
                    status_code=413,
                    detail=f"La hoja «{sheet.title}» ocupa {fmt_number(rows)} filas por {fmt_number(columns)} "
                           f"columnas; el cockpit lee hasta {fmt_number(max_cells)} celdas. Borrá las "
                           "celdas sueltas lejos de la tabla.",
                )
    finally:
        workbook.close()


def plan_gate_status(
    payload: dict,
    report,
    issues: list[str],
    threshold: float,
    *,
    signing_configured: bool,
    unsigned_allowed: bool,
) -> tuple[bool, str | None, str]:
    without_cost = lines_without_cost(payload, report)
    if issues:
        return False, "qa_failed", blocked_reason(report, issues, None, 0.0)
    if report.changeset is None:
        return False, "empty_changeset", "No hay nada que escribir en este plan."
    if report.outcome.status == ESCALATED:
        return False, "financial_threshold_escalated", blocked_reason(report, [], None, threshold)
    if without_cost:
        return (
            False,
            "missing_unit_cost",
            blocked_reason(report, [], None, threshold, without_cost=without_cost),
        )
    if not signing_configured and not unsigned_allowed:
        return False, "secret_not_configured", "LINCHPIN_APPROVAL_SECRET no configurada en el servidor."
    return True, None, ""


def build_cockpit_lifecycle(
    decision_state: str,
    *,
    payload: dict | None = None,
    report=None,
    issues: tuple[str, ...] | list[str] = (),
    threshold: float = 50_000.0,
    signing_configured: bool = False,
    unsigned_allowed: bool = False,
) -> StateSnapshot:
    if decision_state == STATE_APPROVED:
        return COCKPIT_DECISION_MACHINE.snapshot(
            STATE_APPROVED,
            enabled_actions=("rollback", "export_gemelo", "export_aplicada"),
            reason_code=STATE_APPROVED,
        )
    can_approve, block_code, block_msg = (
        plan_gate_status(
            payload,
            report,
            list(issues),
            threshold,
            signing_configured=signing_configured,
            unsigned_allowed=unsigned_allowed,
        )
        if payload is not None and report is not None
        else (False, "plan_uncomputed", "")
    )
    enabled = ("solve", "approve_t2", "export_gemelo") if can_approve else ("solve", "export_gemelo")
    recovery = "rollback_or_edit_plan" if block_code else None
    return COCKPIT_DECISION_MACHINE.snapshot(
        decision_state,
        enabled_actions=enabled,
        blocking_reasons=(block_msg,) if block_msg else (),
        reason_code=block_code or decision_state,
        recovery_action=recovery,
    )


def _status(line) -> str:
    if line.override_of is not None and line.restock_qty == 0:
        return STATUS_EXCLUDED
    if line.restock_qty > 0:
        return STATUS_OUT_OF_STOCK if line.position <= 0 else STATUS_ORDER
    return STATUS_IN_BAND


def _engine_qty(line) -> float:
    return line.restock_qty if line.override_of is None else line.override_of


def _path_entry(
    id_: str,
    label: str,
    summary: str,
    tradeoff: str,
    *,
    qty: float,
    cost: float | None,
    resulting_position: float,
    recommended: bool,
    kind: str,
    override: dict | None,
) -> dict:
    return {
        "id": id_,
        "label": label,
        "summary": summary,
        "tradeoff": tradeoff,
        "qty": qty,
        "order_value": None if cost is None else round(qty * cost, 2),
        "resulting_position": round(resulting_position, 2),
        "recommended": recommended,
        "kind": kind,
        "override": override,
    }


def _bounded_paths(line, cost: float | None) -> list[dict]:
    """Tres caminos deterministas acotados por línea (0 cálculos en navegador)."""
    engine_qty = _engine_qty(line)
    if engine_qty > 0:
        engine_val = None if cost is None else round(engine_qty * cost, 2)
        if line.trigger is not None and line.position < line.trigger and (line.trigger - line.position) < engine_qty:
            bounded_qty = round(line.trigger - line.position, 2)
            bounded_label = f"Cobertura mínima al disparador ({fmt_number(bounded_qty)} u.)"
            bounded_summary = f"Cubre solo el faltante hasta el punto de reorden ({fmt_number(line.trigger)})."
        else:
            bounded_qty = round(engine_qty * 0.5, 2)
            bounded_label = f"Pedido acotado al 50% ({fmt_number(bounded_qty)} u.)"
            bounded_summary = "Divide el lote del motor para reducir capital inmovilizado inmediato."
        bounded_val = None if cost is None else round(bounded_qty * cost, 2)
        gap_if_defer = max(round(line.target - line.position, 2), 0.0)
        return [
            _path_entry(
                "aplicar_motor",
                f"Seguir propuesta del motor ({fmt_number(engine_qty)} u.)",
                f"Lleva la posición de {fmt_number(line.position)} a {fmt_number(line.target)}.",
                (
                    f"Capital del pedido: {fmt_number(engine_val)} (moneda de la planilla)."
                    if engine_val is not None
                    else "Sin costo en la planilla."
                ),
                qty=engine_qty,
                cost=cost,
                resulting_position=line.position + engine_qty,
                recommended=True,
                kind="motor",
                override=None,
            ),
            _path_entry(
                "cobertura_minima",
                bounded_label,
                bounded_summary,
                (
                    f"Capital parcial: {fmt_number(bounded_val)}; quedan {fmt_number(round(engine_qty - bounded_qty, 2))} u. bajo el objetivo."
                    if bounded_val is not None
                    else f"Quedan {fmt_number(round(engine_qty - bounded_qty, 2))} u. bajo el objetivo."
                ),
                qty=bounded_qty,
                cost=cost,
                resulting_position=line.position + bounded_qty,
                recommended=False,
                kind="acotado",
                override={"qty": bounded_qty, "reason": "Cobertura mínima acotada"},
            ),
            _path_entry(
                "no_ahora",
                "No ahora (excluir línea con motivo)",
                f"Deja el pedido en 0 u.; posición se mantiene en {fmt_number(line.position)}.",
                f"Brecha sin cubrir frente al objetivo: {fmt_number(gap_if_defer)} u.",
                qty=0.0,
                cost=cost,
                resulting_position=line.position,
                recommended=False,
                kind="diferir",
                override={"qty": 0.0, "reason": ""},
            ),
        ]

    # Línea en banda: 3 opciones acotadas sin dead-end
    return [
        _path_entry(
            "mantener_banda",
            "Mantener en banda (0 u.)",
            f"La posición ({fmt_number(line.position)}) ya cubre el disparador/objetivo.",
            "Sin capital comprometido ni escritura en planilla.",
            qty=0.0,
            cost=cost,
            resulting_position=line.position,
            recommended=True,
            kind="motor",
            override=None,
        ),
        _path_entry(
            "reposicion_preventiva",
            "Agregar reposición mínima (1 u.)",
            "Incorpora una unidad como ajuste explícito con motivo registrado.",
            "Útil solo ante pico no reflejado en la planilla; podés ajustar la cantidad.",
            qty=1.0,
            cost=cost,
            resulting_position=line.position + 1.0,
            recommended=False,
            kind="acotado",
            override={"qty": 1.0, "reason": "Reposición preventiva"},
        ),
        _path_entry(
            "simular_rama",
            "Simular cambio de parámetros en rama aislada",
            "Evalúa otro factor/cobertura desde Consulta y simulación sin tocar la sesión base.",
            "Cero efecto en la planilla firmable.",
            qty=0.0,
            cost=cost,
            resulting_position=line.position,
            recommended=False,
            kind="rama",
            override=None,
        ),
    ]


def _line(line, row, report, *, name: str, reason: str, order_letter: str) -> dict:
    cost = row.cost
    return {
        "sku": line.sku,
        "name": name,
        "row": row.row,
        "cell": f"{order_letter}{row.row}",
        "on_hand": line.on_hand,
        "on_order": line.on_order,
        "position": line.position,
        "trigger": line.trigger,
        "target": line.target,
        "restock_qty": line.restock_qty,
        "engine_qty": _engine_qty(line),
        "overridden": line.override_of is not None,
        "reason": reason,
        "unit_cost": cost,
        "order_value": None if cost is None else round(line.restock_qty * cost, 2),
        "source": line.source,
        "status": _status(line),
        "evidence": line_evidence(line, mode=report.mode, cover_periods=report.cover_periods,
                                  order_up_to_factor=report.order_up_to_factor),
        "paths": _bounded_paths(line, cost),
    }


def _comparative_diff(lines: list[dict], exceptions: list[str], changeset_dict: dict | None) -> dict:
    """Tabla comparativa previa a firma: planilla actual vs motor vs propuesta a firmar."""
    by_sku = {ln["sku"]: ln for ln in lines}
    writes_by_cell = {w["cell"]: w for w in (changeset_dict or {}).get("writes", [])}
    rows = []
    engine_units = 0.0
    proposed_units = 0.0
    engine_value = 0.0
    proposed_value = 0.0
    all_have_cost = True
    for sku in exceptions:
        ln = by_sku[sku]
        write = writes_by_cell.get(ln["cell"])
        cost = ln["unit_cost"]
        eng_qty = ln["engine_qty"]
        prop_qty = ln["restock_qty"]
        eng_val = None if cost is None else round(eng_qty * cost, 2)
        prop_val = None if cost is None else round(prop_qty * cost, 2)
        if cost is None and (eng_qty > 0 or prop_qty > 0):
            all_have_cost = False
        engine_units += eng_qty
        proposed_units += prop_qty
        if eng_val is not None:
            engine_value += eng_val
        if prop_val is not None:
            proposed_value += prop_val
        rows.append({
            "sku": sku,
            "name": ln["name"],
            "cell": ln["cell"],
            "before": write["before"] if write else None,
            "engine_qty": eng_qty,
            "proposed_qty": prop_qty,
            "delta_qty": round(prop_qty - eng_qty, 2),
            "engine_value": eng_val,
            "proposed_value": prop_val,
            "delta_value": None if (eng_val is None or prop_val is None) else round(prop_val - eng_val, 2),
            "status": ln["status"],
            "overridden": ln["overridden"],
            "reason": ln["reason"],
        })
    return {
        "rows": rows,
        "totals": {
            "engine_units": round(engine_units, 2),
            "proposed_units": round(proposed_units, 2),
            "delta_units": round(proposed_units - engine_units, 2),
            "engine_value": round(engine_value, 2) if all_have_cost and rows else None,
            "proposed_value": round(proposed_value, 2) if all_have_cost and rows else None,
            "delta_value": round(proposed_value - engine_value, 2) if all_have_cost and rows else None,
            "n_writes": len((changeset_dict or {}).get("writes", [])),
            "n_guards": len((changeset_dict or {}).get("guards", [])),
            "n_overridden": sum(1 for r in rows if r["overridden"]),
        },
    }


def _exceptions(report, cost_by_sku: dict[str, float]) -> list[str]:
    """Lineas que piden una decision, de mayor a menor valor del pedido que calculo el motor.

    Se ordena por el numero del MOTOR y no por el ajustado, para que la bandeja no
    se reordene mientras la persona corrige cantidades. Las lineas sin costo van
    despues, por unidades: el valor no se inventa.
    """
    pending = [ln for ln in report.lines if ln.restock_qty > 0 or ln.override_of is not None]

    def key(line):
        cost = cost_by_sku.get(line.sku)
        qty = _engine_qty(line)
        return (cost is None, -(qty * cost) if cost is not None else 0.0, -qty, line.sku)

    return [ln.sku for ln in sorted(pending, key=key)]


def _changeset(changeset) -> dict | None:
    if changeset is None:
        return None
    return {
        "key": changeset.idempotency_key,
        "content_hash": changeset.content_hash,
        "risk_tier": changeset.risk_tier,
        "target": changeset.target,
        "reason": changeset.reason,
        "writes": [{"cell": c.field, "before": c.before, "after": c.after}
                   for c in changeset.changes if not c.is_noop],
        # Celdas de ENTRADA del plan, preparadas sin cambio: si alguna es distinta al
        # aplicar, el conector rechaza la escritura (la planilla cambio desde el calculo).
        "guards": [{"cell": c.field, "value": c.before} for c in changeset.changes if c.is_noop],
    }


def _escalation(report, value: float | None, threshold: float) -> dict:
    escalated = report.outcome.status == ESCALATED
    packet = report.outcome.escalation if escalated else None
    return {
        "escalated": escalated,
        "value": value,
        "threshold": threshold,
        "reason": packet.reason if packet else "",
        "route_to": packet.route_to if packet else "",
        "sla": packet.sla if packet else "",
    }


def lines_without_cost(payload: dict, report) -> int:
    """Lineas que piden sin un costo valido (vacio, cero o negativo): su valor no se puede medir.

    Con una sola, el valor del plan es una cota inferior. La misma definicion de costo valido
    que usa el Pre-Flight (``src/preflight::costo_valido``).
    """
    cost = {row.sku: row.cost for row in payload["rows"]}
    return sum(1 for ln in report.lines if ln.restock_qty > 0 and costo_valido(cost.get(ln.sku)) is None)


def blocked_reason(report, issues: list[str], value: float | None, threshold: float, *, without_cost: int = 0) -> str:
    """Por que este plan no se puede firmar con un clic, o ``""`` si se puede.

    Un plan que supera el umbral va a Finanzas aunque le falten costos: lo valorizado ya alcanza.
    Uno que queda bajo el umbral solo se firma aca si todas sus lineas con pedido tienen costo.
    """
    if issues:
        return "El control de calidad del motor encontró problemas: " + "; ".join(issues)
    if report.changeset is None:
        return "No hay nada que escribir: ninguna línea queda bajo su objetivo."
    if report.outcome.status == ESCALATED:
        return (f"Supera el umbral financiero ({fmt_number(value or 0.0)} > {fmt_number(threshold)}): "
                "requiere firma de Finanzas. El cockpit no firma ese nivel.")
    if without_cost:
        return (f"{without_cost} línea(s) con pedido no tienen costo, o lo tienen en cero: el valor del plan es una "
                f"cota inferior y no alcanza para afirmar que está bajo el umbral financiero de {fmt_number(threshold)}. "
                "Completá el costo en la planilla, o excluí esas líneas con un ajuste.")
    return ""


def plan_to_dict(session: str, payload: dict, report, *, labels: dict, reasons: dict,
                 financial_threshold: float, issues: list[str]) -> dict:
    """El plan completo para la pagina. ``labels`` es fila -> nombre; ``reasons``, sku -> motivo."""
    rows = {row.sku: row for row in payload["rows"]}
    cost_by_sku = {sku: row.cost for sku, row in rows.items() if row.cost is not None}
    lines = [
        _line(ln, rows[ln.sku], report, name=labels.get(str(rows[ln.sku].row), ""),
              reason=reasons.get(ln.sku, ""), order_letter=payload["order_col_letter"])
        for ln in report.lines
    ]
    planned = {ln.sku for ln in report.lines}
    signal = "demanda" if report.mode == "demand-cover" else "punto de reorden"
    value = round(sum(ln["order_value"] for ln in lines if ln["order_value"] is not None), 2) if cost_by_sku else None
    without_cost = lines_without_cost(payload, report)
    blocked = blocked_reason(report, issues, value, financial_threshold, without_cost=without_cost)
    exceptions = _exceptions(report, cost_by_sku)
    changeset_dict = _changeset(report.changeset)
    return {
        "session": session,
        "mode": report.mode,
        "params": {"cover_periods": report.cover_periods, "order_up_to_factor": report.order_up_to_factor,
                   "financial_threshold": financial_threshold},
        "summary": report.summary,
        "lines": lines,
        "exceptions": exceptions,
        "ranking": {"basis": "valor" if cost_by_sku else "unidades"},
        "unplanned": [{"sku": row.sku, "name": labels.get(str(row.row), ""), "row": row.row,
                       "why": f"sin {signal} en la planilla"}
                      for row in payload["rows"] if row.sku not in planned],
        "totals": {
            "n_lines": len(lines),
            "n_restock": report.n_restock,
            "units": report.total_restock,
            "value": value,
            "lines_without_cost": without_cost,
            "n_overridden": sum(1 for ln in lines if ln["overridden"]),
            "n_unplanned": report.n_unplanned,
            "n_skipped_rows": report.n_skipped_rows,
            "n_total_rows": report.n_total_rows,
            "n_netted": report.n_netted,
        },
        "changeset": changeset_dict,
        "comparative_diff": _comparative_diff(lines, exceptions, changeset_dict),
        "approval_ttl_seconds": writeback.APPROVAL_TTL_SECONDS,
        "escalation": _escalation(report, value, financial_threshold),
        "qa_issues": issues,
        "approvable": not blocked,
        "blocked_reason": blocked,
    }
