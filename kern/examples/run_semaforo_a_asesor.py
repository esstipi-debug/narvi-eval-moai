"""De semaforo a asesor: el ejemplo de la tesis de sincronizacion v1 (seccion 3), de punta a punta.

Marketing pregunta si puede lanzar en cuatro semanas una campana de 5.000 u de un SKU. Hoy se pueden
comprometer 2.000 y otras 2.000 llegan en tres semanas. Para las 1.000 que faltan hay tres caminos:
flete aereo, dos olas o no hacer nada. Cada cifra sale de una funcion de Kern que ya existia:

1. Semaforo: ``src.atp_allocation.quote_atp_order`` (que se puede comprometer hoy) y
   ``jobs.launch_readiness_job`` (que llega a tiempo, y si un pedido normal llega antes del lanzamiento).
2. Cuando: ``src.campaign_simulator.simulate_campaign_feasibility`` (dia de quiebre, faltante, volumen
   optimo a acelerar por programa lineal y su precio sombra).
3. A que costo: el mismo simulador para cada camino, ``src.cost_to_serve.cost_to_serve`` para la
   contribucion y el margen, ``src.decision_paths.rank_paths`` para el orden ("no hacer nada" tambien
   es un camino, con su costo).
4. Quien paga: ``src.commercial_ledger`` carga la prima aerea a Marketing; el margen auditado sale de
   ``reconcile_with_cost_to_serve``.
5. Borrador: ``nosilo_core.writeback`` deja la orden del camino recomendado en staging; sin firma no se
   aplica, el reintento no duplica y la firma vencida no sirve.

Las cifras de la v1 (margen de 28 % a 22 %) son ilustrativas: aca salen de parametros explicitos
(precio, costos, pauta, prima), los que eligio Marcos el 2026-11-08, y cambian por bandera. La fecha,
el ERP y el reloj de la firma son simulados. Sin red ni archivos: no toca ningun sistema.

``campaign_simulator`` corre sobre la VENTANA de la campana (dia 1 = lanzamiento), con la posicion al
lanzamiento que da ``launch_readiness``: correrlo desde hoy haria que su demanda base consumiera el
stock antes de lanzar. Por eso el ritmo de la campana va como demanda base y el lift en cero.

Usage:
    python examples/run_semaforo_a_asesor.py
    python examples/run_semaforo_a_asesor.py --prima-aereo 50 --dias-campana 14
"""

from __future__ import annotations

import argparse
import math
import os
import secrets
import sys
from dataclasses import dataclass, fields
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402

from jobs import launch_readiness_job  # noqa: E402
from nosilo_core import writeback  # noqa: E402
from src.atp_allocation import BomGraph, Tier1Contract, quote_atp_order  # noqa: E402
from src.campaign_simulator import ScheduledReplenishment, simulate_campaign_feasibility  # noqa: E402
from src.commercial_ledger import (  # noqa: E402
    CommercialLedger,
    OverrideTransaction,
    reconcile_with_cost_to_serve,
)
from src.cost_to_serve import SegmentActivity, ServiceCostRates, cost_to_serve  # noqa: E402
from src.decision_options import Objective, Scenario  # noqa: E402
from src.decision_paths import STATUS_QUO_PREFIX, rank_paths  # noqa: E402

SKU = "SKU-X"
#: Fecha de demo: el resultado no depende del dia en que se corre.
HOY = date(2026, 11, 9)
CENTRO_MARKETING = "MKTG_CAMPANA_SKU-X"
CENTRO_LOGISTICA = "LOGISTICA_AEREO"
FIRMANTE = "planner de turno"
#: El vencimiento por omision de ``nosilo_core.writeback.approve``.
TTL_FIRMA = 900.0
#: Reloj simulado de la firma, en segundos.
RELOJ = 1_000_000.0
#: Un faltante de menos de media unidad es coma flotante (5000/28 no es exacto), no un quiebre.
REDONDEO = 0.5
#: A igual contribucion, el orden de esta tupla desempata: gana lo que menos compromete.
CAMINOS = ("nada", "dos_olas", "aereo")
VEREDICTOS = {"green": "VERDE", "yellow": "AMARILLO", "red": "ROJO"}


@dataclass(frozen=True)
class Parametros:
    """Cifras de la demo. Por omision, las que eligio Marcos el 2026-11-08 (ilustrativas)."""

    unidades_campana: float = 5000.0
    dias_al_lanzamiento: int = 28
    en_estante: float = 2600.0
    reservado_contrato: float = 600.0
    en_camino: float = 2000.0
    eta_en_camino: int = 21          # dias desde hoy
    plazo_normal: int = 42           # dias de un pedido nuevo por flete normal
    plazo_aereo: int = 10
    dias_campana: int = 28
    precio: float = 100.0
    costo_producto: float = 55.0
    flete_normal: float = 5.0        # por unidad
    pauta: float = 60_000.0          # costo fijo de la campana: 12 % de la venta plan
    prima_aereo: float = 30.0        # aereo menos normal, por unidad

    def __post_init__(self) -> None:
        errores = [f"{f.name} no es un numero finito" for f in fields(self)
                   if not math.isfinite(getattr(self, f.name))]
        errores += [f"{f.name} no puede ser negativo" for f in fields(self)
                    if getattr(self, f.name) < 0]
        if self.unidades_campana <= 0 or self.dias_campana < 1 or self.dias_al_lanzamiento < 1:
            errores.append("unidades_campana, dias_campana y dias_al_lanzamiento tienen que ser > 0")
        if self.reservado_contrato > self.en_estante:
            errores.append("reservado_contrato no puede superar lo que hay en estante")
        if self.contribucion <= 0:
            errores.append("el precio tiene que superar costo de producto + flete normal: con contribucion "
                           "<= 0 no hay venta que defender")
        if errores:
            raise ValueError("; ".join(errores))

    @property
    def contribucion(self) -> float:
        """Lo que deja cada unidad vendida antes de la pauta: lo que se pierde por unidad no servida."""
        return self.precio - self.costo_producto - self.flete_normal

    @property
    def ritmo(self) -> float:
        return self.unidades_campana / self.dias_campana


# -- formato (consola cp1252: solo ASCII) -----------------------------------------------------


def _u(x: float) -> str:
    return f"{x:,.0f}".replace(",", ".")


def _usd(x: float) -> str:
    return "USD " + _u(x)


def _pct(x: float) -> str:
    return f"{x * 100:.1f} %".replace(".", ",")


def _fecha(dias_desde_hoy: float) -> str:
    return (HOY + timedelta(days=int(dias_desde_hoy))).strftime("%d-%m")


# -- piezas ----------------------------------------------------------------------------------


def _dia_de_campana(p: Parametros, dias_desde_hoy: int) -> int | None:
    """Dia de la ventana de la campana en que llega algo; ``None`` si llega antes del lanzamiento."""
    return None if dias_desde_hoy <= p.dias_al_lanzamiento else dias_desde_hoy - p.dias_al_lanzamiento + 1


def _arribos(*pares: tuple[int | None, float]) -> list[ScheduledReplenishment]:
    """Suma lo que llega el mismo dia: el simulador indexa por dia y un duplicado pisaria al otro."""
    por_dia: dict[int, float] = {}
    for dia, cantidad in pares:
        if dia is not None and cantidad > 0:
            por_dia[dia] = por_dia.get(dia, 0.0) + cantidad
    return [ScheduledReplenishment(arrival_day=d, quantity=q) for d, q in sorted(por_dia.items())]


def _simular(p: Parametros, inicial: float, arribos: list[ScheduledReplenishment]):
    return simulate_campaign_feasibility(
        sku=SKU, initial_on_hand=inicial, daily_base_demand=p.ritmo,
        campaign_start_day=1, campaign_duration_days=p.dias_campana, campaign_lift_pct=0.0,
        scheduled_replenishments=arribos, horizon_days=p.dias_campana,
        regular_freight_unit_cost=p.flete_normal,
        expedite_freight_unit_cost=p.flete_normal + p.prima_aereo,
        unserved_demand_penalty_unit=p.contribucion)


def _semaforo(p: Parametros, out) -> dict:
    bom = BomGraph()
    bom.add_item(SKU, lead_time_days=p.plazo_normal)
    contrato = Tier1Contract(customer_id="CUENTA_CLAVE", sku=SKU, committed_units=p.reservado_contrato,
                             unit_price=p.precio, penalty_per_unit=0.0)
    atp = quote_atp_order(bom, SKU, requested_units=p.unidades_campana,
                          requested_lead_time_days=p.dias_al_lanzamiento,
                          inventory_on_hand={SKU: p.en_estante}, tier1_contracts=[contrato])
    campanas = pd.DataFrame([{"product_id": SKU, "expected_lift_pct": 0.0,
                              "launch_date": (HOY + timedelta(days=p.dias_al_lanzamiento)).isoformat()}])
    inventario = pd.DataFrame([{
        "product_id": SKU, "on_hand": atp.immediate_available_units, "daily_demand": p.ritmo,
        "lead_time_days": p.plazo_normal, "on_order": p.en_camino,
        "on_order_eta": (HOY + timedelta(days=p.eta_en_camino)).isoformat()}])
    reporte = launch_readiness_job.run(launch_readiness_job.prepare_records(
        campanas, inventario, {"as_of_date": HOY.isoformat()}))
    problemas = launch_readiness_job.verify(reporte)
    if problemas:
        raise RuntimeError(f"launch_readiness no paso su QA: {problemas}")
    linea = reporte.lines[0]

    out("1. Semaforo: que hay (ATP) y que dice launch_readiness")
    out(f"   Comprometible hoy: {_u(atp.immediate_available_units)} de {_u(p.unidades_campana)} "
        f"(en estante {_u(p.en_estante)}, {_u(p.reservado_contrato)} reservadas a un contrato).")
    out(f"     [quote_atp_order: {atp.recommendation}, plazo de reposicion {atp.cumulative_lead_time_days} d]")
    out(f"   Al lanzamiento ({_fecha(p.dias_al_lanzamiento)}): {_u(linea.position_at_launch)} "
        f"= {_u(linea.on_hand)} + {_u(linea.on_order_before_launch or 0)} en camino que llegan antes.")
    out(f"   Veredicto: {VEREDICTOS[linea.verdict]} - {linea.reason}")
    opciones = linea.outcome.escalation.options if linea.outcome.escalation else linea.outcome.options
    if opciones:
        out("   Opciones que ofrece, sin precio: " + " / ".join(f'"{o.label}"' for o in opciones) + ".")
    out("   El semaforo dice si llega; no dice cuanto cuesta cada salida ni ve el flete aereo.")
    out("")
    return {"atp": atp, "linea": linea}


def _cuando(p: Parametros, posicion: float, base: list, out):
    sim = _simular(p, posicion, base)
    faltante = round(sim.unmet_demand_units) if sim.unmet_demand_units >= REDONDEO else 0
    out("2. Cuando: la campana dia por dia (campaign_simulator)")
    out(f"   Ritmo: {_u(p.ritmo)} u/dia durante {p.dias_campana} dias "
        f"({_fecha(p.dias_al_lanzamiento)} al {_fecha(p.dias_al_lanzamiento + p.dias_campana - 1)}).")
    con = f"{_u(posicion)} al lanzar" + "".join(
        f" y {_u(r.quantity)} que llegan el {_fecha(p.dias_al_lanzamiento + r.arrival_day - 1)}" for r in base)
    if not faltante:
        out(f"   Con {con} alcanza: no falta nada.")
        out("")
        return sim, 0
    out(f"   Con {con}, el estante se vacia el dia {sim.stockout_day} de la campana "
        f"({_fecha(p.dias_al_lanzamiento + sim.stockout_day - 1)}): faltan {_u(faltante)} u.")
    out(f"   Programa lineal: acelerar {_u(sim.optimal_expedite_units)} u "
        f"(costo {_usd(sim.total_expedite_cost)}); precio sombra {_usd(sim.max_shadow_price)}/u,")
    out("   lo que cuesta cada unidad extra de campana en el pico.")
    out("")
    return sim, faltante


def _camino(p: Parametros, titulo: str, inicial: float, arribos: list, fuera: float) -> dict:
    """Simula un camino y lo cuesta con cost_to_serve (pauta como costo fijo de la campana)."""
    sim = _simular(p, inicial, arribos)
    perdidas = sim.unmet_demand_units if sim.unmet_demand_units >= REDONDEO else 0.0
    vendidas = p.unidades_campana - perdidas
    actividad = SegmentActivity(
        segment=CENTRO_MARKETING, revenue=vendidas * p.precio, units=vendidas, orders=1.0,
        cogs=vendidas * p.costo_producto, outbound_freight=vendidas * p.flete_normal, overhead=p.pauta)
    cts = cost_to_serve(actividad, ServiceCostRates())
    sobrante = max(sim.daily_trajectory[-1]["projected_inventory"], 0.0) + fuera
    return {"titulo": titulo, "vendidas": round(vendidas), "perdidas": round(perdidas),
            "sobrante": round(sobrante), "costo_extra": 0.0, "contribucion": cts.net_to_serve,
            "margen": cts.net_margin_pct, "actividad": actividad}


def _caminos(p: Parametros, posicion: float, en_camino_tarde: tuple, faltante: float) -> dict:
    """Los tres caminos, con lo que llega despues de la campana contado como sobrante, no como venta."""
    def armar(titulo: str, extra_dia: int | None, extra_al_lanzar: float):
        pares = (en_camino_tarde, (extra_dia, faltante if extra_dia else 0.0))
        dentro = [(d, q) for d, q in pares if d is not None and d <= p.dias_campana]
        fuera = sum(q for d, q in pares if d is not None and d > p.dias_campana)
        return _camino(p, titulo, posicion + extra_al_lanzar, _arribos(*dentro), fuera)

    dia_ola = _dia_de_campana(p, p.plazo_normal)
    dia_aereo = _dia_de_campana(p, p.plazo_aereo)
    # Si un pedido normal llega antes del lanzamiento no hay segunda ola: es un pedido a tiempo.
    ola = "Dos olas" if dia_ola else "Pedido normal"
    return {
        "nada": armar("No hacer nada", None, 0.0),
        "dos_olas": armar(f"{ola} ({_u(faltante)} u el {_fecha(p.plazo_normal)})",
                          dia_ola, 0.0 if dia_ola else faltante),
        "aereo": armar(f"Flete aereo ({_u(faltante)} u el {_fecha(p.plazo_aereo)})",
                       dia_aereo, 0.0 if dia_aereo else faltante),
    }


def _cargar_aereo(p: Parametros, aereo: dict, faltante: float):
    """El sobrecosto aereo va al centro de costo de Marketing; el margen sale conciliado."""
    ledger = CommercialLedger()
    ledger.record_override(OverrideTransaction(
        transaction_id="TX-AEREO-SKU-X", timestamp_iso=HOY.isoformat(), sku=SKU, units=faltante,
        requester_cost_center=CENTRO_MARKETING, operational_credit_center=CENTRO_LOGISTICA,
        standard_freight_cost=faltante * p.flete_normal,
        expedited_freight_cost=faltante * (p.flete_normal + p.prima_aereo),
        justification="puente aereo para las unidades que faltan en la campana"))
    conciliado = reconcile_with_cost_to_serve(aereo["actividad"], ServiceCostRates(), ledger, CENTRO_MARKETING)
    aereo.update(contribucion=conciliado.audited_net_to_serve, margen=conciliado.audited_net_margin_pct,
                 costo_extra=conciliado.total_commercial_surcharges)
    return ledger, conciliado


def _ordenar(caminos: dict) -> list[str]:
    escenarios = []
    for clave in CAMINOS:
        c = caminos[clave]
        accion = STATUS_QUO_PREFIX + "campaign:as_is" if clave == "nada" else f"campaign:{clave}"
        escenarios.append(Scenario(label=c["titulo"], summary=c["titulo"],
                                   metrics={"contribucion": c["contribucion"]}, action=accion))
    opciones = rank_paths(escenarios, [Objective("contribucion", maximize=True)])
    por_accion = {("status_quo:campaign:as_is" if k == "nada" else f"campaign:{k}"): k for k in CAMINOS}
    return [por_accion[o.action] for o in opciones]


def _a_que_costo(p: Parametros, caminos: dict, orden: list[str], conciliado, out) -> None:
    out("3. A que costo: tres caminos con la misma cuenta (cost_to_serve, decision_paths)")
    out(f"   {'Camino':<34}{'Vende':>7}{'Pierde':>8}{'Sobra':>7}{'Extra':>13}{'Contribucion':>15}{'Margen':>9}")
    for clave in orden:
        c = caminos[clave]
        marca = "  <- recomendado" if clave == orden[0] else ""
        out(f"   {c['titulo']:<34}{_u(c['vendidas']):>7}{_u(c['perdidas']):>8}{_u(c['sobrante']):>7}"
            f"{_usd(c['costo_extra']):>13}{_usd(c['contribucion']):>15}{_pct(c['margen']):>9}{marca}")
    margen_antes = conciliado.standard_net_to_serve / conciliado.revenue
    out(f"   Margen de la campana con el aereo: {_pct(margen_antes)} antes de la prima, "
        f"{_pct(conciliado.audited_net_margin_pct)} despues.")
    out(f"   Cada unidad aerea cuesta {_usd(p.prima_aereo)} de prima y deja {_usd(p.contribucion)} de "
        "contribucion:")
    out("   eso decide si volar conviene, no el margen %.")
    out("   No se mide: el costo de una segunda entrega ni la demanda que no espera a la segunda ola.")
    out("")


def _quien_paga(ledger: CommercialLedger, out) -> None:
    out("4. Quien paga: si Marketing elige el aereo (commercial_ledger)")
    out(f"   Debito {CENTRO_MARKETING} {_usd(ledger.get_cost_center_balance(CENTRO_MARKETING))} / "
        f"credito {CENTRO_LOGISTICA} {_usd(-ledger.get_cost_center_balance(CENTRO_LOGISTICA))}: "
        f"{'balanceado' if ledger.is_balanced() else 'DESBALANCEADO'}.")
    out("   Si lo pide por fuera de la capa (WhatsApp), el aereo sale igual pero sin asiento: lo paga")
    out("   Logistica y el registro no lo ve. Eso mide el barrido de cumplimiento.")
    out("")


def _intentar(funcion) -> str:
    try:
        resultado = funcion()
    except writeback.ApprovalSecretNotConfigured:
        raise
    except writeback.WritebackRefused:
        return "rechazado"
    return "sin duplicar" if resultado.idempotent_skip else "aplicado"


def _borrador(p: Parametros, recomendado: str, faltante: float, out) -> dict:
    out("5. Borrador: la orden del camino recomendado queda en staging (nosilo_core.writeback)")
    if recomendado == "nada":
        out("   El camino recomendado no escribe nada: no hay orden que dejar en staging.")
        out("")
        return {"accion": None}
    flete, plazo = ("aereo", p.plazo_aereo) if recomendado == "aereo" else ("normal", p.plazo_normal)
    edits = {SKU: {"oc_unidades": faltante, "oc_flete": flete,
                   "oc_llegada": (HOY + timedelta(days=plazo)).isoformat()}}
    erp = writeback.InMemoryStore({SKU: {}})
    cambio = writeback.stage(erp, "ERP (simulado)", edits, risk_tier="irreversible",
                             idempotency_key=writeback.derive_idempotency_key("campana-sku-x", edits),
                             reason=f"camino recomendado: {recomendado}")
    firma = writeback.approve(cambio, FIRMANTE, now=RELOJ, ttl_seconds=TTL_FIRMA)
    estado = {
        "accion": recomendado,
        "sin_firma": _intentar(lambda: writeback.apply(erp, cambio, now=RELOJ)),
        "con_firma": _intentar(lambda: writeback.apply(erp, cambio, approval=firma, now=RELOJ + 60)),
        "reintento": _intentar(lambda: writeback.apply(erp, cambio, approval=firma, now=RELOJ + 120)),
        "firma_vencida": _intentar(lambda: writeback.apply(
            writeback.InMemoryStore({SKU: {}}), cambio, approval=firma, now=RELOJ + TTL_FIRMA + 1)),
    }
    out(f"   OC de {_u(faltante)} u por flete {flete}, llega el {_fecha(plazo)}. Riesgo: irreversible.")
    out(f"   Sin firma: {estado['sin_firma']}. Con firma de \"{FIRMANTE}\": {estado['con_firma']}.")
    out(f"   Reintento: {estado['reintento']} (misma clave). Firma vencida ({TTL_FIRMA:.0f} s): "
        f"{estado['firma_vencida']}.")
    out("")
    return estado


def _encabezado(p: Parametros, out) -> None:
    out("=" * 96)
    out(" DE SEMAFORO A ASESOR: el ejemplo de la tesis de sincronizacion v1, de punta a punta")
    out(f" Marketing: \"Podemos lanzar en {p.dias_al_lanzamiento} dias una campana de "
        f"{_u(p.unidades_campana)} u de {SKU}?\"")
    out(f" Cifras ilustrativas, por bandera (--help). Fecha de demo: {HOY.strftime('%d-%m-%Y')}.")
    out("=" * 96)
    out("")


def run(p: Parametros | None = None, *, out=print) -> dict:
    """Corre los cinco pasos e imprime cada uno con ``out``. Devuelve las cifras, para los tests."""
    p = p or Parametros()
    made_secret = not os.environ.get("LINCHPIN_APPROVAL_SECRET") and not writeback.unsigned_approvals_allowed()
    if made_secret:
        os.environ["LINCHPIN_APPROVAL_SECRET"] = secrets.token_hex(32)
    try:
        return _run(p, out)
    finally:
        if made_secret:
            os.environ.pop("LINCHPIN_APPROVAL_SECRET", None)


def _run(p: Parametros, out) -> dict:
    _encabezado(p, out)
    semaforo = _semaforo(p, out)
    linea = semaforo["linea"]
    # Lo en camino que llega DESPUES del lanzamiento no esta en la posicion de launch_readiness (misma
    # regla: cuenta si ETA <= lanzamiento), pero si llega durante la campana, la campana lo usa.
    dia_en_camino = _dia_de_campana(p, p.eta_en_camino)
    en_camino_tarde = (dia_en_camino, p.en_camino if dia_en_camino else 0.0)
    sim, faltante = _cuando(p, linea.position_at_launch, _arribos(en_camino_tarde), out)
    resultado = {"comprometible_hoy": round(semaforo["atp"].immediate_available_units),
                 "posicion_al_lanzamiento": round(linea.position_at_launch), "veredicto": linea.verdict,
                 "faltante": faltante, "acelerar_lp": round(sim.optimal_expedite_units),
                 "precio_sombra": sim.max_shadow_price, "recomendado": None}
    if not faltante:
        return resultado
    caminos = _caminos(p, linea.position_at_launch, en_camino_tarde, faltante)
    ledger, conciliado = _cargar_aereo(p, caminos["aereo"], faltante)
    orden = _ordenar(caminos)
    _a_que_costo(p, caminos, orden, conciliado, out)
    _quien_paga(ledger, out)
    borrador = _borrador(p, orden[0], faltante, out)
    out("La decision vuelve al negocio, con plazos y costos sobre la mesa.")
    resultado.update(
        caminos={k: {c: v for c, v in caminos[k].items() if c != "actividad"} for k in CAMINOS},
        orden=orden, recomendado=orden[0], ledger_balanceado=ledger.is_balanced(),
        margen_antes=conciliado.standard_net_to_serve / conciliado.revenue,
        margen_despues_aereo=conciliado.audited_net_margin_pct, borrador=borrador)
    return resultado


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for f in fields(Parametros):
        parser.add_argument("--" + f.name.replace("_", "-"), type=type(f.default), default=f.default,
                            help=f"(por omision: {f.default})")
    args = parser.parse_args(argv)
    try:
        p = Parametros(**vars(args))
    except ValueError as exc:
        parser.error(str(exc))
    run(p)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
