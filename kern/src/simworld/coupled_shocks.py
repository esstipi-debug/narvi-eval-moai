"""Oraculo 2: seis choques acoplados, Corredor A (ramas sueltas) contra Corredor B (tronco).

Extension ESTRICTAMENTE ADITIVA de ``src/simworld/``: no toca ``world.py``, ``shocks.py``,
``institucional.py`` ni ``scorer.py``; los usa. Spec:
Narvi Canonical Operational Trunk seccion 5.2.

**Que se compara.** En cada choque los dos corredores enfrentan la MISMA realizacion fisica
(misma semilla ``SEED = 20261123``, misma demanda, mismos lead times reales). Lo unico que
cambia es como deciden:

- **Corredor A (ramas sueltas):** cada rama optimiza su silo con la informacion de su silo.
  Compras toma el descuento PPV, comercial lanza la promo, transporte consolida, finanzas
  recorta parejo. Es el comportamiento que el spec seccion 1.1 midio en ``jobs/`` (0 jobs
  cubren mas de 3 leyes).
- **Corredor B (tronco acoplado):** la MISMA propuesta pasa por
  ``src.trunk.dag.OperationalConstraintDAG.evaluate_intent`` y la respuesta de B sale de los
  veredictos del ``CoupledDecisionDossier`` (que ley quedo en ``VIOLATIONS``), y del ranking
  PR-1 (``src.decision_paths.rank_paths``) donde aplica. Ningun resultado de B esta escrito a
  mano: si el tronco no marca la ley, B se comporta como A.

**Que se mide.** El costo fisico de verdad lo calcula ESTE modulo, que nunca lee los
veredictos: ``src.simworld.scorer.score_run`` donde el choque cabe en ``World`` (SHOCK-2 y
SHOCK-3) y simuladores fisicos propios, declarados abajo, donde no cabe (cubo m3 diario y
vida util FEFO en SHOCK-1, la cola de muelle sorteada por ``institucional.simular_fisica`` en
SHOCK-4, el calendario semanal de caja en SHOCK-5). El tronco decide, la fisica juzga: el
mismo principio que separa ``lens.py`` de ``world.py``.

**Dinero exacto.** Todo monto sale en micro-unidades enteras (``*_e6``). Las fracciones
(holding, tarifas) se calculan con ``Decimal`` de 100 digitos y se cuantizan una sola vez al
entero, con ``ROUND_HALF_EVEN``. Dos corridas producen el mismo JSON canonico byte a byte
(:func:`canonical_digest`).

**Parametros declarados.** Cada constante de costo trae su procedencia en el comentario. Las
que no son de una fuente son supuestos ``[I]`` y se dicen asi: el oraculo es sintetico (Nivel
"validacion sintetica" de ``AGENTS.md`` seccion 1), no telemetria de planta.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import tempfile
from collections import deque
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_EVEN, Context, Decimal
from pathlib import Path

import numpy as np

from src.decision_options import Objective, Scenario
from src.decision_paths import OPERATOR_PREFIX, STATUS_QUO_PREFIX, rank_paths
from src.diag_institucional.presion_bypass import regimen_de_b
from src.diag_institucional.registros import calendario_habil
from src.excess_obsolete import DEAD, EXCESS, SkuStock, classify_sku
from src.hats import HAT_KEYS
from src.perishables import bound_order_quantity_by_expiry
from src.queuing import ggc_approx, mmc
from src.simworld.institucional import ParametrosCola, resumen_fisica, simular_fisica
from src.simworld.scorer import Kpis, score_run
from src.simworld.shocks import Shock
from src.simworld.world import (
    Sku,
    Supplier,
    WeekOutcome,
    World,
    WorldState,
    advance,
    generate_world,
    initial_state,
)
from src.sop_engine.cash_plan import payment_week
from src.space import required_space, warehouse_utilization
from src.trunk.dag import OperationalConstraintDAG
from src.trunk.types import PerturbationIntent
from src.trunk.world_state import (
    CanonicalWorldState,
    CashWeekRecord,
    DockFlowRecord,
    GovernanceRecord,
    SkuRecord,
    SupplierContractRecord,
    WarehouseSpaceRecord,
    load_level0_from_csvs,
)
from src.working_capital import cash_release_plan

#: Semilla fija del oraculo (spec seccion 5.2).
SEED = 20261123

RUNNER_A = "A_ramas_sueltas"
RUNNER_B = "B_tronco_acoplado"

_EXACT = Context(prec=100)
_E6 = Decimal(1_000_000)
_FILL_QUANT = Decimal("0.000001")


# --------------------------------------------------------------------------- dinero


def _to_e6(value: Decimal | float | int) -> int:
    """Una cantidad monetaria a micro-unidades enteras, cuantizada una sola vez."""
    d = value if isinstance(value, Decimal) else Decimal(repr(float(value)))
    return int(_EXACT.multiply(d, _E6).to_integral_value(rounding=ROUND_HALF_EVEN))


def _dec(value: float | int) -> Decimal:
    return Decimal(repr(float(value))) if isinstance(value, float) else Decimal(value)


def _fill_str(value: float | Decimal) -> str:
    d = value if isinstance(value, Decimal) else Decimal(repr(float(value)))
    return str(d.quantize(_FILL_QUANT, rounding=ROUND_HALF_EVEN))


# ------------------------------------------------------------------------ resultados


@dataclass(frozen=True)
class LawRow:
    """Un veredicto del dossier, aplanado a texto para el JSON canonico."""

    law_id: str
    status: str
    evidence_chip: str
    metric_value: str | None
    missing_columns: tuple[str, ...]
    risk_if_skipped: str


@dataclass(frozen=True)
class RunnerResult:
    """Lo que un corredor decidio y lo que eso costo en el mundo fisico."""

    runner: str
    decision: str
    total_cost_e6: int
    components_e6: tuple[tuple[str, int], ...]
    fill_rate: str | None
    extras: tuple[tuple[str, str], ...] = ()

    def component(self, name: str) -> int:
        return dict(self.components_e6)[name]

    def extra(self, name: str) -> str:
        return dict(self.extras)[name]


@dataclass(frozen=True)
class ShockResult:
    shock_id: str
    title: str
    runner_a: RunnerResult | None
    runner_b: RunnerResult | None
    laws: tuple[LawRow, ...]
    sha256_inputs: str
    evidence: tuple[tuple[str, str], ...] = ()

    def law(self, law_id: str) -> LawRow:
        for row in self.laws:
            if row.law_id == law_id:
                return row
        raise KeyError(law_id)

    def ev(self, name: str) -> str:
        return dict(self.evidence)[name]

    def to_jsonable(self) -> dict:
        def runner(r: RunnerResult | None) -> dict | None:
            if r is None:
                return None
            return {
                "runner": r.runner,
                "decision": r.decision,
                "total_cost_e6": r.total_cost_e6,
                "components_e6": [list(c) for c in r.components_e6],
                "fill_rate": r.fill_rate,
                "extras": [list(e) for e in r.extras],
            }

        return {
            "shock_id": self.shock_id,
            "title": self.title,
            "runner_a": runner(self.runner_a),
            "runner_b": runner(self.runner_b),
            "laws": [
                {
                    "law_id": w.law_id,
                    "status": w.status,
                    "evidence_chip": w.evidence_chip,
                    "metric_value": w.metric_value,
                    "missing_columns": list(w.missing_columns),
                    "risk_if_skipped": w.risk_if_skipped,
                }
                for w in self.laws
            ],
            "sha256_inputs": self.sha256_inputs,
            "evidence": [list(e) for e in self.evidence],
        }


def _runner(runner: str, decision: str, components: dict[str, int], fill_rate, extras=()) -> RunnerResult:
    comps = tuple(sorted((k, int(v)) for k, v in components.items()))
    return RunnerResult(
        runner=runner,
        decision=decision,
        total_cost_e6=sum(v for _, v in comps),
        components_e6=comps,
        fill_rate=None if fill_rate is None else _fill_str(fill_rate),
        extras=tuple((str(k), str(v)) for k, v in extras),
    )


# ======================================================================= tronco (B)
#
# El unico lugar que habla con ``src.trunk``. Todo lo demas recibe filas planas.


def _laws(dossier) -> tuple[LawRow, ...]:
    rows = []
    for v in dossier.verdicts:
        rows.append(
            LawRow(
                law_id=str(v.law_id),
                status=str(v.status),
                evidence_chip=str(v.evidence_chip),
                metric_value=None if v.metric_value is None else str(v.metric_value),
                missing_columns=tuple(str(c) for c in v.missing_columns),
                risk_if_skipped=str(v.risk_if_skipped),
            )
        )
    return tuple(rows)


def _status(laws: tuple[LawRow, ...], law_id: str) -> str:
    for row in laws:
        if row.law_id == law_id:
            return row.status
    raise KeyError(law_id)


# ========================================================================= SHOCK-1


@dataclass(frozen=True)
class PerishableParams:
    """SHOCK-1. Un SKU perecible, una bodega al 88 % de cubo y un tope de caja semanal."""

    sku: str = "PER-01"
    horizon_days: int = 56
    daily_demand_mean: float = 40.0
    shelf_life_days: int = 21
    unit_cost_e6: int = 10_000_000          # USD 10,00 precio de lista [I]
    price_e6: int = 16_000_000              # USD 16,00 precio de venta; venta perdida a PRICE (scorer.py)
    unit_volume_m3: Decimal = Decimal("0.15")
    warehouse_capacity_m3: Decimal = Decimal("1000")
    other_goods_m3: Decimal = Decimal("880")  # 88 % del cubo ocupado por el resto (spec 5.2)
    lead_time_days: int = 3
    reorder_point_units: int = 200          # 5 dias de demanda media
    base_lot_units: int = 560               # 14 dias: el lote habitual
    moq_multiple: int = 3                   # la oferta: MOQ 3x ...
    discount: Decimal = Decimal("0.10")     # ... por -10 % de precio unitario
    initial_on_hand: int = 120
    cash_cap_week_e6: int = 8_000_000_000   # USD 8.000 por semana [I]
    # Tarifa 3PL: Stocka.cl 2026, CLP 26.500 / m3 / mes
    # (referencia TARIFA_3PL_ALMACENAJE) a CLP 915 / USD = USD 0,9654 / m3 / dia.
    overflow_fee_m3_day: Decimal = Decimal("0.9654")
    breach_fee_rate: Decimal = Decimal("0.05")   # linea de credito de emergencia sobre el exceso [I]
    disposal_fee_unit_e6: int = 400_000          # USD 0,40 por unidad vencida dispuesta [I]
    holding_rate: Decimal = Decimal("0.25")      # mismo default que scorer.score_run


def _perishable_demand(p: PerishableParams, seed: int) -> np.ndarray:
    return np.random.default_rng([seed, 1]).poisson(p.daily_demand_mean, size=p.horizon_days).astype(np.int64)


def simulate_perishable(
    p: PerishableParams, demand: np.ndarray, *, lot_units: int, unit_price_e6: int
) -> tuple[dict[str, int], dict[str, str], Decimal]:
    """Dia a dia, FEFO, con el cubo m3, la vida util y la caja semanal reales.

    Politica comun a los dos corredores: cuando ``en mano + en camino <= punto de reorden``
    se pide UN lote de ``lot_units`` que llega a los ``lead_time_days``. Lo unico que cambia
    entre corredores es el lote y su precio.

    Componentes del costo (todos ``*_e6``):

    - ``procurement``: unidades recibidas por su precio. Las que despues vencen YA estan
      aca: sumar ademas su valor como "merma" las cobraria dos veces (es exactamente la
      doble resta que ``scorer.score_run`` corrigio el 2026-09-18). La merma se informa
      aparte, en unidades y valor, y cuesta lo que cuesta disponerla.
    - ``holding``: costo de mantener sobre la unidad-dia en mano.
    - ``shortage``: venta perdida valuada a PRICE (misma convencion que ``scorer``).
    - ``overflow_3pl``: m3-dia por encima del cubo libre, a tarifa 3PL.
    - ``cash_breach``: exceso semanal sobre el tope, a la tasa de la linea de emergencia.
    - ``spoilage_disposal``: unidades vencidas por la tarifa de disposicion.
    - ``terminal_credit``: (negativo) lo que queda en mano al cierre y todavia se puede
      vender antes de vencer, a su precio de compra. Sin este credito un lote que llega
      el ultimo dia cuenta entero como costo y castiga a quien lo pidio por el horizonte.
    """
    lots: deque[list[int]] = deque()  # [dia_vencimiento, unidades, precio_e6]
    pipeline: list[tuple[int, int]] = []
    on_hand = p.initial_on_hand
    lots.append([p.shelf_life_days - 7, p.initial_on_hand, p.unit_cost_e6])  # stock de arranque, ya con una semana
    free_m3 = p.warehouse_capacity_m3 - p.other_goods_m3
    weekly_out: dict[int, int] = {}
    procurement = 0
    holding = Decimal(0)
    overflow_m3_days = Decimal(0)
    sold = lost = spoiled = 0
    spoiled_value = 0
    breach_weeks = 0
    daily_hold = _EXACT.divide(_EXACT.multiply(_dec(p.unit_cost_e6), p.holding_rate), Decimal(365))

    for day in range(p.horizon_days):
        arrived = [q for (d, q) in pipeline if d == day]
        pipeline = [(d, q) for (d, q) in pipeline if d != day]
        for q in arrived:
            lots.append([day + p.shelf_life_days, q, unit_price_e6])
            on_hand += q
            cost = q * unit_price_e6
            procurement += cost
            weekly_out[day // 7] = weekly_out.get(day // 7, 0) + cost

        want = int(demand[day])
        while want > 0 and lots:
            take = min(want, lots[0][1])
            lots[0][1] -= take
            want -= take
            on_hand -= take
            sold += take
            if lots[0][1] == 0:
                lots.popleft()
        lost += want

        # Vence al cierre del dia lo que llega a su fecha.
        while lots and lots[0][0] <= day + 1:
            exp = lots.popleft()
            spoiled += exp[1]
            spoiled_value += exp[1] * exp[2]
            on_hand -= exp[1]

        vol = _EXACT.multiply(Decimal(on_hand), p.unit_volume_m3)
        over = vol - free_m3
        if over > 0:
            overflow_m3_days += over
        holding += _EXACT.multiply(Decimal(on_hand), daily_hold)

        position = on_hand + sum(q for _, q in pipeline)
        if position <= p.reorder_point_units:
            pipeline.append((day + p.lead_time_days, lot_units))

    breach = 0
    for _, out in sorted(weekly_out.items()):
        if out > p.cash_cap_week_e6:
            breach += out - p.cash_cap_week_e6
            breach_weeks += 1

    remaining_days_credit = 0
    end = p.horizon_days
    for exp_day, qty, price in lots:
        sellable = min(qty, int(p.daily_demand_mean * max(0, exp_day - end)))
        remaining_days_credit += sellable * price

    components = {
        "procurement": procurement,
        "holding": int(holding.to_integral_value(rounding=ROUND_HALF_EVEN)),
        "shortage": lost * p.price_e6,
        "overflow_3pl": _to_e6(_EXACT.multiply(overflow_m3_days, p.overflow_fee_m3_day)),
        "cash_breach": int(_EXACT.multiply(Decimal(breach), p.breach_fee_rate).to_integral_value(rounding=ROUND_HALF_EVEN)),
        "spoilage_disposal": spoiled * p.disposal_fee_unit_e6,
        "terminal_credit": -remaining_days_credit,
    }
    total_demand = int(demand.sum())
    fill = Decimal(sold) / Decimal(total_demand) if total_demand else Decimal(1)
    extras = {
        "spoiled_units": str(spoiled),
        "spoiled_value_e6": str(spoiled_value),
        "overflow_m3_days": str(overflow_m3_days),
        "cash_breach_excess_e6": str(breach),
        "cash_breach_weeks": str(breach_weeks),
        "lost_units": str(lost),
    }
    return components, extras, fill


# ========================================================================= SHOCK-2


@dataclass(frozen=True)
class PromoParams:
    """SHOCK-2. Promo +40 % con runway 15 d y lead time MEDIDO 38 d (declarado 21 d)."""

    sku: str = "PROMO-01"
    weeks: int = 20
    base_weekly_demand: float = 70.0
    unit_cost: float = 20.0
    price: float = 36.0
    runway_days: int = 15
    lead_time_measured_days: int = 38      # lo que dicen los recibos
    lead_time_declared_days: int = 21      # lo que dice el maestro del proveedor
    promo_magnitude: float = 1.4           # +40 %
    promo_weeks: int = 4
    planned_start_week: int = 0            # comercial quiere lanzar YA

    @property
    def daily_demand(self) -> float:
        return self.base_weekly_demand / 7.0

    @property
    def initial_on_hand(self) -> float:
        return float(round(self.daily_demand * self.runway_days))

    @property
    def real_lead_weeks(self) -> int:
        # Una orden de la semana t con 38 dias de plazo llega en la semana ceil(38/7) = 6.
        return math.ceil(self.lead_time_measured_days / 7)


def _promo_world(p: PromoParams, promo_start: int, seed: int) -> World:
    """El mundo del corredor: misma demanda base, promo en SU ventana.

    La promo es una DECISION, no un evento externo: genera la demanda en la semana en que
    se lanza. Por eso cada corredor tiene su propio ``World`` con la misma serie base y la
    promo donde la puso. El alza se aplica con la aritmetica de ``shocks.apply_shocks``
    (multiplicador y redondeo a unidades), validada con ``Shock`` -- no con
    ``apply_shocks`` mismo, que con razon rechaza un surge antes de la semana
    ``INITIAL_STOCK_WEEKS`` porque ahi el stock inicial lo absorberia; aca el stock inicial
    NO sale de la demanda (sale del runway declarado), asi que esa trampa no existe.
    """
    Shock(kind="demand_surge", target=p.sku, start_week=max(promo_start, 0), weeks=p.promo_weeks,
          magnitude=p.promo_magnitude)
    base = np.random.default_rng([seed, 2]).poisson(p.base_weekly_demand, size=p.weeks).astype(float)
    demand = base.copy()
    end = min(promo_start + p.promo_weeks, p.weeks)
    demand[promo_start:end] = np.maximum(np.round(base[promo_start:end] * p.promo_magnitude), 0.0)
    return World(
        seed=seed,
        weeks=p.weeks,
        regime="seasonal_trend",
        skus=(Sku(sku=p.sku, unit_cost=p.unit_cost, price=p.price, supplier_idx=0),),
        suppliers=(Supplier(name="Proveedor-Promo", promised_lead_weeks=math.ceil(p.lead_time_declared_days / 7),
                            otif=0.0),),
        demand=demand.reshape(1, -1),
        real_lead_weeks=np.full((1, p.weeks), p.real_lead_weeks, dtype=int),
    )


def _run_promo(p: PromoParams, world: World, *, believed_lead_weeks: int,
               plan: np.ndarray) -> tuple[Kpis, list[WeekOutcome]]:
    """Orden hasta S semanal: ``S_t = sum(plan[t : t+L+1]) + 1 semana base de seguridad``."""
    state = WorldState(week=0, on_hand=np.array([p.initial_on_hand]), in_transit=())
    outcomes = []
    for t in range(world.weeks):
        pipeline = sum(q for _, _, q in state.in_transit)
        horizon = plan[t:t + believed_lead_weeks + 1]
        target = float(horizon.sum()) + p.base_weekly_demand
        qty = max(0.0, target - float(state.on_hand[0]) - pipeline)
        orders = {p.sku: float(round(qty))} if qty >= 1 else {}
        state, outcome = advance(world, state, orders)
        outcomes.append(outcome)
    return score_run(world, outcomes), outcomes


# ========================================================================= SHOCK-3


@dataclass(frozen=True)
class PhantomParams:
    """SHOCK-3. Libro doble: 3 % de merma semanal + 10 % de rechazo en muelle."""

    n_skus: int = 8
    n_suppliers: int = 3
    weeks: int = 52
    weekly_shrinkage: float = 0.03
    dock_reject_rate: float = 0.10
    count_every_weeks: int = 4
    safety_weeks: int = 1
    lookback_weeks: int = 8


def _phantom_policy_qty(est_demand: np.ndarray, lead: np.ndarray, believed_on_hand: np.ndarray,
                        believed_pipeline: np.ndarray, safety_weeks: int) -> np.ndarray:
    target = est_demand * (lead + 1 + safety_weeks)
    return np.maximum(np.round(target - believed_on_hand - believed_pipeline), 0.0)


def _phantom_run(world: World, p: PhantomParams, *, corrected: bool, l1_gate) -> tuple[Kpis, dict]:
    """Corre un corredor sobre la verdad fisica del regimen de stock fantasma.

    La fisica: ``advance`` de ``world.py`` sin tocarlo; despues de cada semana el 10 % de lo
    pedido esa semana se rechaza en muelle (no entra a la verdad, el libro lo asienta igual)
    y el 3 % del stock fisico se pierde (merma no registrada). El libro suma recepciones
    completas y resta lo vendido (lo vendido si se observa: es el POS).

    ``corrected=False`` es el corredor ciego: planifica sobre el libro. ``corrected=True``
    pide al tronco el veredicto L1 en cada conteo ciclico (``l1_gate``) y, si L1 marca
    ``VIOLATIONS``, planifica sobre ``libro * (1 - sesgo medido)`` y descuenta del
    pipeline la tasa de rechazo medida en inspeccion.
    """
    n = len(world.skus)
    state = initial_state(world)
    book_on_hand = state.on_hand.copy()
    book_in_transit: list[tuple[int, int, float]] = []
    lead = np.array([world.suppliers[s.supplier_idx].promised_lead_weeks for s in world.skus], dtype=float)
    sold_hist: list[np.ndarray] = []
    bias_hat = np.zeros(n)
    defect_hat = 0.0
    l1_triggers = 0
    l1_calls = 0
    outcomes: list[WeekOutcome] = []
    init_rate = state.on_hand / 4.0

    for t in range(world.weeks):
        window = sold_hist[-p.lookback_weeks:]
        est = np.mean(window, axis=0) if window else init_rate
        if t > 0 and t % p.count_every_weeks == 0:
            # Conteo ciclico: lo fisico contra el libro. Queda registrado para los dos
            # corredores; solo B lo lleva al tronco antes de comprar.
            physical = state.on_hand.copy()
            if corrected:
                l1_calls += 1
                status, trunk_bias = l1_gate(book_on_hand.copy(), physical, est, p.dock_reject_rate, t)
                if status == "VIOLATIONS":
                    l1_triggers += 1
                    bias_hat = np.clip(trunk_bias, 0.0, 0.95)
                    defect_hat = p.dock_reject_rate
                else:
                    bias_hat = np.zeros(n)
                    defect_hat = 0.0
        book_pipe = np.zeros(n)
        for i, _, q in book_in_transit:
            book_pipe[i] += q
        if corrected:
            believed_on_hand = book_on_hand * (1.0 - bias_hat)
            believed_pipe = book_pipe * (1.0 - defect_hat)
        else:
            believed_on_hand = book_on_hand
            believed_pipe = book_pipe
        qty = _phantom_policy_qty(est, lead, believed_on_hand, believed_pipe, p.safety_weeks)
        orders = {world.skus[i].sku: float(qty[i]) for i in range(n) if qty[i] > 0}

        # ``advance`` devuelve primero lo que seguia en camino (en su orden) y despues lo
        # emitido esta semana: separar por posicion es exacto, sin tocar ``world.py``.
        n_kept = sum(1 for (_, arrival, _) in state.in_transit if arrival > t)
        next_state, outcome = advance(world, state, orders)
        kept = list(next_state.in_transit[:n_kept])
        fresh = list(next_state.in_transit[n_kept:])
        # Lo pedido esta semana entra al transito FISICO con el rechazo de muelle aplicado.
        fresh_true = [(i, a, q * (1.0 - p.dock_reject_rate)) for (i, a, q) in fresh]
        shrunk = next_state.on_hand * (1.0 - p.weekly_shrinkage)
        next_state = WorldState(week=next_state.week, on_hand=shrunk, in_transit=tuple(kept + fresh_true))

        # Libro: recibe completo lo que llega, resta lo vendido, no ve merma ni rechazo.
        book_received = np.zeros(n)
        still = []
        for i, a, q in book_in_transit:
            if a <= t:
                book_received[i] += q
            else:
                still.append((i, a, q))
        for (i, a, q) in fresh:
            still.append((i, a, q))
        book_in_transit = still
        book_on_hand = np.maximum(book_on_hand + book_received - outcome.sold, 0.0)

        outcomes.append(replace(outcome, on_hand_end=shrunk.copy()))
        sold_hist.append(outcome.sold.copy())
        state = next_state

    kpis = score_run(world, outcomes)
    per_sku_cost = []
    unit_cost = np.array([s.unit_cost for s in world.skus])
    price = np.array([s.price for s in world.skus])
    for i in range(n):
        proc = sum(float(o.ordered[i]) * unit_cost[i] for o in outcomes)
        hold = sum(float(o.on_hand_end[i]) * unit_cost[i] * 0.25 / 52.0 for o in outcomes)
        short = sum(float(o.lost[i]) * price[i] for o in outcomes)
        fixed = 75.0 * sum(1 for o in outcomes if o.ordered[i] > 0)
        per_sku_cost.append(proc + hold + short + fixed)
    return kpis, {"l1_calls": l1_calls, "l1_triggers": l1_triggers, "per_sku_cost": per_sku_cost}


# ========================================================================= SHOCK-4


@dataclass(frozen=True)
class DockParams:
    """SHOCK-4. Consolidar 4 entregas semanales en una ola empuja la cola de muelle."""

    b_spread: float = 0.62          # regimen subcritico con entregas repartidas
    b_consolidated: float = 0.88    # ola de 4 camiones: B >= 0,85 (spec 5.2)
    resolvers: int = 2              # = institucional.RESOLUTORES
    service_hours: float = 0.5      # = institucional.SERVICIO_MEDIO_H
    receptions_per_shift: float = 120.0
    waves_per_year: int = 52
    partial_trucks_per_wave: int = 4
    partial_truck_rate_e6: int = 650_000_000     # USD 650 por camion parcial [I]
    full_truck_rate_e6: int = 1_550_000_000      # USD 1.550 por el camion consolidado [I]
    wait_cost_hour_e6: int = 25_000_000          # USD 25 por hora de espera en muelle (estadia + mano de obra) [I]
    workaround_cost_e6: int = 180_000_000        # USD 180 por excepcion desviada a atajo (conteo + correccion S4) [I]


def _dock_regime(p: DockParams, b: float, seed: int) -> dict:
    cal = calendario_habil()
    fisica = simular_fisica(ParametrosCola(b=b, n=p.resolvers, servicio_medio_h=p.service_hours,
                                           recepciones_por_turno=p.receptions_per_shift), cal, seed)
    res = resumen_fisica(fisica)
    atendida = ~fisica.desviada
    wait_h = np.nansum((fisica.inicio[atendida] - fisica.llegada[atendida])) * cal.horas_turno
    h = fisica.verdad.h
    lam_exc = fisica.verdad.lam * fisica.verdad.pe
    wq_mmc = mmc(lam_exc, h, p.resolvers).wq * cal.horas_turno
    wq_ggc = ggc_approx(lam_exc, h, p.resolvers, 1.0, 1.0).wq * cal.horas_turno
    return {
        "b": b,
        "pe": fisica.verdad.pe,
        "h": h,
        "lam": fisica.verdad.lam,
        "desviadas": int(res["desviadas"]),
        "excepciones": int(res["excepciones"]),
        "wait_hours": Decimal(repr(float(wait_h))),
        "wq_mmc_h": wq_mmc,
        "wq_ggc_h": wq_ggc,
        "regimen": regimen_de_b(b),
    }


def _dock_cost(p: DockParams, regime: dict, *, consolidated: bool) -> dict[str, int]:
    freight = (p.full_truck_rate_e6 if consolidated else p.partial_truck_rate_e6 * p.partial_trucks_per_wave)
    return {
        "freight": freight * p.waves_per_year,
        "dock_wait": _to_e6(_EXACT.multiply(regime["wait_hours"], _EXACT.divide(Decimal(p.wait_cost_hour_e6), _E6))),
        "workaround_penalty": regime["desviadas"] * p.workaround_cost_e6,
    }


# ========================================================================= SHOCK-5


@dataclass(frozen=True)
class CashCutParams:
    """SHOCK-5. El CFO recorta 25 % el tope semanal de caja sobre un portafolio mixto."""

    weeks: int = 6
    n_synthetic: int = 8
    cut: Decimal = Decimal("0.25")
    snapshot_markup: Decimal = Decimal("1.5")      # sample_stock_snapshot.csv no trae precio [I]
    liquidation_recovery: Decimal = Decimal("0.35")  # recupero de liquidar EXCESS/DEAD [I]
    dpo_extension_days: int = 15                   # objetivo DPO a negociar con el proveedor leverage [I]


@dataclass(frozen=True)
class PortfolioLine:
    product_id: str
    weekly_demand: int
    unit_cost_e6: int
    price_e6: int
    on_hand: int
    daily_demand: float
    days_since_last_sale: float | None
    source: str


def _portfolio(p: CashCutParams, seed: int, snapshot_csv: Path) -> list[PortfolioLine]:
    rng = np.random.default_rng([seed, 5])
    lines = []
    for i in range(p.n_synthetic):
        d = int(rng.integers(20, 200))
        cost = Decimal(int(rng.integers(200, 6000))) / 100
        markup = Decimal(int(rng.integers(125, 260))) / 100
        lines.append(PortfolioLine(
            product_id=f"FAST-{i + 1:02d}", weekly_demand=d, unit_cost_e6=_to_e6(cost),
            price_e6=_to_e6(_EXACT.multiply(cost, markup)), on_hand=d, daily_demand=d / 7.0,
            days_since_last_sale=1.0, source="synthetic",
        ))
    with snapshot_csv.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            daily = float(row["daily_demand"])
            cost = Decimal(row["unit_cost"])
            lines.append(PortfolioLine(
                product_id=row["product_id"], weekly_demand=int(round(daily * 7)),
                unit_cost_e6=_to_e6(cost), price_e6=_to_e6(_EXACT.multiply(cost, p.snapshot_markup)),
                on_hand=int(row["on_hand"]), daily_demand=daily,
                days_since_last_sale=float(row["days_since_last_sale"]), source="sample_stock_snapshot.csv",
            ))
    return lines


def _cash_cut_simulate(lines: list[PortfolioLine], plan_by_week: list[dict[str, int]], weeks: int,
                       cap_e6: int) -> tuple[dict[str, int], dict[str, str]]:
    """Ventas fisicas del horizonte con lo que efectivamente se compro.

    Lead time 1 semana, pago contado (``payment_week(0) == 0``: sale de caja la semana del
    pedido). Venta perdida: la demanda que el stock no cubre. ``margin_lost`` valua cada
    unidad no vendida a ``precio - costo``.
    """
    on_hand = {ln.product_id: ln.on_hand for ln in lines}
    by_id = {ln.product_id: ln for ln in lines}
    pipeline: dict[int, dict[str, int]] = {}
    margin_lost = 0
    outflow_by_week = []
    max_over = 0
    lost_units = 0
    served = demand_total = 0
    for t in range(weeks):
        for pid, q in pipeline.pop(t, {}).items():
            on_hand[pid] += q
        for ln in lines:
            sold = min(on_hand[ln.product_id], ln.weekly_demand)
            lost = ln.weekly_demand - sold
            on_hand[ln.product_id] -= sold
            margin_lost += lost * (ln.price_e6 - ln.unit_cost_e6)
            lost_units += lost
            served += sold
            demand_total += ln.weekly_demand
        if t < weeks - 1:
            orders = plan_by_week[t]
            out = 0
            for pid, q in orders.items():
                if q > 0:
                    pipeline.setdefault(t + 1, {})[pid] = pipeline.get(t + 1, {}).get(pid, 0) + q
                    out += q * by_id[pid].unit_cost_e6
            week_paid = t + payment_week(0)
            outflow_by_week.append((week_paid, out))
            max_over = max(max_over, out - cap_e6)
    return (
        {"margin_lost": margin_lost},
        {
            "max_week_outflow_e6": str(max(o for _, o in outflow_by_week)),
            "cash_cap_week_e6": str(cap_e6),
            "max_over_cap_e6": str(max_over),
            "weeks_over_cap": str(sum(1 for _, o in outflow_by_week if o > cap_e6)),
            "lost_units": str(lost_units),
            "_fill": f"{served}/{demand_total}",
        },
    )


def _planned_weekly_buy(lines: list[PortfolioLine]) -> dict[str, int]:
    """Lo que el MRP de silo repone cada semana: el consumo. No mira E&O."""
    return {ln.product_id: ln.weekly_demand for ln in lines}


def _uniform_cut(plan: dict[str, int], factor: Decimal) -> dict[str, int]:
    return {pid: int(_EXACT.multiply(Decimal(q), factor).to_integral_value(rounding="ROUND_FLOOR")) for pid, q in plan.items()}


def _priority_allocation(lines: list[PortfolioLine], plan: dict[str, int], blocked: set[str],
                         cap_e6: int) -> tuple[dict[str, int], list[tuple[str, int, int]]]:
    """Defer por ``cost_at_risk``: se financia primero el margen por dolar mas alto.

    El margen que se pierde por cada dolar diferido es ``(precio - costo) / costo``; diferir
    primero donde ese cociente es mas bajo minimiza el margen perdido bajo el tope (misma
    logica de ``budget_deferral``: decidir que NO se hace y nombrarlo). Las lineas
    ``blocked`` (EXCESS/DEAD por L4) no reciben compra: su stock cubre la demanda.
    Devuelve el plan y la lista de diferidos ``(sku, unidades_en_riesgo, cost_at_risk_e6)``
    ordenada de mayor a menor costo en riesgo.
    """
    by_id = {ln.product_id: ln for ln in lines}
    ranked = sorted(
        (pid for pid in plan if pid not in blocked and plan[pid] > 0),
        key=lambda pid: (
            -_EXACT.divide(Decimal(by_id[pid].price_e6 - by_id[pid].unit_cost_e6), Decimal(by_id[pid].unit_cost_e6)),
            pid,
        ),
    )
    remaining = cap_e6
    out = {pid: 0 for pid in plan}
    for pid in ranked:
        cost = by_id[pid].unit_cost_e6
        q = min(plan[pid], remaining // cost)
        out[pid] = q
        remaining -= q * cost
    deferred = []
    for pid in plan:
        if pid in blocked:
            continue
        units = plan[pid] - out[pid]
        if units > 0:
            deferred.append((pid, units, units * by_id[pid].unit_cost_e6))
    deferred.sort(key=lambda r: (-r[2], -r[1], r[0]))
    return out, deferred


# ========================================================================= digest


def canonical_json(results: tuple[ShockResult, ...] | list[ShockResult]) -> str:
    return json.dumps([r.to_jsonable() for r in results], sort_keys=True, ensure_ascii=True,
                      separators=(",", ":"))


def canonical_digest(results: tuple[ShockResult, ...] | list[ShockResult]) -> str:
    return hashlib.sha256(canonical_json(results).encode("ascii")).hexdigest()


# ======================================================================= adaptador
#
# La llamada al DAG y la gobernanza de referencia. Unico punto de contacto con
# ``src.trunk`` ademas de los constructores de registros importados arriba.

_DAG = OperationalConstraintDAG()


def _evaluate(state: CanonicalWorldState, intent: PerturbationIntent):
    """La unica llamada al tronco. Devuelve el dossier completo (7 leyes, PR-1, guided)."""
    return _DAG.evaluate_intent(state, intent)


def _ppv_governance() -> GovernanceRecord:
    """Perfil de gobernanza de un comprador con bono PPV y sombreros sin umbral declarado.

    Los umbrales van en ``None`` a proposito: el oraculo no declara por el cliente cuanto
    deterioro tolera cada area (``objection.judge`` devolveria ``NO_EVALUABLE``).
    """
    return GovernanceRecord(hat_thresholds={k: None for k in HAT_KEYS}, incentive_scheme="ppv_only")


def _recommended_action(dossier) -> str:
    for opt in dossier.pr1_paths:
        if getattr(opt, "recommended", False):
            return str(opt.action)
    return ""


# ========================================================================= runners


def run_shock_1(seed: int = SEED, params: PerishableParams | None = None) -> ShockResult:
    """SHOCK-1: -10 % por MOQ 3x en perecible, bodega al 88 %, tope de caja semanal."""
    p = params or PerishableParams()
    demand = _perishable_demand(p, seed)
    moq_units = p.base_lot_units * p.moq_multiple
    disc_price_e6 = int(_EXACT.multiply(Decimal(p.unit_cost_e6), Decimal(1) - p.discount))

    state = CanonicalWorldState.from_records(
        skus=[SkuRecord(
            sku_id=p.sku, book_on_hand=float(p.initial_on_hand), on_order=0.0,
            daily_demand=p.daily_demand_mean, reorder_point=float(p.reorder_point_units),
            days_since_last_sale=0.0, unit_cost_e6=p.unit_cost_e6, list_price_e6=p.price_e6,
            shelf_life_days=float(p.shelf_life_days), physical_count_qty=float(p.initial_on_hand),
        )],
        suppliers=[SupplierContractRecord(
            sku_id=p.sku, supplier_id="Proveedor-Perecible", agreed_price_e6=p.unit_cost_e6,
            moq=float(moq_units), dpo_days=0, payment_terms_source="stated",
            lead_time_measured_mean=float(p.lead_time_days), lead_time_p90=float(p.lead_time_days),
            lead_time_std=0.5, lead_time_declared=float(p.lead_time_days),
        )],
        warehouse_spaces=[WarehouseSpaceRecord(
            location_id="WH-1", used_volume_m3=float(p.other_goods_m3),
            available_volume_m3=float(p.warehouse_capacity_m3),
            overflow_3pl_cost_m3_day_e6=_to_e6(p.overflow_fee_m3_day),
        )],
        sku_volumes_m3={p.sku: float(p.unit_volume_m3)},
        cash_weeks=[CashWeekRecord(week_index=w, committed_outflow_week_e6=0, cash_cap_week_e6=p.cash_cap_week_e6)
                    for w in range(math.ceil(p.horizon_days / 7))],
        governance=_ppv_governance(),
    )
    offer = PerturbationIntent(
        kind="negotiation", sku_ids=(p.sku,),
        proposed_delta={"order_qty": moq_units, "moq_qty": moq_units, "unit_price_e6": disc_price_e6,
                        "location_id": "WH-1"},
        operator_proposal_id="PPV-MOQ3X",
    )
    dossier = _evaluate(state, offer)
    laws = _laws(dossier)

    # Corredor A: la rama PPV toma el descuento. No consulta a nadie.
    a_comp, a_extra, a_fill = simulate_perishable(p, demand, lot_units=moq_units, unit_price_e6=disc_price_e6)
    runner_a = _runner(RUNNER_A, f"acepta MOQ {moq_units} u a -10 % en un solo lote", a_comp, a_fill,
                       sorted(a_extra.items()))

    vetoed = any(_status(laws, law) == "VIOLATIONS" for law in ("L3_ESPACIO_M3", "L4_ABSORCION_ENTROPIA", "L6_CAJA_SEMANAL"))
    splits = moq_units // p.base_lot_units
    staggered_dossier = None
    if vetoed:
        # B re-somete al tronco SU contrapropuesta: el mismo volumen comprometido en blanket
        # PO, entregado en tramos del lote habitual. Debe pasar L3/L4/L6 para ejecutarse.
        stagger = PerturbationIntent(
            kind="negotiation", sku_ids=(p.sku,),
            proposed_delta={"order_qty": moq_units, "delivery_splits": splits, "split_interval_weeks": 2,
                            "unit_price_e6": disc_price_e6, "location_id": "WH-1"},
            operator_proposal_id="TRUNK-BLANKET-STAGGER",
        )
        staggered_dossier = _evaluate(state, stagger)
        b_lot, b_price, b_decision = p.base_lot_units, disc_price_e6, (
            f"veta lote unico (L3/L4/L6) y escalona blanket PO en {splits} tramos de {p.base_lot_units} u")
    else:
        b_lot, b_price, b_decision = moq_units, disc_price_e6, "acepta (el tronco no marco L3/L4/L6)"
    b_comp, b_extra, b_fill = simulate_perishable(p, demand, lot_units=b_lot, unit_price_e6=b_price)
    # Variante conservadora: el proveedor NO acepta el blanket y B compra a precio de lista.
    c_comp, _, _ = simulate_perishable(p, demand, lot_units=b_lot, unit_price_e6=p.unit_cost_e6)
    runner_b = _runner(RUNNER_B, b_decision, b_comp, b_fill, sorted(b_extra.items()) + [
        ("conservative_no_discount_total_e6", sum(c_comp.values())),
    ])

    # PR-1 sobre el costo FISICO (evidencia, no decision): operador vs motor vs status quo.
    pr1 = rank_paths(
        [
            Scenario("Tu jugada: MOQ 3x -10 %", "lote unico", {"costo_fisico": runner_a.total_cost_e6 / 1e6},
                     action=OPERATOR_PREFIX + "negotiation:accept_moq"),
            Scenario("Blanket PO escalonada", "tramos del lote habitual", {"costo_fisico": runner_b.total_cost_e6 / 1e6},
                     action="trunk:staggered_blanket_po"),
            Scenario("Sin descuento, lote habitual", "status quo", {"costo_fisico": sum(c_comp.values()) / 1e6},
                     action=STATUS_QUO_PREFIX + "negotiation:hold"),
        ],
        [Objective("costo_fisico")],
    )
    perish = bound_order_quantity_by_expiry(
        float(moq_units), float(p.reorder_point_units), daily_demand=p.daily_demand_mean,
        shelf_life_days=float(p.shelf_life_days), unit_cost=float(_dec(disc_price_e6) / _E6), moq=float(moq_units),
    )
    m3 = Decimal(repr(required_space(float(p.unit_volume_m3), float(moq_units))))
    util = warehouse_utilization(float(p.other_goods_m3 + m3), float(p.warehouse_capacity_m3))
    evidence = [
        ("trunk_violated_laws", ",".join(dossier.violated_laws)),
        ("trunk_pr1_recommended_action", _recommended_action(dossier)),
        ("trunk_guided_status", str(dossier.guided_outcome.status)),
        ("independent_perishables_verdict", perish.verdict),
        ("independent_lot_m3", str(m3)),
        ("independent_utilization_after_lot", _fill_str(util)),
        ("physical_pr1_recommended", next(o.action for o in pr1 if o.recommended)),
    ]
    if staggered_dossier is not None:
        evidence += [
            ("staggered_L3", staggered_dossier.verdict_for("L3_ESPACIO_M3").status),
            ("staggered_L4", staggered_dossier.verdict_for("L4_ABSORCION_ENTROPIA").status),
            ("staggered_L6", staggered_dossier.verdict_for("L6_CAJA_SEMANAL").status),
            ("staggered_sha256_inputs", staggered_dossier.sha256_inputs),
        ]
    return ShockResult("SHOCK-1", "MOQ 3x -10% perecible, bodega 88% m3, tope de caja", runner_a, runner_b,
                       laws, dossier.sha256_inputs, tuple(evidence))


def run_shock_2(seed: int = SEED, params: PromoParams | None = None) -> ShockResult:
    """SHOCK-2: promo +40 % con runway 15 d y lead time medido 38 d."""
    p = params or PromoParams()
    state = CanonicalWorldState.from_records(
        skus=[SkuRecord(
            sku_id=p.sku, book_on_hand=p.initial_on_hand, on_order=0.0, daily_demand=p.daily_demand,
            unit_cost_e6=_to_e6(p.unit_cost), list_price_e6=_to_e6(p.price),
            physical_count_qty=p.initial_on_hand, days_since_last_sale=0.0,
        )],
        suppliers=[SupplierContractRecord(
            sku_id=p.sku, supplier_id="Proveedor-Promo", agreed_price_e6=_to_e6(p.unit_cost), dpo_days=30,
            payment_terms_source="stated", lead_time_measured_mean=float(p.lead_time_measured_days),
            lead_time_p90=float(p.lead_time_measured_days), lead_time_std=3.0,
            lead_time_declared=float(p.lead_time_declared_days),
        )],
    )
    lift = Decimal(repr(p.promo_magnitude)) - 1
    promo = PerturbationIntent(kind="promo_markdown", sku_ids=(p.sku,),
                               proposed_delta={"demand_lift_pct": lift}, operator_proposal_id="PROMO-40")
    dossier = _evaluate(state, promo)
    laws = _laws(dossier)

    plan_base = np.full(p.weeks, p.base_weekly_demand)
    lift_units = p.base_weekly_demand * (p.promo_magnitude - 1.0)

    # Corredor A: comercial lanza ya; compras repone con su lead time DECLARADO y sin ver la promo.
    world_a = _promo_world(p, p.planned_start_week, seed)
    kpis_a, _ = _run_promo(p, world_a, believed_lead_weeks=math.ceil(p.lead_time_declared_days / 7), plan=plan_base)
    runner_a = _runner(RUNNER_A, f"lanza promo en semana {p.planned_start_week}", {
        "procurement": _to_e6(kpis_a.procurement_cost), "holding": _to_e6(kpis_a.holding_cost),
        "shortage": _to_e6(kpis_a.shortage_cost), "fixed_order": _to_e6(kpis_a.fixed_order_cost),
    }, kpis_a.fill_rate, [("unfulfilled_units", repr(kpis_a.unfulfilled_units))])

    l2 = dossier.verdict_for("L2_TIEMPO_COBERTURA")
    plan_b = plan_base.copy()
    if l2.status == "VIOLATIONS":
        # Fecha minima viable: la promo arranca cuando llega el PO anticipado, emitido hoy,
        # al lead_time_p90 MEDIDO que el tronco reporta como metrica de L2. El plan de
        # compra de B incluye el alza en SU ventana (comercial y compras acoplados).
        start_b = math.ceil(float(l2.metric_value) / 7)
        b_lead = math.ceil(float(l2.metric_value) / 7)
        plan_b[start_b:start_b + p.promo_weeks] += lift_units
        decision = f"L2 VIOLATIONS: posterga promo a semana {start_b} y emite PO anticipado"
    else:
        # Sin alerta del tronco, B no sabe mas que A: misma fecha, mismo plan de silo.
        start_b, b_lead, decision = p.planned_start_week, math.ceil(p.lead_time_declared_days / 7), "lanza (L2 PASSED)"
    world_b = _promo_world(p, start_b, seed)
    kpis_b, _ = _run_promo(p, world_b, believed_lead_weeks=b_lead, plan=plan_b)
    runner_b = _runner(RUNNER_B, decision, {
        "procurement": _to_e6(kpis_b.procurement_cost), "holding": _to_e6(kpis_b.holding_cost),
        "shortage": _to_e6(kpis_b.shortage_cost), "fixed_order": _to_e6(kpis_b.fixed_order_cost),
    }, kpis_b.fill_rate, [("unfulfilled_units", repr(kpis_b.unfulfilled_units))])

    l2_ctx = dossier.law_context.get("L2_TIEMPO_COBERTURA", {})
    promo_checks = l2_ctx.get("promo_checks", ()) if isinstance(l2_ctx, dict) else ()
    evidence = (
        ("runway_days_base", str(p.runway_days)),
        ("lead_time_measured_days", str(p.lead_time_measured_days)),
        ("trunk_gap_min_viable_delay_days", str(l2_ctx.get("min_viable_delay_days")) if isinstance(l2_ctx, dict) else ""),
        ("trunk_promo_coverage_failed", str(any(not c.passed for c in promo_checks))),
        ("trunk_pr1_recommended_action", _recommended_action(dossier)),
        ("b_promo_start_week", str(start_b)),
        ("same_total_promo_lift_units", repr(float(world_a.demand.sum()) - float(world_b.demand.sum()))),
    )
    return ShockResult("SHOCK-2", "Promo +40% con runway 15d y lead time medido 38d", runner_a, runner_b,
                       laws, dossier.sha256_inputs, evidence)


def run_shock_3(seed: int = SEED, params: PhantomParams | None = None) -> ShockResult:
    """SHOCK-3: libro doble (3 % merma semanal + 10 % rechazo de muelle)."""
    p = params or PhantomParams()
    world = generate_world(seed=seed, n_skus=p.n_skus, n_suppliers=p.n_suppliers, weeks=p.weeks)
    sku_ids = tuple(s.sku for s in world.skus)
    dossiers: list = []

    def l1_gate(book: np.ndarray, physical: np.ndarray, est: np.ndarray, defect: float, week: int):
        state = CanonicalWorldState.from_records(skus=[
            SkuRecord(sku_id=sku_ids[i], book_on_hand=float(book[i]), daily_demand=float(est[i]) / 7.0,
                      unit_cost_e6=_to_e6(world.skus[i].unit_cost), physical_count_qty=float(physical[i]),
                      observed_defect_rate=defect)
            for i in range(len(sku_ids))
        ])
        intent = PerturbationIntent(kind="replenishment", sku_ids=sku_ids, proposed_delta={},
                                    operator_proposal_id=f"weekly-replan-w{week}")
        dossier = _evaluate(state, intent)
        dossiers.append(dossier)
        verdict = dossier.verdict_for("L1_MASA_FISICA")
        l1_ctx = dossier.law_context.get("L1_MASA_FISICA", {})
        eff = l1_ctx.get("effective_on_hand", {}) if isinstance(l1_ctx, dict) else {}
        bias = np.zeros(len(sku_ids))
        for i, sku in enumerate(sku_ids):
            if sku in eff and book[i] > 0:
                bias[i] = 1.0 - float(eff[sku]) / float(book[i])
        return verdict.status, bias

    kpis_a, info_a = _phantom_run(world, p, corrected=False, l1_gate=None)
    kpis_b, info_b = _phantom_run(world, p, corrected=True, l1_gate=l1_gate)
    wins = sum(1 for a, b in zip(info_a["per_sku_cost"], info_b["per_sku_cost"]) if b <= a)

    def comps(k: Kpis) -> dict[str, int]:
        return {"procurement": _to_e6(k.procurement_cost), "holding": _to_e6(k.holding_cost),
                "shortage": _to_e6(k.shortage_cost), "fixed_order": _to_e6(k.fixed_order_cost)}

    runner_a = _runner(RUNNER_A, "planifica sobre el libro (ciego)", comps(kpis_a), kpis_a.fill_rate)
    runner_b = _runner(RUNNER_B, f"L1 VIOLATIONS en {info_b['l1_triggers']}/{info_b['l1_calls']} conteos: corrige sesgo",
                       comps(kpis_b), kpis_b.fill_rate)
    first = dossiers[0]
    evidence = (
        ("l1_calls", str(info_b["l1_calls"])),
        ("l1_triggers", str(info_b["l1_triggers"])),
        ("win_rate_vs_blind", f"{wins}/{len(sku_ids)}"),
        ("first_count_l1_metric", str(first.verdict_for("L1_MASA_FISICA").metric_value)),
        ("dossier_chain_sha256", hashlib.sha256("".join(d.sha256_inputs for d in dossiers).encode()).hexdigest()),
    )
    return ShockResult("SHOCK-3", "Stock fantasma: 3% merma semanal + 10% rechazo en muelle", runner_a, runner_b,
                       _laws(first), first.sha256_inputs, evidence)


def run_shock_4(seed: int = SEED, params: DockParams | None = None) -> ShockResult:
    """SHOCK-4: consolidar 4 camiones en una ola semanal empuja B >= 0,85."""
    p = params or DockParams()
    from src.simworld.institucional import verdad_de  # misma fisica que simular_fisica

    cal = calendario_habil()
    spread = verdad_de(ParametrosCola(b=p.b_spread, n=p.resolvers, servicio_medio_h=p.service_hours,
                                      recepciones_por_turno=p.receptions_per_shift), cal)
    state = CanonicalWorldState.from_records(
        skus=[SkuRecord(sku_id="INBOUND-MIX", book_on_hand=1000.0, daily_demand=100.0, physical_count_qty=1000.0)],
        dock_flows=[DockFlowRecord(location_id="DOCK-1", arrival_rate_lambda=spread.lam,
                                   exception_prob_pe=spread.pe, service_rate_h=spread.h, staff_n=p.resolvers)],
    )
    mult = _EXACT.divide(Decimal(repr(p.b_consolidated)), Decimal(repr(p.b_spread)))
    consolidation = PerturbationIntent(
        kind="freight_consolidation", sku_ids=("INBOUND-MIX",),
        proposed_delta={"arrival_rate_multiplier": mult, "location_id": "DOCK-1"},
        operator_proposal_id="FREIGHT-4TRUCK-WAVE",
    )
    dossier = _evaluate(state, consolidation)
    laws = _laws(dossier)

    reg_cons = _dock_regime(p, p.b_consolidated, seed)
    reg_spread = _dock_regime(p, p.b_spread, seed)
    runner_a = _runner(RUNNER_A, "consolida 4 camiones por tarifa", _dock_cost(p, reg_cons, consolidated=True), None,
                       [("desviadas", reg_cons["desviadas"]), ("wait_hours", reg_cons["wait_hours"])])
    l5 = dossier.verdict_for("L5_COLAS_BYPASS")
    if l5.status == "VIOLATIONS":
        reg_b, cons_b, decision = reg_spread, False, f"L5 VIOLATIONS (B={l5.metric_value:.3f}): mantiene olas repartidas"
    else:
        reg_b, cons_b, decision = reg_cons, True, "consolida (L5 PASSED)"
    runner_b = _runner(RUNNER_B, decision, _dock_cost(p, reg_b, consolidated=cons_b), None,
                       [("desviadas", reg_b["desviadas"]), ("wait_hours", reg_b["wait_hours"])])
    evidence = (
        ("trunk_b", str(l5.metric_value)),
        ("trunk_pr1_recommended_action", _recommended_action(dossier)),
        ("regimen_consolidated", reg_cons["regimen"]),
        ("regimen_spread", reg_spread["regimen"]),
        ("wq_mmc_h_consolidated", repr(round(reg_cons["wq_mmc_h"], 9))),
        ("wq_mmc_h_spread", repr(round(reg_spread["wq_mmc_h"], 9))),
        ("wq_ggc_h_consolidated", repr(round(reg_cons["wq_ggc_h"], 9))),
        ("freight_saving_e6", str(_dock_cost(p, reg_spread, consolidated=False)["freight"]
                                  - _dock_cost(p, reg_cons, consolidated=True)["freight"])),
    )
    return ShockResult("SHOCK-4", "Consolidacion de 4 camiones: presion de bypass B >= 0,85", runner_a, runner_b,
                       laws, dossier.sha256_inputs, evidence)


def run_shock_5(seed: int = SEED, params: CashCutParams | None = None, data_dir: Path | None = None) -> ShockResult:
    """SHOCK-5: recorte -25 % del tope semanal de caja."""
    p = params or CashCutParams()
    snapshot = (data_dir or _wt_root() / "data") / "sample_stock_snapshot.csv"
    lines = _portfolio(p, seed, snapshot)
    plan = _planned_weekly_buy(lines)
    cap_original = sum(q * ln.unit_cost_e6 for q, ln in zip(plan.values(), lines))
    cap_cut = int(_EXACT.multiply(Decimal(cap_original), Decimal(1) - p.cut).to_integral_value(rounding="ROUND_FLOOR"))

    state = CanonicalWorldState.from_records(
        skus=[SkuRecord(sku_id=ln.product_id, book_on_hand=float(ln.on_hand), on_order=0.0,
                        daily_demand=ln.daily_demand, days_since_last_sale=ln.days_since_last_sale,
                        unit_cost_e6=ln.unit_cost_e6, list_price_e6=ln.price_e6,
                        physical_count_qty=float(ln.on_hand)) for ln in lines],
        suppliers=[SupplierContractRecord(sku_id=ln.product_id, supplier_id=f"SUP-{ln.source}",
                                          agreed_price_e6=ln.unit_cost_e6, dpo_days=0, payment_terms_source="stated",
                                          lead_time_measured_mean=7.0, lead_time_p90=7.0, lead_time_std=1.0,
                                          kraljic_quadrant="leverage") for ln in lines],
        cash_weeks=[CashWeekRecord(week_index=w, committed_outflow_week_e6=0, cash_cap_week_e6=cap_original)
                    for w in range(p.weeks)],
    )
    delta: dict[str, Decimal | int | str] = {"cash_cap_cut_pct": p.cut}
    for pid, q in plan.items():
        delta[f"order_qty:{pid}"] = int(q)
    cut = PerturbationIntent(kind="cash_cut", sku_ids=tuple(plan), proposed_delta=delta,
                             operator_proposal_id="CFO-CUT-25")
    dossier = _evaluate(state, cut)
    laws = _laws(dossier)

    # Corredor A: recorte parejo del 25 % sobre cada linea, cada semana.
    plan_a = _uniform_cut(plan, Decimal(1) - p.cut)
    comp_a, extra_a = _cash_cut_simulate(lines, [plan_a] * (p.weeks - 1), p.weeks, cap_cut)
    runner_a = _runner(RUNNER_A, "recorte uniforme 25 % por linea", comp_a, _fraction(extra_a.pop("_fill")),
                       sorted(extra_a.items()))

    l6 = dossier.verdict_for("L6_CAJA_SEMANAL")
    l4_ctx = dossier.law_context.get("L4_ABSORCION_ENTROPIA", {})
    l6_ctx = dossier.law_context.get("L6_CAJA_SEMANAL", {})
    blocked = set(l4_ctx.get("excess_or_dead_skus", ())) if isinstance(l4_ctx, dict) else set()
    if l6.status == "VIOLATIONS":
        plan_b, deferred = _priority_allocation(lines, plan, blocked, cap_cut)
        decision = (f"L6 VIOLATIONS: difiere por cost_at_risk, bloquea {len(blocked)} SKU EXCESS/DEAD (L4), "
                    "prioriza extension DPO (L7)")
    else:
        plan_b, deferred, decision = plan, [], "sin cambio (L6 PASSED)"
    comp_b, extra_b = _cash_cut_simulate(lines, [plan_b] * (p.weeks - 1), p.weeks, cap_cut)

    by_id = {ln.product_id: ln for ln in lines}
    liquidation_e6 = 0
    for pid in sorted(blocked):
        ln = by_id[pid]
        eo = classify_sku(SkuStock(product_id=pid, on_hand=float(ln.on_hand), daily_demand=ln.daily_demand,
                                   unit_cost=float(_dec(ln.unit_cost_e6) / _E6),
                                   days_since_last_sale=ln.days_since_last_sale))
        if eo.classification in (EXCESS, DEAD):
            liquidation_e6 += _to_e6(_EXACT.multiply(Decimal(repr(eo.excess_value)), p.liquidation_recovery))
    cogs_annual = sum(_dec(ln.unit_cost_e6) / _E6 * Decimal(ln.weekly_demand) * 52 for ln in lines)
    rev_annual = sum(_dec(ln.price_e6) / _E6 * Decimal(ln.weekly_demand) * 52 for ln in lines)
    dpo = cash_release_plan(revenue=float(rev_annual), cogs=float(cogs_annual), dpo_days=float(p.dpo_extension_days))
    runner_b = _runner(RUNNER_B, decision, comp_b, _fraction(extra_b.pop("_fill")), sorted(extra_b.items()) + [
        ("deferred_by_cost_at_risk", ";".join(f"{pid}:{u}:{c}" for pid, u, c in deferred)),
        ("liquidation_cash_release_e6", liquidation_e6),
        ("dpo_target_extension_days", p.dpo_extension_days),
        ("dpo_cash_release_e6", _to_e6(Decimal(repr(dpo.total_cash_released)))),
    ])
    evidence = (
        ("cash_cap_original_e6", str(cap_original)),
        ("cash_cap_cut_e6", str(cap_cut)),
        ("trunk_l6_breached_weeks", str(l6_ctx.get("breached_weeks")) if isinstance(l6_ctx, dict) else ""),
        ("trunk_l4_excess_or_dead", ",".join(sorted(blocked))),
        ("trunk_dpo_release_per_day_e6", str(l6_ctx.get("dpo_release_per_day_e6")) if isinstance(l6_ctx, dict) else ""),
        ("trunk_pr1_recommended_action", _recommended_action(dossier)),
        ("evaluation_order", ",".join(dossier.evaluation_order)),
    )
    return ShockResult("SHOCK-5", "CFO recorta 25% el tope semanal de caja", runner_a, runner_b, laws,
                       dossier.sha256_inputs, evidence)


#: Las leyes que con solo ventas + stock NO tienen insumo (spec seccion 3.6, fila "Minimo").
LEVEL0_UNEVALUABLE = ("L1_MASA_FISICA", "L3_ESPACIO_M3", "L5_COLAS_BYPASS", "L6_CAJA_SEMANAL", "L7_INCENTIVOS_AUTORIDAD")


def level0_two_csv_state(data_dir: Path | None = None) -> CanonicalWorldState:
    """El estado que el tronco arma con SOLO ``ventas.csv`` + ``stock.csv``.

    Los dos archivos son los frios del repo (``data/sample_pricing.csv`` como ventas y
    ``data/sample_stock_snapshot.csv`` como stock), copiados con esos nombres a un
    directorio temporal: el cargador recibe exactamente dos rutas y nada mas.
    """
    src_dir = data_dir or _wt_root() / "data"
    with tempfile.TemporaryDirectory() as tmp:
        ventas = Path(tmp) / "ventas.csv"
        stock = Path(tmp) / "stock.csv"
        ventas.write_bytes((src_dir / "sample_pricing.csv").read_bytes())
        stock.write_bytes((src_dir / "sample_stock_snapshot.csv").read_bytes())
        return load_level0_from_csvs(ventas, stock)


def run_shock_6(data_dir: Path | None = None) -> ShockResult:
    """SHOCK-6: el tronco alimentado SOLO con ``ventas.csv`` + ``stock.csv``.

    Se evaluan los seis tipos de intencion sobre los SKU que el stock trae; ninguna puede
    levantar, y en todas las leyes sin insumo deben salir ``NOT_EVALUABLE`` con columnas
    faltantes y riesgo nombrados. L2 y L4 pueden dar veredicto si el insumo alcanza
    (spec seccion 3.6, fila "Minimo"); si lo dan, con cifra, nunca con un 0 inventado.
    """
    state = level0_two_csv_state(data_dir)
    sku_ids = tuple(s for i, s in enumerate(state.skus.sku_ids) if bool(state.skus.has_book_on_hand[i]))
    intents = (
        PerturbationIntent(kind="negotiation", sku_ids=sku_ids, proposed_delta={"order_qty": 100}),
        PerturbationIntent(kind="replenishment", sku_ids=sku_ids, proposed_delta={"order_qty": 100}),
        PerturbationIntent(kind="promo_markdown", sku_ids=sku_ids, proposed_delta={"demand_lift_pct": Decimal("0.4")}),
        PerturbationIntent(kind="lead_time_shock", sku_ids=sku_ids, proposed_delta={"lead_time_delta_days": 7}),
        PerturbationIntent(kind="cash_cut", sku_ids=sku_ids, proposed_delta={"cash_cap_cut_pct": Decimal("0.25")}),
        PerturbationIntent(kind="freight_consolidation", sku_ids=sku_ids, proposed_delta={"trucks_consolidated": 4}),
    )
    exceptions: list[str] = []
    per_kind: list[tuple[str, str]] = []
    first_laws: tuple[LawRow, ...] = ()
    first_sha = ""
    fabricated = 0
    for intent in intents:
        try:
            dossier = _evaluate(state, intent)
        except Exception as exc:  # el oraculo CUENTA las excepciones; no las deja pasar en silencio
            exceptions.append(f"{intent.kind}:{type(exc).__name__}:{exc}")
            continue
        rows = _laws(dossier)
        if not first_laws:
            first_laws, first_sha = rows, dossier.sha256_inputs
        for row in rows:
            if row.status == "NOT_EVALUABLE" and (row.metric_value is not None or not row.missing_columns
                                                   or not row.risk_if_skipped.strip()):
                fabricated += 1
            if row.law_id in LEVEL0_UNEVALUABLE and row.status != "NOT_EVALUABLE":
                fabricated += 1
        per_kind.append((intent.kind, ",".join(f"{r.law_id}={r.status}" for r in rows)))

    masks = {
        "has_cycle_count": int(state.skus.has_cycle_count.sum()),
        "has_book_bias": int(state.skus.has_book_bias.sum()),
        "has_unit_volume": int(state.space.has_unit_volume.sum()),
        "n_locations": len(state.space.location_ids),
        "n_docks": len(state.dock.location_ids),
        "n_cash_weeks": len(state.cash.week_indices),
        "n_supplier_rows": len(state.suppliers.sku_ids),
        "has_on_order": int(state.skus.has_on_order.sum()),
    }
    evidence = (
        ("source_files", ",".join(state.source_files)),
        ("n_skus_in_state", str(len(state.skus.sku_ids))),
        ("n_skus_evaluated", str(len(sku_ids))),
        ("exceptions", str(len(exceptions))),
        ("exception_detail", " | ".join(exceptions)),
        ("fabricated_values", str(fabricated)),
        *((f"mask_{k}", str(v)) for k, v in sorted(masks.items())),
        *((f"kind_{k}", v) for k, v in per_kind),
    )
    return ShockResult("SHOCK-6", "Degradacion honesta Nivel 0 con ventas.csv + stock.csv", None, None,
                       first_laws, first_sha, evidence)


def _fraction(text: str) -> Decimal:
    num, den = text.split("/")
    return Decimal(int(num)) / Decimal(int(den)) if int(den) else Decimal(1)


def _wt_root() -> Path:
    return Path(__file__).resolve().parents[2]


SHOCK_RUNNERS = (run_shock_1, run_shock_2, run_shock_3, run_shock_4, run_shock_5, run_shock_6)


def run_all(seed: int = SEED) -> tuple[ShockResult, ...]:
    """Los seis choques, en orden. Misma semilla, mismo JSON canonico, byte a byte."""
    return (
        run_shock_1(seed),
        run_shock_2(seed),
        run_shock_3(seed),
        run_shock_4(seed),
        run_shock_5(seed),
        run_shock_6(),
    )


if __name__ == "__main__":  # pragma: no cover - uso manual: imprime el digest
    results = run_all()
    for r in results:
        a = r.runner_a.total_cost_e6 if r.runner_a else None
        b = r.runner_b.total_cost_e6 if r.runner_b else None
        print(r.shock_id, a, b, [w.status for w in r.laws])
    print(canonical_digest(results))
