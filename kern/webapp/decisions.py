"""Decision-support API — thin FastAPI layer over ``src.decision_support``.

Each route takes a small JSON body (form-first, few fields), calls the matching pure
function, and returns a serialized ``DecisionCard`` (verdict + guardrails + ranked
options). Domain/range errors from the engine surface as 422 with a Spanish message;
"not feasible" cases are not errors — the engine returns a red verdict.
"""

from __future__ import annotations

from dataclasses import asdict

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from scm_agent import Orchestrator
from src import decision_support as ds
from src.campaign_simulator import ScheduledReplenishment, simulate_campaign_feasibility
from src.cross_impact import measure as measure_cross_impact
from src.eoq import PriceBreak
from src.hats import (
    HAT_COMPRADOR,
    HAT_MERMA,
    HAT_TRANSPORTE,
    HATS,
    Candidate,
    FreightProfile,
    HatConfig,
    HatInputs,
    PerishableProfile,
)
from src.trunk.types import PerturbationIntent, to_decimal
from src.trunk.world_state import load_level0_from_rows

router = APIRouter(prefix="/api/decide", tags=["decisiones"])


def _card_or_422(fn, **kwargs) -> dict:
    """Run a decision function; turn engine ValueErrors into a 422 with its Spanish message."""
    try:
        return fn(**kwargs).to_dict()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _run_or_422(fn, *args, **kwargs) -> dict:
    """Run an engine helper; turn ValueErrors into a 422 response."""
    try:
        return fn(*args, **kwargs)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


class CapacidadIn(BaseModel):
    entrada_unidades_dia: float = Field(..., ge=0)
    salida_unidades_dia: float = Field(..., ge=0)
    num_operarios: int = Field(..., ge=1)
    unidades_hora_operario: float = Field(..., gt=0)
    horas_turno: float = Field(..., gt=0)


@router.post("/capacidad")
def decide_capacidad(body: CapacidadIn) -> dict:
    return _card_or_422(ds.viabilidad_operativa, **body.model_dump())


class NegociacionIn(BaseModel):
    costo_unitario: float = Field(..., gt=0)
    precio_venta: float = Field(..., gt=0)
    margen_minimo_pct: float = Field(..., gt=0, lt=1)
    lead_time_actual_dias: float = Field(..., gt=0)
    demanda_std_dia: float = Field(0.0, ge=0)
    nivel_servicio: float = Field(0.95, gt=0, lt=1)
    demanda_media_dia: float = Field(0.0, ge=0)
    lead_time_std_dias: float = Field(0.0, ge=0)


@router.post("/negociacion")
def decide_negociacion(body: NegociacionIn) -> dict:
    return _card_or_422(ds.negociacion_proveedor, **body.model_dump())


class ProveedorIn(BaseModel):
    actual_precio: float = Field(..., gt=0)
    actual_otif: float = Field(..., ge=0, le=1)
    actual_lead: float = Field(..., gt=0)
    actual_defectos: float = Field(..., ge=0, le=1)
    alt_precio: float = Field(..., gt=0)
    alt_otif: float = Field(..., ge=0, le=1)
    alt_lead: float = Field(..., gt=0)
    alt_defectos: float = Field(..., ge=0, le=1)


@router.post("/proveedor")
def decide_proveedor(body: ProveedorIn) -> dict:
    return _card_or_422(ds.cambiar_proveedor, **body.model_dump())


class InventarioIn(BaseModel):
    demanda_media_periodo: float = Field(..., gt=0)
    demanda_std_periodo: float = Field(..., ge=0)
    lead_time_periodos: float = Field(..., gt=0)
    nivel_servicio: float = Field(..., gt=0, lt=1)
    costo_unitario: float = Field(..., gt=0)
    costo_ordenar: float = Field(..., gt=0)
    holding_rate_anual: float = Field(..., gt=0, le=5)
    periodos_por_anio: float = Field(52.0, gt=0)
    stock_actual: float | None = Field(None, ge=0)


@router.post("/inventario")
def decide_inventario(body: InventarioIn) -> dict:
    return _card_or_422(ds.niveles_inventario, **body.model_dump())


class CompraIn(BaseModel):
    # ge=0 y no gt=0: el cero lo rechaza el motor, que lo explica en espanol.
    monto_compra: float = Field(..., ge=0)
    inventario_actual_valor: float = Field(..., ge=0)
    cogs_anual: float = Field(..., gt=0)
    ventas_anual: float = Field(..., gt=0)
    dio_objetivo_max: float = Field(90.0, gt=0)
    dso_dias: float = Field(45.0, ge=0)
    dpo_dias: float = Field(30.0, ge=0)
    lead_time_dias: float | None = Field(None, gt=0)


@router.post("/compra")
def decide_compra(body: CompraIn) -> dict:
    return _card_or_422(ds.aprobar_compra, **body.model_dump())


class LiquidarIn(BaseModel):
    unidades_excedente: float = Field(..., gt=0)
    costo_unitario: float = Field(..., gt=0)
    precio_actual: float = Field(..., gt=0)
    valor_recuperacion_pct: float = Field(0.4, gt=0, le=1)
    precio_propuesto: float | None = Field(None, gt=0)
    holding_rate_anual: float | None = Field(None, gt=0, le=5)
    meses_retencion: float | None = Field(None, gt=0, le=36)


@router.post("/liquidar")
def decide_liquidar(body: LiquidarIn) -> dict:
    return _card_or_422(ds.liquidar_stock, **body.model_dump())


class CampanaTarjetaIn(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    unidades_campana: float = Field(..., gt=0)
    dias_al_lanzamiento: int = Field(..., ge=1)
    en_estante: float = Field(..., ge=0)
    en_camino: float = Field(0.0, ge=0)
    eta_en_camino: int = Field(0, ge=0)
    reservado_contrato: float = Field(0.0, ge=0)
    plazo_normal: int = Field(42, ge=1)
    plazo_aereo: int = Field(10, ge=1)
    dias_campana: int = Field(28, ge=1)
    precio: float = Field(100.0, gt=0)
    costo_producto: float = Field(55.0, ge=0)
    flete_normal: float = Field(5.0, ge=0)
    pauta: float = Field(0.0, ge=0)
    prima_aereo: float = Field(30.0, ge=0)
    sku: str = Field("SKU-CAMPANA", min_length=1)


class ReposicionIn(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    dia_llegada: int = Field(..., ge=1, le=365)
    cantidad: float = Field(..., gt=0)


class CampanaIn(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    sku: str = Field("SKU-PROMO", min_length=1, max_length=64)
    stock_inicial: float = Field(..., ge=0)
    demanda_base_diaria: float = Field(..., gt=0)
    inicio_campana_dia: int = Field(..., ge=1, le=180)
    duracion_campana_dias: int = Field(..., ge=1, le=90)
    lift_pct: float = Field(..., ge=0.0, le=10.0)
    reposiciones: list[ReposicionIn] = Field(default_factory=list, max_length=20)
    horizonte_dias: int = Field(60, ge=7, le=180)
    costo_flete_normal: float = Field(2.0, ge=0)
    costo_flete_urgente: float = Field(7.0, ge=0)
    penalidad_venta_perdida: float = Field(15.0, gt=0)
    costo_mantener_diario: float = Field(0.01, ge=0)


def _es_factible_pasivo(body: CampanaIn, start_day: int, rep_por_dia: dict[int, float]) -> bool:
    inv = body.stock_inicial
    end_day = start_day + body.duracion_campana_dias - 1
    for t in range(1, body.horizonte_dias + 1):
        mult = 1.0 + body.lift_pct if start_day <= t <= end_day else 1.0
        inv = inv + rep_por_dia.get(t, 0.0) - body.demanda_base_diaria * mult
        if inv < 0:
            return False
    return True


def _buscar_dia_seguro(body: CampanaIn, reps: list[ScheduledReplenishment]) -> int | None:
    max_start = body.horizonte_dias - body.duracion_campana_dias + 1
    if max_start <= body.inicio_campana_dia:
        return None
    rep_por_dia: dict[int, float] = {}
    for r in reps:
        rep_por_dia[r.arrival_day] = rep_por_dia.get(r.arrival_day, 0.0) + r.quantity
    for d in range(body.inicio_campana_dia + 1, max_start + 1):
        if not _es_factible_pasivo(body, d, rep_por_dia):
            continue
        verif = simulate_campaign_feasibility(
            sku=body.sku,
            initial_on_hand=body.stock_inicial,
            daily_base_demand=body.demanda_base_diaria,
            campaign_start_day=d,
            campaign_duration_days=body.duracion_campana_dias,
            campaign_lift_pct=body.lift_pct,
            scheduled_replenishments=reps,
            horizon_days=body.horizonte_dias,
            regular_freight_unit_cost=body.costo_flete_normal,
            expedite_freight_unit_cost=body.costo_flete_urgente,
            unserved_demand_penalty_unit=body.penalidad_venta_perdida,
            daily_holding_cost_unit=body.costo_mantener_diario,
        )
        if verif.is_feasible:
            return d
    return None


def _resumen_campana(res, body: CampanaIn, dia_seguro: int | None) -> str:
    if res.is_feasible:
        return (
            f"Campaña factible desde el día {body.inicio_campana_dia}: "
            "el inventario y las reposiciones cubren el alza de demanda sin quiebres."
        )
    espera = (
        f"Esperar {dia_seguro - body.inicio_campana_dia} días (lanzar el día {dia_seguro})"
        if dia_seguro is not None
        else "No alcanza un lanzamiento sin quiebre dentro del horizonte actual"
    )
    return (
        f"Quiebre proyectado en el día {res.stockout_day} ({res.delay_days} días en falta; "
        f"{res.unmet_demand_units:,.0f} u sin stock). {espera}; "
        f"puente urgente cuesta ${res.total_expedite_cost:,.0f}."
    )


def evaluar_campana(body: CampanaIn) -> dict:
    """Run campaign feasibility simulation and return JSON-safe breakdown."""
    if body.duracion_campana_dias > body.horizonte_dias:
        raise ValueError("la duración de la campaña no puede superar el horizonte")
    reps = [ScheduledReplenishment(arrival_day=r.dia_llegada, quantity=r.cantidad) for r in body.reposiciones]
    res = simulate_campaign_feasibility(
        sku=body.sku,
        initial_on_hand=body.stock_inicial,
        daily_base_demand=body.demanda_base_diaria,
        campaign_start_day=body.inicio_campana_dia,
        campaign_duration_days=body.duracion_campana_dias,
        campaign_lift_pct=body.lift_pct,
        scheduled_replenishments=reps,
        horizon_days=body.horizonte_dias,
        regular_freight_unit_cost=body.costo_flete_normal,
        expedite_freight_unit_cost=body.costo_flete_urgente,
        unserved_demand_penalty_unit=body.penalidad_venta_perdida,
        daily_holding_cost_unit=body.costo_mantener_diario,
    )
    dia_seguro = body.inicio_campana_dia if res.is_feasible else _buscar_dia_seguro(body, reps)
    espera = (dia_seguro - body.inicio_campana_dia) if dia_seguro is not None else None
    return {
        "sku": res.sku,
        "veredicto": res.verdict,
        "es_factible": res.is_feasible,
        "dia_quiebre": res.stockout_day,
        "proxima_reposicion_dia": res.next_replenishment_day,
        "dias_con_quiebre": res.delay_days,
        "dia_seguro_sugerido": dia_seguro,
        "dias_espera_sugeridos": espera,
        "demanda_no_atendida": round(res.unmet_demand_units, 2),
        "unidades_flete_urgente": round(res.optimal_expedite_units, 2),
        "costo_flete_urgente": round(res.total_expedite_cost, 2),
        "precio_sombra_max": round(res.max_shadow_price, 4),
        "resumen": _resumen_campana(res, body, dia_seguro),
        "trayectoria": [
            {
                "dia": int(p["day"]),
                "demanda": round(p["demand"], 2),
                "reposicion": round(p["replenishment"], 2),
                "inventario_proyectado": round(p["projected_inventory"], 2),
                "quiebre": bool(p["is_stockout"]),
            }
            for p in res.daily_trajectory
        ],
    }


@router.post("/campana")
def decide_campana(body: CampanaIn | CampanaTarjetaIn) -> dict:
    if isinstance(body, CampanaTarjetaIn):
        return _card_or_422(ds.evaluar_campana, **body.model_dump())
    return _run_or_422(evaluar_campana, body)


class PromoTroncoIn(BaseModel):
    sku: str = Field(..., min_length=1)
    on_hand: float = Field(..., ge=0)
    daily_demand: float = Field(..., ge=0)
    promo_lift_pct: float = Field(..., ge=0)
    on_order: float | None = Field(None, ge=0)
    lead_time_p90_days: float | None = Field(None, gt=0)
    unit_cost: float | None = Field(None, gt=0)
    list_price: float | None = Field(None, gt=0)


def _promo_tronco_state(body: PromoTroncoIn):
    sales_row: dict[str, object] = {"sku": body.sku, "daily_demand": body.daily_demand}
    if body.unit_cost is not None:
        sales_row["unit_cost"] = body.unit_cost
    if body.list_price is not None:
        sales_row["list_price"] = body.list_price
    stock_row: dict[str, object] = {"sku": body.sku, "on_hand": body.on_hand}
    if body.on_order is not None:
        stock_row["on_order"] = body.on_order
    receipts_rows = None
    if body.lead_time_p90_days is not None:
        receipts_rows = [
            {"sku": body.sku, "supplier": "PROV-NIVEL0", "actual_lead_time_days": body.lead_time_p90_days},
            {"sku": body.sku, "supplier": "PROV-NIVEL0", "actual_lead_time_days": body.lead_time_p90_days},
        ]
    return load_level0_from_rows(sales_rows=[sales_row], stock_rows=[stock_row], receipts_rows=receipts_rows)


def _serialize_dossier(dossier) -> dict:
    overall = (
        "VIOLATIONS" if dossier.violated_laws
        else ("NOT_EVALUABLE" if dossier.unevaluable_laws else "PASSED")
    )
    verdicts = {
        v.law_id: {
            "status": v.status,
            "evidence_chip": v.evidence_chip,
            "missing_columns": list(v.missing_columns),
            "detail": v.detail,
        }
        for v in dossier.verdicts
    }
    return {
        "overall_status": overall,
        "violated_laws": list(dossier.violated_laws),
        "unevaluable_laws": list(dossier.unevaluable_laws),
        "verdicts": verdicts,
        "pr1_paths": [asdict(p) for p in dossier.pr1_paths],
        "conservation_delta_e6": dossier.conservation_delta_e6,
        "sha256_inputs": dossier.sha256_inputs,
    }


@router.post("/promo-tronco")
def decide_promo_tronco(body: PromoTroncoIn) -> dict:
    try:
        state = _promo_tronco_state(body)
        intent = PerturbationIntent(
            kind="promo_markdown",
            sku_ids=(body.sku,),
            proposed_delta={"promo_lift_pct": to_decimal(body.promo_lift_pct)},
        )
        dossier = Orchestrator(clients_root=None).run_coupled(state, intent)
        return _serialize_dossier(dossier)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


class DescuentoCruzadoIn(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    sku: str = Field("SKU-VOLUMEN", min_length=1, max_length=64)
    demanda_anual: float = Field(..., gt=0)
    std_semanal: float = Field(..., ge=0)
    lead_time_semanas: float = Field(..., gt=0, le=52)
    costo_unitario: float = Field(..., gt=0)
    lote_actual: float = Field(..., gt=0)
    lote_propuesto: float = Field(..., gt=0)
    descuento_pct: float = Field(..., ge=0.0, lt=0.95)
    nivel_servicio_actual: float = Field(0.95, gt=0, lt=1)
    nivel_servicio_propuesto: float = Field(0.95, gt=0, lt=1)
    costo_ordenar: float = Field(75.0, gt=0)
    holding_rate_anual: float = Field(0.25, gt=0, le=2.0)
    wacc: float = Field(0.12, gt=0, lt=2.0)
    peso_kg_unidad: float | None = Field(None, gt=0)
    distancia_km: float | None = Field(None, gt=0)
    vida_util_dias: float | None = Field(None, gt=0)


_UNMEASURED_REASONS = {
    HAT_TRANSPORTE: "No medido: falta declarar peso_kg_unidad y distancia_km.",
    HAT_MERMA: "No medido: falta declarar vida_util_dias.",
}


def _construir_hat_inputs(body: DescuentoCruzadoIn) -> HatInputs:
    if body.wacc >= body.holding_rate_anual:
        raise ValueError("el WACC debe ser menor que la tasa anual de mantener stock")
    freight = (
        FreightProfile(weight_kg_per_unit=body.peso_kg_unidad, distance_km=body.distancia_km)
        if body.peso_kg_unidad is not None and body.distancia_km is not None
        else None
    )
    perishable = (
        PerishableProfile(shelf_life_days=body.vida_util_dias)
        if body.vida_util_dias is not None
        else None
    )
    breaks: list[PriceBreak] = [PriceBreak(min_quantity=0.0, unit_cost=body.costo_unitario)]
    if body.descuento_pct > 0:
        breaks.append(
            PriceBreak(
                min_quantity=body.lote_propuesto,
                unit_cost=body.costo_unitario * (1.0 - body.descuento_pct),
            )
        )
    breaks.sort(key=lambda b: b.min_quantity)
    return HatInputs(
        sku=body.sku,
        annual_demand=body.demanda_anual,
        mean_weekly=body.demanda_anual / 52.0,
        std_weekly=body.std_semanal,
        lead_time_weeks=body.lead_time_semanas,
        unit_cost=body.costo_unitario,
        price_breaks=tuple(breaks),
        price_breaks_assumed=False,
        config=HatConfig(
            order_cost=body.costo_ordenar,
            holding_rate=body.holding_rate_anual,
            wacc=body.wacc,
        ),
        freight=freight,
        perishable=perishable,
    )


def _areas_no_medidas(excluded: tuple[str, ...]) -> list[dict[str, str]]:
    return [
        {
            "area": area,
            "label": HATS[area].label,
            "motivo": _UNMEASURED_REASONS.get(area, "No medido: faltan datos físicos."),
        }
        for area in excluded
    ]


def _resumen_descuento(veredicto: str, delta_neto: float, ahorro_bruto: float, descuento_pct: float) -> str:
    if veredicto == "CONVIENE":
        return (
            f"Conviene: el descuento de {descuento_pct * 100:.1f}% (ahorro bruto ${ahorro_bruto:,.0f}/año) "
            f"baja el costo total del sistema en ${abs(delta_neto):,.0f}/año."
        )
    if veredicto == "NO_CONVIENE":
        return (
            f"No conviene: aunque el precio de compra baja ${ahorro_bruto:,.0f}/año, "
            f"el capital inmovilizado y el mantener suben el costo total en ${delta_neto:,.0f}/año."
        )
    return "Neutro: el descuento empata con el costo adicional de mantener el lote."


def evaluar_descuento_cruzado(body: DescuentoCruzadoIn) -> dict:
    """Measure cross-area impact of a volume-discount lot proposal vs. current lot."""
    inputs = _construir_hat_inputs(body)
    cur = Candidate(order_quantity=body.lote_actual, service_level=body.nivel_servicio_actual)
    prop = Candidate(order_quantity=body.lote_propuesto, service_level=body.nivel_servicio_propuesto)
    ci = measure_cross_impact(inputs, cur, prop, HAT_COMPRADOR)
    delta_neto = ci.judge_cost_proposed - ci.judge_cost_current
    if delta_neto < -1e-6:
        veredicto = "CONVIENE"
    elif delta_neto > 1e-6:
        veredicto = "NO_CONVIENE"
    else:
        veredicto = "NEUTRO"
    ahorro_bruto = body.demanda_anual * body.costo_unitario * body.descuento_pct
    return {
        "sku": ci.sku,
        "lote_actual": body.lote_actual,
        "lote_propuesto": body.lote_propuesto,
        "descuento_pct": body.descuento_pct,
        "costo_juez_actual": round(ci.judge_cost_current, 2),
        "costo_juez_propuesto": round(ci.judge_cost_proposed, 2),
        "delta_costo_neto": round(delta_neto, 2),
        "ahorro_unitario_bruto_anual": round(ahorro_bruto, 2),
        "conviene": delta_neto < -1e-6,
        "veredicto": veredicto,
        "impacto_por_area": [
            {
                "area": r.hat_key,
                "label": HATS[r.hat_key].label,
                "kpi": r.kpi_name,
                "actual": round(r.value_current, 4),
                "propuesto": round(r.value_proposed, 4),
                "delta": round(r.delta, 4),
            }
            for r in ci.rows
        ],
        "areas_no_medidas": _areas_no_medidas(ci.excluded_hats),
        "resumen": _resumen_descuento(veredicto, delta_neto, ahorro_bruto, body.descuento_pct),
    }


@router.post("/descuento-cruzado")
def decide_descuento_cruzado(body: DescuentoCruzadoIn) -> dict:
    return _run_or_422(evaluar_descuento_cruzado, body)
