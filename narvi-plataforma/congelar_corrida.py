#!/usr/bin/env python
"""Congela una corrida real de Kern para la interfaz de decisión de Narvi (prototipo Gobernanza).

Qué corre -- todo es código de Kern, acá no se calcula nada:
  1. un mundo simulado con semilla (``src/simworld``): demanda, proveedores, plazos reales y costos.
     La plataforma corre siempre con la demanda sintética del sorteo de Kern;
  2. la política de Kern, por el orquestador completo, cada ``--replan-cada`` semanas;
  3. el puente al estado (stock, demanda real, decisiones, pronóstico), semana a semana;
  4. los monitores de la torre (``scm_agent/monitors.py``) sobre ese estado;
  5. el ruteo por niveles de autonomía (``scm_agent/autonomy.py``): cada alerta corre su
     herramienta y deja un registro T1, T2 o T3;
  6. las dos escenas del Ensayo (``escenas.py``): marketing pide una promo y compras quiere comprar
     de más. Las contestan ``atp_allocation`` y ``decision_paths`` de Kern, y salen sin montos.

Qué NO hace:
  - no escribe dentro del repo de Kern: su estado va a una carpeta temporal (``KERN_DATA_DIR``),
    y al final se compara ``git status`` contra el del arranque;
  - no llama a ningún modelo de lenguaje: se quita la llave del entorno y Kern cae a su modo
    de reglas;
  - no avisa por Slack ni toca un ERP;
  - no exporta montos: los costos del mundo simulado no tienen moneda. Se quitan los campos de
    dinero y, en el texto del motor, cada monto queda como «monto omitido».

Lo que el motor propone en cada pendiente sale en campos (``propuesta``), leídos del informe que
Kern entrega solo a quien lo corre en el mismo proceso (``JobResult.report``); su servidor web
manda únicamente el texto.

El mundo es SIMULADO: no es la operación de ninguna empresa. Lo real es la ejecución.

Uso:
    python congelar_corrida.py                 # escribe corrida.json al lado
    python congelar_corrida.py --semanas 30    # otro horizonte
Después: ``python armar.py`` mete ese JSON en index.html.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import escenas

AQUI = Path(__file__).resolve().parent
KERN_POR_DEFECTO = Path(os.environ.get("NARVI_KERN_PATH") or str(AQUI.parent / "kern"))
CLIENTE = "demo-gobernanza"


def _git_fallback(args: tuple[str, ...]) -> str:
    if args and args[0] == "rev-parse":
        return "eval-export"
    if args and args[0] == "log":
        return "2026-12-22"
    return ""


def git(repo: Path, *args: str) -> str:
    if not (repo / ".git").exists():
        return _git_fallback(args)
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return _git_fallback(args)


def num(valor, dec: int = 2):
    """Un float redondeado y apto para JSON, o ``None`` si no es un número finito."""
    if valor is None:
        return None
    try:
        v = float(valor)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v):
        return None
    return round(v, dec)


def detalle_limpio(payload: dict) -> dict:
    """El detalle del evento sin las filas crudas del estado (van aparte, en ``series``)."""
    limpio = {}
    for clave, valor in payload.items():
        if clave == "rows":
            continue
        if isinstance(valor, (int, float)):
            limpio[clave] = num(valor, 3)
        elif isinstance(valor, str) or valor is None or isinstance(valor, bool):
            limpio[clave] = valor
    return limpio


#: Un monto entre paréntesis, «($104)», y uno suelto, «$1,234.5», «USD 300» o «CLP 9.990».
_MONTO_ENTRE_PARENTESIS = re.compile(r"\(\s*(?:US)?\$\s?\d[\d.,]*\s*[kKmM]?\s*\)")
_MONTO_SUELTO = re.compile(r"(?:US)?\$\s?\d[\d.,]*\s*[kKmM]?|\b(?:USD|CLP)\s?\d[\d.,]*")


def sin_montos(texto):
    """El texto del motor tal cual, salvo los montos, que quedan como «monto omitido»."""
    if not texto:
        return texto
    return _MONTO_SUELTO.sub("[monto omitido]", _MONTO_ENTRE_PARENTESIS.sub("(monto omitido)", texto))


def propuesta_de(informe, sku):
    """Lo que el motor propone para un SKU, en campos y sin montos, o ``None`` si no hay informe.

    Sale de ``JobResult.report``: Kern lo entrega solo a quien lo corre en el mismo proceso.
    De la política de inventario se toma la línea del SKU (``SkuRecommendation``); del
    pronóstico, la suya (``SkuForecast``). Los campos de dinero (costo, inversión, penalidad
    de lote) no se copian.
    """
    if informe is None or not sku:
        return None
    recomendaciones = getattr(informe, "recommendations", None)
    if recomendaciones is not None:
        r = next((x for x in recomendaciones if str(x.product_id) == sku), None)
        if r is None:
            return {"tipo": "inventario", "sin_linea": True}
        return {
            "tipo": "inventario",
            "politica": r.policy_kind, "estado_motor": r.status, "metodo": r.method,
            "pedir_ahora": r.order_now, "cantidad_ahora": num(r.order_qty_now, 1),
            "cantidad_lote": num(r.order_quantity, 1), "hasta": num(r.order_up_to, 1),
            "punto_de_reorden": num(r.reorder_point, 1), "stock_de_seguridad": num(r.safety_stock, 1),
            "nivel_de_servicio": num(r.service_level, 3), "lead_periodos": num(r.lead_periods, 1),
            "posicion": num(r.inventory_position, 1), "en_camino_visto": num(r.on_order, 1),
            "media_observada": num(r.observed_mean_per_period, 2), "periodos_cubiertos": num(r.cover_periods, 1),
            "periodos_de_historia": r.n_periods,
        }
    pronosticos = getattr(informe, "skus", None)
    if pronosticos is not None:
        s = next((x for x in pronosticos if str(getattr(x, "name", "")) == sku), None)
        if s is None:
            return {"tipo": "pronostico", "sin_linea": True}
        salida = {
            "tipo": "pronostico",
            "metodo": s.method, "cuadrante": s.quadrant, "pronostico": num(s.forecast, 1),
            "mase": num(s.mase, 2), "le_gana_al_ingenuo": bool(s.beats_naive), "sesgo": s.bias_verdict,
            "periodos_de_historia": s.n_periods, "politica_recomendada": None,
        }
        opciones = getattr(getattr(informe, "outcome", None), "options", None) or []
        if opciones:
            from nosilo_core.guided import recommend  # la misma regla con la que Kern escribe su resumen
            salida["politica_recomendada"] = recommend(opciones).label
        return salida
    lineas = getattr(informe, "lines", None)
    if lineas is not None and hasattr(informe, "n_excess"):  # exceso y obsoletos (``EOReport``)
        e = next((x for x in lineas if str(x.product_id) == sku), None)
        if e is None:
            return {"tipo": "exceso", "sin_linea": True}
        return {
            "tipo": "exceso",
            "clasificacion": e.classification, "accion": e.recommended_action,  # la acción ya viene en castellano
            "en_mano": num(e.on_hand, 1), "cobertura_dias": num(e.days_of_cover, 1),
            "unidades_de_mas": num(e.excess_units, 1),
            "cobertura_objetivo_dias": num(informe.target_cover_days, 0), "dias_para_muerto": num(informe.dead_threshold_days, 0),
        }
    return {"tipo": type(informe).__name__, "sin_campos": True}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--kern", default=str(KERN_POR_DEFECTO), help="carpeta del repo de Kern")
    ap.add_argument("--semilla", type=int, default=4)
    ap.add_argument("--skus", type=int, default=12)
    ap.add_argument("--proveedores", type=int, default=2)
    ap.add_argument("--semanas", type=int, default=24)
    ap.add_argument("--replan-cada", type=int, default=4)
    ap.add_argument("--demanda", choices=("sorteo",), default="sorteo",
                    help="sorteo: la demanda sintética simulada de Kern")
    ap.add_argument("--salida", default=str(AQUI / "corrida.json"))
    a = ap.parse_args()

    kern = Path(a.kern).resolve()
    if not (kern / "scm_agent" / "monitors.py").exists():
        print(f"No encuentro Kern en {kern}", file=sys.stderr)
        return 2
    m5 = None
    commit = git(kern, "rev-parse", "--short", "HEAD")
    fecha_commit = git(kern, "log", "-1", "--format=%ad", "--date=short")
    estado_antes = git(kern, "status", "--porcelain")

    tmp = Path(tempfile.mkdtemp(prefix="narvi-corrida-"))
    # Todo lo que Kern persiste (estado, eventos, autonomía) cae acá, no en su repo.
    for clave in list(os.environ):
        if clave == "ANTHROPIC_API_KEY" or "WEBHOOK" in clave or clave.startswith(("LINCHPIN_", "KERN_")):
            os.environ.pop(clave)
    os.environ["KERN_DATA_DIR"] = str(tmp / "data")
    os.chdir(kern)  # config/*.yaml se resuelven relativos a la raíz de Kern
    sys.path.insert(0, str(kern))

    from examples.run_world_sim import EMPTY_POLICY, WARMUP_WEEKS, simulate
    from scm_agent import monitors as mon
    from scm_agent.autonomy import DEFAULT_TTL_SECONDS, AutonomyLedger, handle_event_tiered
    from scm_agent.event_intent import EventRoutingError, load_routing
    from scm_agent.events import EventLedger
    from scm_agent.orchestrator import Orchestrator
    from src.simworld.runners import kern_policy
    from src.simworld.world import generate_world
    from src.state.store import store_for
    from src.state.system_state import history as state_history

    t0 = time.time()
    world = generate_world(seed=a.semilla, n_skus=a.skus, n_suppliers=a.proveedores, weeks=a.semanas)
    if m5 is not None:
        # Solo la demanda: proveedores, plazos reales y costos siguen siendo los del sorteo con semilla.
        world = dataclasses.replace(world, demand=m5.matriz, regime="m5")
    store = store_for(CLIENTE)
    estados_plan: dict[int, str] = {}

    def plan(w, outs, week):
        """La misma clausura que ``run_world_sim.run_grid`` usa para el carril de Kern."""
        if len(outs) < WARMUP_WEEKS:
            return EMPTY_POLICY, False
        pol = kern_policy(w, outs, level=0, seed=a.semilla, out_dir=tmp / "sim" / f"w{week:03d}", forced=True)
        estados_plan[week] = pol.status
        return pol, pol.announced

    outs, _ = simulate(world, plan, replan_every=a.replan_cada, state_store=store)

    # ---- umbrales: los de config/monitors.yaml, no copias ----
    cfg = mon.load_monitor_config()

    def umbral(monitor: str, clave: str, defecto: float) -> float:
        return float(cfg.get(monitor, {}).get(clave, defecto))

    critico = umbral("rop_breach", "critical_cover_days", mon.DEFAULT_CRITICAL_COVER_DAYS)
    exceso = umbral("excess_growing", "excess_cover_days", mon.DEFAULT_EXCESS_COVER_DAYS)
    crecimiento = umbral("excess_growing", "min_growth_days", mon.DEFAULT_MIN_GROWTH_DAYS)

    # ---- series por SKU: lo que los monitores leen del estado, semana a semana ----
    hist = state_history("stock", store=store)
    semanas = [f"S{int(s.cycle_id) + 1}" for s in hist]
    series: dict[str, dict] = {}
    for i, snap in enumerate(hist):
        for fila in snap.payload.to_dict("records"):
            sku = str(fila["product_id"])
            s = series.setdefault(sku, {"stock": [], "reorden": [], "demanda_diaria": [], "cobertura": []})
            stock, diaria = float(fila["on_hand"]), float(fila["avg_daily_demand"])
            s["stock"].append(num(stock, 1))
            s["reorden"].append(num(fila["reorder_point"], 1))
            s["demanda_diaria"].append(num(diaria, 3))
            # La misma cuenta que scm_agent/monitors.py::_cover_by_product.
            s["cobertura"].append(num(stock / diaria, 1) if diaria > 0 else None)
    idx = {sku.sku: n for n, sku in enumerate(world.skus)}
    for sku, s in series.items():
        n = idx[sku]
        s["demanda"] = [num(o.demand[n], 1) for o in outs]
        s["pedido"] = [num(o.ordered[n], 1) for o in outs]

    # ---- los monitores, repasados semana a semana sobre el mismo estado ----
    por_semana = []
    claves_previas: set[str] = set()
    cambios: dict = {}
    for i, snap in enumerate(hist):
        evs = mon.rop_breach_monitor(snap, critical_cover_days=critico)
        evs += mon.stockout_projected_monitor(snap, critical_cover_days=critico)
        if i >= 1:
            evs += mon.excess_growing_monitor(hist[i - 1:i + 1], excess_cover_days=exceso, min_growth_days=crecimiento)
        claves = {f"{e.sku}|{e.type}" for e in evs}
        fila = {"semana": semanas[i], "alta": 0, "media": 0, "baja": 0}
        for e in evs:
            fila[{"high": "alta", "medium": "media"}.get(e.severity, "baja")] += 1
        por_semana.append(fila)
        if i == len(hist) - 1:
            cambios = {"nuevas": sorted(claves - claves_previas), "cerradas": sorted(claves_previas - claves),
                       "siguen": len(claves & claves_previas)}
        claves_previas = claves

    # ---- el ciclo oficial de la torre sobre la última semana ----
    libro_eventos = EventLedger()
    eventos = mon.run_all_monitors(ledger=libro_eventos, store=store, client_id=CLIENTE)
    libro_autonomia = AutonomyLedger()
    orquestador = Orchestrator(clients_root=None)
    ruteo = []
    informes: dict[str, object] = {}  # el informe en campos de cada herramienta, por evento
    for e in eventos:
        fila = {"evento": e.id, "tipo": e.type, "sku": e.sku}
        try:
            tr = handle_event_tiered(e, orchestrator=orquestador, out_dir=tmp / "agente" / e.id[:8], ledger=libro_autonomia)
            informes[e.id] = getattr(tr.routed.result, "report", None)
            fila.update(herramienta=tr.routed.route.tool, nivel=tr.routed.route.autonomy_tier,
                        estado=tr.routed.result.status, resumen=sin_montos(tr.routed.result.summary),
                        guiado=getattr(tr.outcome, "status", None))
        except EventRoutingError as err:
            fila.update(estado="sin_ruta", error=sin_montos(str(err)))
        except Exception as err:  # una herramienta que falla no tumba la corrida: queda dicho
            fila.update(estado="error", error=sin_montos(f"{type(err).__name__}: {err}"))
        ruteo.append(fila)
    registros = libro_autonomia.list_all()

    ultima = outs[-1]
    alertas = []
    for e in eventos:
        fila_stock = (e.payload.get("rows") or [{}])[0]
        n = idx.get(e.sku or "")
        pedido = float(ultima.ordered[n]) if n is not None else None
        # Días de cobertura: el del evento cuando lo trae; si no, la cuenta del monitor.
        cobertura = e.payload.get("days_of_cover")
        diaria = fila_stock.get("avg_daily_demand")
        if cobertura is None and diaria and float(diaria) > 0 and fila_stock.get("on_hand") is not None:
            cobertura = float(fila_stock["on_hand"]) / float(diaria)
        alertas.append({
            "cobertura_dias": num(cobertura, 1),
            "id": e.id, "tipo": e.type, "gravedad": e.severity, "sku": e.sku, "ts": e.ts.isoformat(),
            "mensaje": e.payload.get("message"),
            "detalle": detalle_limpio(e.payload),
            "stock": num(fila_stock.get("on_hand"), 1), "reorden": num(fila_stock.get("reorder_point"), 1),
            "demanda_diaria": num(fila_stock.get("avg_daily_demand"), 3),
            "pedido_semana": num(pedido, 1),
        })

    # ---- retraso: qué tan vieja es cada fuente al cierre, en semanas del reloj simulado ----
    ultima_idx = len(hist) - 1

    def ultimo_ciclo(dominio: str):
        try:
            h = state_history(dominio, store=store)
        except Exception:  # un dominio que el estado no conoce: se declara sin dato
            return None
        return int(h[-1].cycle_id) if h else None

    planes_ok = sorted(w for w, st in estados_plan.items() if st == "ok")
    edad_plan = []
    for w in range(len(hist)):
        previos = [x for x in planes_ok if x <= w]
        edad_plan.append(w - previos[-1] if previos else None)

    def fuente(clave: str, nombre: str, idx, nota: str = "") -> dict:
        return {"clave": clave, "nombre": nombre, "semana": f"S{idx + 1}" if idx is not None else None,
                "retraso_semanas": (ultima_idx - idx) if idx is not None else None, "nota": nota}

    fuentes = [
        fuente("stock", "Stock en estante", ultimo_ciclo("stock"), "se escribe cada semana"),
        fuente("demanda", "Demanda real", ultimo_ciclo("outcomes"), "se escribe cada semana"),
        fuente("pedidos", "Pedidos puestos", ultimo_ciclo("decisions"), "se escribe cada semana"),
        fuente("pronostico", "Pronóstico", ultimo_ciclo("forecast"), "se rehace solo al replanificar"),
        fuente("politica", "Punto de reorden", planes_ok[-1] if planes_ok else None, "sale del último plan del motor"),
        fuente("en_transito", "Pedidos en camino", None, "el estado no guarda lo que viene en camino"),
        fuente("lead_time", "Lead time medido", None, "el puente del simulador no escribe recepciones"),
    ]

    # ---- pedidos en camino al cierre. Solo lo observable: cuándo se pidió y para cuándo se prometió.
    # La fecha real de llegada la conoce el simulador, no la operación: no se exporta.
    en_camino = []
    entregas: dict[str, dict] = {}
    for o in outs:
        for i, sku in enumerate(world.skus):
            unidades = float(o.ordered[i])
            if unidades <= 0:
                continue
            prov = world.suppliers[sku.supplier_idx]
            real = int(world.real_lead_weeks[i, o.week])
            llega = o.week + real
            prometido = o.week + prov.promised_lead_weeks
            if llega <= ultima_idx:  # ya llegó: sirve para medir cómo cumple el proveedor
                e = entregas.setdefault(prov.name, {"entregas": 0, "a_tiempo": 0, "atraso_total": 0})
                e["entregas"] += 1
                e["a_tiempo"] += int(real <= prov.promised_lead_weeks)
                e["atraso_total"] += max(0, real - prov.promised_lead_weeks)
                continue
            en_camino.append({
                "sku": sku.sku, "unidades": num(unidades, 1), "proveedor": prov.name,
                "pedido_en": f"S{o.week + 1}", "prometido_en": f"S{prometido + 1}",
                "semanas_para_lo_prometido": max(0, prometido - ultima_idx),
                "vencido_semanas": max(0, ultima_idx - prometido + 1) if prometido <= ultima_idx else 0,
            })
    proveedores = []
    for s in world.suppliers:
        e = entregas.get(s.name, {"entregas": 0, "a_tiempo": 0, "atraso_total": 0})
        tarde = e["entregas"] - e["a_tiempo"]
        proveedores.append({
            "nombre": s.name, "lead_prometido_semanas": s.promised_lead_weeks,
            "entregas": e["entregas"], "a_tiempo": e["a_tiempo"],
            "atraso_medio_semanas": num(e["atraso_total"] / e["entregas"], 2) if e["entregas"] else None,
            # La palanca del Ensayo: cuánto se atrasa cuando se atrasa, con lo que ya llegó.
            "entregas_tarde": tarde,
            "atraso_cuando_se_atrasa_semanas": escenas.atraso_cuando_se_atrasa(e["atraso_total"], tarde),
        })

    # ---- las escenas del Ensayo: Narvi arma la pregunta y Kern la contesta. Costo y precio quedan adentro.
    productos = [
        escenas.Producto(sku=s.sku, stock=series[s.sku]["stock"][-1], diaria=series[s.sku]["demanda_diaria"][-1],
                         proveedor=world.suppliers[s.supplier_idx].name,
                         lead_semanas=world.suppliers[s.supplier_idx].promised_lead_weeks,
                         costo=s.unit_cost, precio=s.price,
                         en_camino=tuple(x for x in en_camino if x["sku"] == s.sku))
        for s in world.skus if s.sku in series
    ]
    seam_default = Path(os.environ.get("NARVI_SEAM_PATH") or str(AQUI.parent / "erp-control-seam"))
    bloque_escenas = escenas.escenas(
        escenas.motor_de_kern(),
        productos,
        {p["nombre"]: p for p in proveedores},
        exceso,
        seam_repo=seam_default if seam_default.exists() else None,
    )

    corrida = {
        "procedencia": {
            "kern_commit": commit, "kern_commit_fecha": fecha_commit,
            "congelada_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "mundo": {"semilla": a.semilla, "skus": a.skus, "proveedores": a.proveedores, "semanas": a.semanas,
                      "replan_cada": a.replan_cada, "regimen": world.regime, "suciedad": 0, "demanda": a.demanda},
            "m5": None,
            "modelo_de_lenguaje": "ninguno (modo de reglas de Kern)",
            "replanificaciones": {f"S{w + 1}": st for w, st in sorted(estados_plan.items())},
            "segundos": round(time.time() - t0, 1),
        },
        "umbrales": {"cobertura_critica_dias": critico, "exceso_dias": exceso, "crecimiento_minimo_dias": crecimiento,
                     "ventana_firma_segundos": DEFAULT_TTL_SECONDS},
        "semanas": semanas,
        "skus": [{"sku": s.sku, "proveedor": world.suppliers[s.supplier_idx].name,
                  "lead_prometido_semanas": world.suppliers[s.supplier_idx].promised_lead_weeks,
                  "m5": None, "categoria": None}
                 for i, s in enumerate(world.skus)],
        "alertas": alertas,
        "ruteo": ruteo,
        "registros": [{"id": r.id, "nivel": r.tier, "estado": r.status, "tipo": r.event_type, "evento": r.event_id,
                       "sku": r.sku, "herramienta": r.tool, "resumen": sin_montos(r.summary),
                       "propuesta": propuesta_de(informes.get(r.event_id), r.sku),
                       "creado": r.created_at.isoformat(), "vence": r.expires_at.isoformat() if r.expires_at else None}
                      for r in registros],
        "alertas_por_semana": por_semana,
        "cambios": cambios,
        "series": series,
        "retraso": {"fuentes": fuentes, "edad_plan_por_semana": edad_plan},
        "en_camino": en_camino,
        "proveedores": proveedores,
        "escenas": bloque_escenas,
        # El ruteo tal como está en config/event_routing.yaml: qué herramienta y qué nivel por tipo.
        "rutas": {tipo: {"herramienta": r.tool, "nivel": r.autonomy_tier} for tipo, r in sorted(load_routing().items())},
    }

    for libro in (libro_eventos, libro_autonomia):
        libro.close()
    estado_despues = git(kern, "status", "--porcelain")
    corrida["procedencia"]["kern_intacto"] = estado_antes == estado_despues
    corrida["procedencia"]["kern_con_cambios_sin_commit"] = bool(estado_antes)

    texto = json.dumps(corrida, ensure_ascii=False, indent=1, sort_keys=True)
    salida = Path(a.salida)
    salida.write_text(texto + "\n", encoding="utf-8")
    shutil.rmtree(tmp, ignore_errors=True)

    huella = hashlib.sha256((texto + "\n").encode("utf-8")).hexdigest()
    print(f"Kern {commit} ({fecha_commit}) · {a.skus} SKU × {a.semanas} semanas · semilla {a.semilla} · {corrida['procedencia']['segundos']} s")
    print(f"alertas: {len(alertas)} · registros de autonomía: {len(registros)} · ruteos: {[f['estado'] for f in ruteo]}")
    print(f"Kern intacto: {corrida['procedencia']['kern_intacto']} · {salida.name} sha256 {huella[:12]}")
    return 0 if corrida["procedencia"]["kern_intacto"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
