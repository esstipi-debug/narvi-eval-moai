#!/usr/bin/env python
"""Lee los flujos de eventos de los modulos, los verifica con el contrato y los deja en ``eventos.json``.

Cada modulo publica sus eventos en el sobre comun (contrato ``event-envelope/1``). El verificador es
el de referencia del contrato, en Mellon (``contracts/event-envelope/envelope.py``): se carga desde su
archivo, igual que ``leer_catalogo.py`` carga el lector del catalogo. Si un flujo no verifica, no se
escribe nada: la Plataforma no muestra una cadena rota.

De cada sobre pasa el rol de quien actuo, nunca su sello: la Plataforma agrega por rol, turno o
activo, y no ordena ni califica personas.

Uso:
    python leer_eventos.py                          # los flujos de eventos/*.jsonl
    python leer_eventos.py otro.jsonl --salida x.json
Despues: ``python armar.py``.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

AQUI = Path(__file__).resolve().parent
CONTRATO_POR_DEFECTO = Path(
    os.environ.get("NARVI_MELLON_CONTRACT_PATH")
    or str(AQUI.parent / "contracts" / "event-envelope" / "envelope.py")
)

_CLAVES_PROHIBIDAS_PERSONA = frozenset({
    "user",
    "user_id",
    "usuario",
    "usuario_resolutor",
    "operator",
    "operator_id",
    "person",
    "person_id",
    "employee",
    "employee_id",
    "approver",
    "approver_id",
    "worker",
    "worker_id",
    "nombre",
    "name",
    "email",
})
_TIPOS_OBJETO_PERSONA = frozenset({"person", "user", "operator", "employee", "worker", "individual"})
_ACCIONES_DESPLIEGUE = frozenset({"capped", "promoted", "demoted"})
_ESTADOS_CARGA_TURNO = frozenset({"NORMAL", "THROTTLED_DIGEST", "SATURATED_PAUSE"})
_ACCIONES_CANDADO = frozenset({"acquired", "blocked_overwrite", "released"})


def cargar_verificador(ruta: Path):
    """El modulo ``envelope.py`` del contrato, cargado desde su archivo."""
    spec = importlib.util.spec_from_file_location("sobre_de_eventos", ruta)
    if spec is None or spec.loader is None:
        raise FileNotFoundError(f"no encuentro el verificador del contrato en {ruta}")
    modulo = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = modulo
    spec.loader.exec_module(modulo)
    return modulo


def leer(rutas: list[Path], verificador) -> tuple[list[tuple[Path, list[dict]]], list[str]]:
    """Cada flujo leido y verificado. Una linea ilegible o una cadena rota es un error, y se informa con su archivo."""
    flujos, errores = [], []
    for ruta in rutas:
        try:
            sobres = verificador.read_jsonl(ruta)
        except (OSError, ValueError) as exc:
            errores.append(str(exc))
            continue
        problemas = verificador.verify_stream(sobres)
        if not problemas:
            for idx, sobre in enumerate(sobres, start=1):
                err = validar_sobre_gobernanza(sobre)
                if err:
                    problemas.append(f"envelope {idx}: {err}")
        errores += [f"{ruta.name}: {problema}" for problema in problemas]
        if not problemas:
            flujos.append((ruta, sobres))
    return flujos, errores


def _por_clase(sobres: list[dict]) -> dict[str, int]:
    conteo: dict[str, int] = {}
    for sobre in sobres:
        conteo[sobre["kind"]] = conteo.get(sobre["kind"], 0) + 1
    return dict(sorted(conteo.items()))


def _vista(sobre: dict) -> dict[str, Any]:
    return {
        "productor": sobre["producer"],
        "flujo": sobre["stream"],
        "seq": sobre["seq"],
        "clase": sobre["kind"],
        "tipo": sobre["event_type"],
        "resumen": sobre["summary"],
        "cuando": sobre["occurred_at"],
        "objetos": sobre["objects"],
        "rol": sobre["actor"]["role"],
        "firma": sobre["signature_ref"],
    }


def _resumen_flota_y_controles(flujos: list[tuple[Path, list[dict]]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Extrae telemetría de flota de agentes (Regla 7) y controles Sting/Doc/Recovery sin exponer sellos."""
    flota: list[dict[str, Any]] = []
    ctrl: dict[str, Any] = {
        "irb12_score": None,
        "irb12_banda": None,
        "canarios_tasa_bps": 0,
        "canarios_perdidos": 0,
        "captura_min_bps": None,
        "docs_verificados": 0,
        "docs_bloqueados": 0,
        "pausas_cobranza": 0,
    }
    tiene_intake = False
    intake_paquetes_verificados = 0
    intake_filas_cuarentena = 0
    intake_alertas = 0
    for _, sobres in flujos:
        for sobre in sobres:
            et = sobre.get("event_type", "")
            p = sobre.get("payload") or {}
            if et.startswith("agent.fleet.") and "agent_id" in p:
                flota.append({
                    "agent_id": str(p["agent_id"]),
                    "productor": str(p.get("producer") or sobre["producer"]),
                    "propuestas": int(p.get("total_proposals", 0)),
                    "aceptacion_bps": int(p.get("accept_rate_bps", 0)),
                    "override_bps": int(p.get("override_rate_bps", 0)),
                    "rechazo_bps": int(p.get("reject_rate_bps", 0)),
                    "reversion_bps": int(p.get("unwind_rate_bps", 0)),
                    "tokens": int(p.get("total_tokens", 0)),
                    "presupuesto_tokens": p.get("token_budget"),
                    "presupuesto_excedido": bool(p.get("budget_exceeded", False)),
                    "latencia_media_ms": int(p.get("avg_latency_ms", 0)),
                    "alerta": sobre.get("kind") == "alert",
                })
            elif et.startswith("sting.irb12."):
                ctrl["irb12_score"] = int(p.get("total_score", 0))
                ctrl["irb12_banda"] = str(p.get("band") or "")
            elif et.startswith("sting.canary."):
                ctrl["canarios_tasa_bps"] = max(ctrl["canarios_tasa_bps"], int(p.get("canary_rate_bps", 0)))
                ctrl["canarios_perdidos"] += int(p.get("missed", 0))
            elif et.startswith("sting.capture."):
                cap = int(p.get("capture_rate_bps", 0))
                ctrl["captura_min_bps"] = cap if ctrl["captura_min_bps"] is None else min(ctrl["captura_min_bps"], cap)
            elif et.startswith("doc."):
                if p.get("status") == "promoted":
                    ctrl["docs_verificados"] += 1
                else:
                    ctrl["docs_bloqueados"] += 1
            elif et == "collections.dispute_pause" and p.get("pause_collections"):
                ctrl["pausas_cobranza"] += 1
            elif et.startswith("intake."):
                tiene_intake = True
                if p.get("verified", True):
                    intake_paquetes_verificados += 1
                intake_filas_cuarentena += int(p.get("quarantine_rows", 0))
                if sobre.get("kind") == "alert":
                    intake_alertas += 1
    if tiene_intake:
        ctrl["intake_paquetes_verificados"] = intake_paquetes_verificados
        ctrl["intake_filas_cuarentena"] = intake_filas_cuarentena
        ctrl["intake_alertas"] = intake_alertas
    flota.sort(key=lambda x: (x["productor"], x["agent_id"]))
    return flota, ctrl


def _entero_estricto(valor: Any, campo: str, *, minimo: int = 0, maximo: int | None = None) -> int:
    if isinstance(valor, bool) or not isinstance(valor, int):
        raise TypeError(f"{campo} debe ser entero sin flotantes ni booleanos, recibido {type(valor).__name__}")
    if valor < minimo:
        raise ValueError(f"{campo} debe ser >= {minimo}, recibido {valor}")
    if maximo is not None and valor > maximo:
        raise ValueError(f"{campo} debe ser <= {maximo}, recibido {valor}")
    return valor


def _texto_no_vacio(valor: Any, campo: str) -> str:
    if not isinstance(valor, str) or not valor.strip():
        raise ValueError(f"{campo} debe ser texto no vacio")
    return valor.strip()


def _buscar_clave_persona(valor: Any, contexto: str = "payload") -> str | None:
    if isinstance(valor, dict):
        for clave, item in valor.items():
            if str(clave).strip().lower() in _CLAVES_PROHIBIDAS_PERSONA:
                return f"{contexto}: clave personal prohibida {clave!r} (BetrVG §87)"
            hallado = _buscar_clave_persona(item, f"{contexto}.{clave}")
            if hallado:
                return hallado
    elif isinstance(valor, (list, tuple)):
        for idx, item in enumerate(valor):
            hallado = _buscar_clave_persona(item, f"{contexto}[{idx}]")
            if hallado:
                return hallado
    return None


def validar_sobre_gobernanza(sobre: dict[str, Any]) -> str | None:
    """Valida fail-closed los sobres ``governance.*`` (cero flotantes y cero IDs personales por turno)."""
    et = str(sobre.get("event_type") or "")
    if not et.startswith("governance."):
        return None
    p = sobre.get("payload")
    if not isinstance(p, dict):
        return f"{et}: payload de gobernanza debe ser un objeto"
    try:
        if et.startswith("governance.deployment_level."):
            _texto_no_vacio(p.get("workflow_id"), "workflow_id")
            accion = _texto_no_vacio(p.get("action"), "action")
            if accion not in _ACCIONES_DESPLIEGUE:
                return f"{et}: action invalida {accion!r}"
            _entero_estricto(p.get("level"), "level", minimo=0, maximo=5)
            _entero_estricto(p.get("max_allowed_level"), "max_allowed_level", minimo=0, maximo=5)
            _texto_no_vacio(p.get("reason_code"), "reason_code")
        elif et.startswith("governance.shift_load."):
            err_persona = _buscar_clave_persona(p, "payload")
            if err_persona:
                return f"{et}: {err_persona}"
            for obj in sobre.get("objects") or ():
                if isinstance(obj, dict) and str(obj.get("type") or "").strip().lower() in _TIPOS_OBJETO_PERSONA:
                    return f"{et}: objeto personal prohibido en carga por turno (BetrVG §87)"
            _texto_no_vacio(p.get("workflow_class"), "workflow_class")
            _texto_no_vacio(p.get("shift_id"), "shift_id")
            estado = _texto_no_vacio(p.get("state"), "state")
            if estado not in _ESTADOS_CARGA_TURNO:
                return f"{et}: state invalido {estado!r}"
            if not isinstance(p.get("trigger_reasons"), (list, tuple)):
                return f"{et}: trigger_reasons debe ser lista"
            _entero_estricto(p.get("pending_t2_count"), "pending_t2_count")
            _entero_estricto(p.get("reviews_last_hour"), "reviews_last_hour")
            _entero_estricto(p.get("ttl_expiry_rate_bps"), "ttl_expiry_rate_bps", maximo=10_000)
            _entero_estricto(p.get("after_hours_share_bps"), "after_hours_share_bps", maximo=10_000)
            _entero_estricto(p.get("materiality_floor_minor"), "materiality_floor_minor")
        elif et.startswith("governance.intervention_lock."):
            accion = et.rsplit(".", 1)[-1]
            if accion not in _ACCIONES_CANDADO:
                return f"{et}: evento de candado desconocido {accion!r}"
            _texto_no_vacio(p.get("lock_id"), "lock_id")
            _texto_no_vacio(p.get("target"), "target")
            _texto_no_vacio(p.get("entity_id"), "entity_id")
            _texto_no_vacio(p.get("field"), "field")
            _texto_no_vacio(p.get("duty_class"), "duty_class")
            _texto_no_vacio(p.get("reason_code"), "reason_code")
            _entero_estricto(p.get("created_at_epoch"), "created_at_epoch")
            _entero_estricto(p.get("expires_at_epoch"), "expires_at_epoch", minimo=1)
    except (TypeError, ValueError) as exc:
        return f"{et}: {exc}"
    return None


def _epoch_a_utc(epoch: int) -> str:
    if epoch <= 0:
        return ""
    try:
        return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, OverflowError, ValueError):
        return ""


def _resumen_limites_gobernanza(flujos: list[tuple[Path, list[dict]]]) -> dict[str, Any]:
    """Agrega las 3 familias de limites de gobernanza sin sellos ni datos personales."""
    despliegue_map: dict[tuple[str, str], dict[str, Any]] = {}
    turnos_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    candados_map: dict[tuple[str, str], dict[str, Any]] = {}
    total_eventos = 0

    ordenados = sorted(
        (
            (str(sobre.get("occurred_at") or ""), str(sobre.get("producer") or ""), int(sobre.get("seq") or 0), sobre)
            for _, sobres in flujos
            for sobre in sobres
        ),
        key=lambda item: (item[0], item[1], item[2]),
    )

    for cuando, productor, _, sobre in ordenados:
        et = str(sobre.get("event_type") or "")
        if not et.startswith(("governance.deployment_level.", "governance.shift_load.", "governance.intervention_lock.")):
            continue
        err = validar_sobre_gobernanza(sobre)
        if err:
            raise ValueError(err)
        total_eventos += 1
        p = sobre["payload"]
        rol = str((sobre.get("actor") or {}).get("role") or "")

        if et.startswith("governance.deployment_level."):
            wf_id = str(p["workflow_id"])
            accion = str(p["action"])
            nivel = _entero_estricto(p["level"], "level", minimo=0, maximo=5)
            maximo = _entero_estricto(p["max_allowed_level"], "max_allowed_level", minimo=0, maximo=5)
            clave = (productor, wf_id)
            actual = despliegue_map.get(clave) or {
                "workflow_id": wf_id,
                "productor": productor,
                "peldano_actual": nivel,
                "peldano_maximo": maximo,
                "accion": accion,
                "motivo": str(p["reason_code"]),
                "degradaciones": 0,
                "topes": 0,
                "promociones": 0,
                "topado": False,
                "alerta": False,
                "cuando": cuando,
                "rol": rol,
            }
            if accion == "demoted":
                actual["degradaciones"] += 1
            elif accion == "capped":
                actual["topes"] += 1
            elif accion == "promoted":
                actual["promociones"] += 1
            actual["peldano_actual"] = nivel
            actual["peldano_maximo"] = maximo
            actual["accion"] = accion
            actual["motivo"] = str(p["reason_code"])
            actual["topado"] = accion == "capped"
            actual["alerta"] = (accion == "demoted") or (sobre.get("kind") == "alert")
            actual["cuando"] = cuando
            actual["rol"] = rol
            despliegue_map[clave] = actual

        elif et.startswith("governance.shift_load."):
            wf_cls = str(p["workflow_class"])
            turno = str(p["shift_id"])
            estado = str(p["state"])
            turnos_map[(productor, wf_cls, turno)] = {
                "workflow_class": wf_cls,
                "shift_id": turno,
                "productor": productor,
                "estado": estado,
                "motivos": [str(x) for x in p["trigger_reasons"]],
                "cola_pendiente": _entero_estricto(p["pending_t2_count"], "pending_t2_count"),
                "revisiones_hora": _entero_estricto(p["reviews_last_hour"], "reviews_last_hour"),
                "vencimientos_bps": _entero_estricto(p["ttl_expiry_rate_bps"], "ttl_expiry_rate_bps", maximo=10_000),
                "fuera_horario_bps": _entero_estricto(p["after_hours_share_bps"], "after_hours_share_bps", maximo=10_000),
                "piso_materialidad_minor": _entero_estricto(p["materiality_floor_minor"], "materiality_floor_minor"),
                "alerta": estado in ("THROTTLED_DIGEST", "SATURATED_PAUSE") or sobre.get("kind") == "alert",
                "saturado": estado == "SATURATED_PAUSE",
                "cuando": cuando,
            }

        elif et.startswith("governance.intervention_lock."):
            lock_id = str(p["lock_id"])
            accion = et.rsplit(".", 1)[-1]
            creado = _entero_estricto(p["created_at_epoch"], "created_at_epoch")
            vence = _entero_estricto(p["expires_at_epoch"], "expires_at_epoch", minimo=1)
            clave_c = (productor, lock_id)
            candado = candados_map.get(clave_c) or {
                "lock_id": lock_id,
                "productor": productor,
                "target": str(p["target"]),
                "entity_id": str(p["entity_id"]),
                "campo": str(p["field"]),
                "deber": str(p["duty_class"]),
                "motivo": str(p["reason_code"]),
                "creado_epoch": creado,
                "vence_epoch": vence,
                "vence_utc": _epoch_a_utc(vence),
                "activo": True,
                "estado": "active",
                "intentos_bloqueados": 0,
                "rol": rol,
                "alerta": True,
                "cuando": cuando,
            }
            candado.update({
                "target": str(p["target"]),
                "entity_id": str(p["entity_id"]),
                "campo": str(p["field"]),
                "deber": str(p["duty_class"]),
                "motivo": str(p["reason_code"]),
                "creado_epoch": creado,
                "vence_epoch": vence,
                "vence_utc": _epoch_a_utc(vence),
                "cuando": cuando,
            })
            if accion == "acquired":
                candado["activo"] = True
                candado["estado"] = "active"
                candado["rol"] = rol
            elif accion == "blocked_overwrite":
                candado["intentos_bloqueados"] += 1
            elif accion == "released":
                candado["activo"] = False
                candado["estado"] = "released"
                candado["liberado_rol"] = rol
            candado["alerta"] = candado["intentos_bloqueados"] > 0 or candado["activo"]
            candados_map[clave_c] = candado

    despliegue = sorted(despliegue_map.values(), key=lambda x: (not x["alerta"], x["productor"], x["workflow_id"]))
    turnos = sorted(
        turnos_map.values(),
        key=lambda x: (not x["saturado"], not x["alerta"], x["productor"], x["workflow_class"], x["shift_id"]),
    )
    candados = sorted(
        candados_map.values(),
        key=lambda x: (x["intentos_bloqueados"] == 0, not x["activo"], x["productor"], x["lock_id"]),
    )
    degradados = sum(1 for x in despliegue if x["accion"] == "demoted")
    topados = sum(1 for x in despliegue if x["topado"])
    frenados = sum(1 for x in turnos if x["estado"] == "THROTTLED_DIGEST")
    saturados = sum(1 for x in turnos if x["estado"] == "SATURATED_PAUSE")
    activos = sum(1 for x in candados if x["activo"])
    bloqueados = sum(x["intentos_bloqueados"] for x in candados)

    return {
        "despliegue": despliegue,
        "turnos": turnos,
        "candados": candados,
        "resumen": {
            "total_eventos": total_eventos,
            "alertas_activas": degradados + frenados + saturados + bloqueados,
            "workflows_total": len(despliegue),
            "workflows_degradados": degradados,
            "workflows_topados": topados,
            "turnos_total": len(turnos),
            "turnos_frenados": frenados,
            "turnos_saturados": saturados,
            "candados_total": len(candados),
            "candados_activos": activos,
            "candados_liberados": sum(1 for x in candados if not x["activo"]),
            "sobrescrituras_bloqueadas": bloqueados,
        },
    }


def resumen(flujos: list[tuple[Path, list[dict]]], contrato: str, verificador: dict) -> dict[str, Any]:
    """Lo que la Plataforma necesita: cada flujo con sus conteos, sobres en orden y vista de flota."""
    tabla = []
    for ruta, sobres in flujos:
        if not sobres:
            continue
        tabla.append({
            "archivo": ruta.name,
            "productor": sobres[0]["producer"],
            "flujo": sobres[0]["stream"],
            "sobres": len(sobres),
            "desde": sobres[0]["occurred_at"],
            "hasta": sobres[-1]["occurred_at"],
            "ultima_huella": sobres[-1]["hash"],
            "por_clase": _por_clase(sobres),
        })
    vistas = sorted(
        (_vista(sobre) for _, sobres in flujos for sobre in sobres),
        key=lambda v: (v["cuando"], v["productor"], v["seq"]),
    )
    flota, controles = _resumen_flota_y_controles(flujos)
    limites = _resumen_limites_gobernanza(flujos)
    return {
        "contrato": contrato,
        "verificador": verificador,
        "flujos": tabla,
        "sobres": vistas,
        "flota_agentes": flota,
        "vigilancia_controles": controles,
        "limites_gobernanza": limites,
    }


def _commit(repo: Path) -> str | None:
    target = repo
    while target != target.parent and not (target / ".git").exists():
        target = target.parent
    if not (target / ".git").exists():
        return "eval-export"
    try:
        proceso = subprocess.run(
            ["git", "-C", str(target), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return "eval-export"
    return proceso.stdout.strip() or "eval-export"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("flujos", nargs="*", help="archivos JSON Lines; por omision, eventos/*.jsonl")
    ap.add_argument("--contrato", default=str(CONTRATO_POR_DEFECTO), help="envelope.py del contrato, en Mellon")
    ap.add_argument("--salida", default=str(AQUI / "eventos.json"))
    a = ap.parse_args(argv)

    ruta_contrato = Path(a.contrato).resolve()
    verificador = cargar_verificador(ruta_contrato)
    rutas = [Path(r) for r in a.flujos] or sorted((AQUI / "eventos").glob("*.jsonl"))
    if not rutas:
        print("No hay flujos para leer.", file=sys.stderr)
        return 1
    flujos, errores = leer(rutas, verificador)
    if errores:
        print("Un flujo no verifica; no se escribe:", *errores, sep="\n  ", file=sys.stderr)
        return 1
    origen = {"repo": "mellon", "archivo": "contracts/event-envelope/envelope.py", "commit": _commit(ruta_contrato.parent)}
    datos = resumen(flujos, verificador.CONTRACT, origen)
    Path(a.salida).write_text(json.dumps(datos, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{len(datos['sobres'])} sobres de {len(datos['flujos'])} flujos, verificados con {verificador.CONTRACT}")
    for flujo in datos["flujos"]:
        print(f"  {flujo['productor'] + '/' + flujo['flujo']:<34} {flujo['sobres']:>3}  {flujo['por_clase']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
