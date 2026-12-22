"""Grafo Dirigido Acíclico de Restricciones Operativas (`OperationalConstraintDAG`).

Ejecuta la propagación topológica obligatoria por tipo de `PerturbationIntent` (§3.4),
retorna siempre un `CoupledDecisionDossier` con las `7` leyes en orden canónico `ALL_LAWS`,
verifica conservación exacta (`conservation_delta_e6 == 0`), calcula la huella
determinista `sha256_inputs`, integra el ranking contrafactual PR-1 (`src.decision_paths`)
evaluando realmente cada camino alternativo a través de las 7 leyes (0 puntajes fabricados),
y construye un `nosilo_core.guided.GuidedOutcome` libre de callejones sin salida
(`verify_guided(outcome) == []`) respetando la frontera humana `T15-T19` / `TIER_IRREVERSIBLE`.

Puro, determinista, 0 LLM.
"""

from __future__ import annotations

import hashlib
import json
import math
from decimal import Decimal
from typing import Callable, Mapping

from nosilo_core.escalation import LEGAL, escalate
from nosilo_core.guided import (
    CONFIDENCE_FLOOR,
    OWNER_HUMAN,
    ExecutionOption,
    GuidedOutcome,
    HandoffPacket,
    Residual,
    as_executed,
    as_handoff,
    as_options,
    verify_guided,
)
from src.decision_options import Objective, Scenario
from src.decision_paths import OPERATOR_PREFIX, STATUS_QUO_PREFIX, rank_paths
from src.trunk.laws import (
    BYPASS_CRITICAL_LIMIT,
    _is_irreversible_intent,
    build_default_law_gates,
)
from src.trunk.types import (
    ALL_LAWS,
    CoupledDecisionDossier,
    IntentKind,
    LawId,
    LawVerdict,
    PerturbationIntent,
    e6_to_decimal,
)
from src.trunk.world_state import CanonicalWorldState

#: Órdenes topológicos exactos por `PerturbationIntent.kind` según especificación §3.4.
TOPOLOGICAL_ORDERS: dict[IntentKind, tuple[LawId, ...]] = {
    "negotiation": (
        "L1_MASA_FISICA",
        "L2_TIEMPO_COBERTURA",
        "L4_ABSORCION_ENTROPIA",
        "L3_ESPACIO_M3",
        "L5_COLAS_BYPASS",
        "L6_CAJA_SEMANAL",
        "L7_INCENTIVOS_AUTORIDAD",
    ),
    "replenishment": (
        "L1_MASA_FISICA",
        "L2_TIEMPO_COBERTURA",
        "L4_ABSORCION_ENTROPIA",
        "L3_ESPACIO_M3",
        "L5_COLAS_BYPASS",
        "L6_CAJA_SEMANAL",
        "L7_INCENTIVOS_AUTORIDAD",
    ),
    "promo_markdown": (
        "L1_MASA_FISICA",
        "L2_TIEMPO_COBERTURA",
        "L4_ABSORCION_ENTROPIA",
        "L3_ESPACIO_M3",
        "L5_COLAS_BYPASS",
        "L6_CAJA_SEMANAL",
        "L7_INCENTIVOS_AUTORIDAD",
    ),
    "lead_time_shock": (
        "L1_MASA_FISICA",
        "L2_TIEMPO_COBERTURA",
        "L3_ESPACIO_M3",
        "L4_ABSORCION_ENTROPIA",
        "L5_COLAS_BYPASS",
        "L6_CAJA_SEMANAL",
        "L7_INCENTIVOS_AUTORIDAD",
    ),
    "cash_cut": (
        "L6_CAJA_SEMANAL",
        "L1_MASA_FISICA",
        "L2_TIEMPO_COBERTURA",
        "L4_ABSORCION_ENTROPIA",
        "L3_ESPACIO_M3",
        "L5_COLAS_BYPASS",
        "L7_INCENTIVOS_AUTORIDAD",
    ),
    "freight_consolidation": (
        "L5_COLAS_BYPASS",
        "L3_ESPACIO_M3",
        "L4_ABSORCION_ENTROPIA",
        "L6_CAJA_SEMANAL",
        "L1_MASA_FISICA",
        "L2_TIEMPO_COBERTURA",
        "L7_INCENTIVOS_AUTORIDAD",
    ),
}


def _canonical_delta(delta: Mapping[str, Decimal | int | str]) -> dict[str, object]:
    out: dict[str, object] = {}
    for k in sorted(delta):
        v = delta[k]
        if isinstance(v, Decimal):
            out[k] = f"Decimal:{v.normalize()}"
        else:
            out[k] = v
    return out


def compute_inputs_sha256(state: CanonicalWorldState, intent: PerturbationIntent) -> str:
    """Calcula huella SHA-256 determinista sobre el estado canónico y la perturbación."""
    payload = {
        "state_fingerprint": state.canonical_fingerprint(),
        "intent": {
            "kind": intent.kind,
            "sku_ids": list(intent.sku_ids),
            "proposed_delta": _canonical_delta(intent.proposed_delta),
            "operator_proposal_id": intent.operator_proposal_id,
            "requires_irreversible_commit": bool(intent.requires_irreversible_commit),
            "has_approval": intent.approval is not None,
        },
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _metrics_from_evaluation(
    verdicts_by_law: Mapping[LawId, LawVerdict],
    law_context: Mapping[str, object],
) -> tuple[dict[str, float] | None, str]:
    """Extrae métricas medidas reales de una evaluación de las 7 leyes (None si hay brecha sin medir)."""
    n_violations = sum(1 for v in verdicts_by_law.values() if v.status == "VIOLATIONS")
    n_unevaluable = sum(1 for v in verdicts_by_law.values() if v.status == "NOT_EVALUABLE")
    if n_unevaluable > 0:
        return None, f"{n_unevaluable} ley(es) en NOT_EVALUABLE"

    l2_info = law_context.get("L2_TIEMPO_COBERTURA")
    l3_info = law_context.get("L3_ESPACIO_M3")
    l4_info = law_context.get("L4_ABSORCION_ENTROPIA")
    l5_info = law_context.get("L5_COLAS_BYPASS")
    l6_info = law_context.get("L6_CAJA_SEMANAL")

    penalty_usd = 0.0
    if verdicts_by_law["L2_TIEMPO_COBERTURA"].status == "VIOLATIONS":
        if not isinstance(l2_info, dict) or l2_info.get("margin_at_risk_e6") is None:
            return None, "margen en riesgo L2 no medido (falta list_price_e6 o unit_cost_e6)"
        penalty_usd += float(e6_to_decimal(int(l2_info["margin_at_risk_e6"])))
    if verdicts_by_law["L3_ESPACIO_M3"].status == "VIOLATIONS":
        if isinstance(l3_info, dict) and l3_info.get("overflow_3pl_fee_e6") is not None:
            penalty_usd += float(e6_to_decimal(int(l3_info["overflow_3pl_fee_e6"])))
    if verdicts_by_law["L4_ABSORCION_ENTROPIA"].status == "VIOLATIONS":
        if isinstance(l4_info, dict) and l4_info.get("spoilage_violations"):
            if l4_info.get("forced_moq_penalty_e6") is None:
                return None, "penalización por merma L4 no medida (falta unit_cost_e6)"
            penalty_usd += float(e6_to_decimal(int(l4_info["forced_moq_penalty_e6"])))
    if verdicts_by_law["L5_COLAS_BYPASS"].status == "VIOLATIONS":
        if isinstance(l5_info, dict) and l5_info.get("demurrage_cost_e6") is not None:
            penalty_usd += float(e6_to_decimal(int(l5_info["demurrage_cost_e6"])))
        if isinstance(l5_info, dict) and l5_info.get("port_demurrage_e6") is not None:
            penalty_usd += float(e6_to_decimal(int(l5_info["port_demurrage_e6"])))

    new_outflow_usd = (
        float(e6_to_decimal(int(l6_info["total_new_outflow_e6"])))
        if isinstance(l6_info, dict) and l6_info.get("total_new_outflow_e6") is not None
        else 0.0
    )
    metrics = {
        "violaciones_leyes": float(n_violations),
        "penalizacion_fisica_usd": penalty_usd,
        "caja_comprometida_usd": new_outflow_usd,
    }
    tradeoffs = (
        f"{n_violations} ley(es) violada(s); exposición física medida ${penalty_usd:,.2f}; "
        f"caja nueva ${new_outflow_usd:,.2f}"
    )
    return metrics, tradeoffs


def _compute_recommended_splits(
    verdicts_by_law: Mapping[LawId, LawVerdict],
    law_context: Mapping[str, object],
) -> int:
    """Deriva el número mínimo entero de entregas escalonadas desde los ratios físicos medidos."""
    splits = 2
    l3 = law_context.get("L3_ESPACIO_M3")
    if isinstance(l3, dict) and verdicts_by_law["L3_ESPACIO_M3"].status == "VIOLATIONS":
        added = l3.get("added_volume_m3")
        avail = l3.get("available_volume_m3")
        proj = l3.get("projected_volume_m3")
        if isinstance(added, Decimal) and isinstance(avail, Decimal) and isinstance(proj, Decimal):
            used = proj - added
            free = avail - used
            if free > Decimal("0") and added > Decimal("0"):
                splits = max(splits, int(math.ceil(float(added / free))))

    l5 = law_context.get("L5_COLAS_BYPASS")
    if isinstance(l5, dict) and verdicts_by_law["L5_COLAS_BYPASS"].status == "VIOLATIONS":
        b_val = l5.get("bypass_pressure_b")
        if isinstance(b_val, Decimal) and b_val >= BYPASS_CRITICAL_LIMIT:
            splits = max(splits, int(math.ceil(float(b_val / Decimal("0.75")))))

    return min(splits, 8)


def _build_pr1_paths(
    state: CanonicalWorldState,
    intent: PerturbationIntent,
    verdicts_by_law: Mapping[LawId, LawVerdict],
    law_context: Mapping[str, object],
    run_laws: Callable[[CanonicalWorldState, PerturbationIntent], tuple[dict[LawId, LawVerdict], dict[str, object]]],
) -> tuple[ExecutionOption, ...]:
    """Construye y rankea caminos PR-1 (`operator:` vs. motor re-evaluado vs. `status_quo:`).

    Regla cero-fabricación: todo camino en `measured` DEBE haber pasado por las 7 leyes
    reales; cualquier camino con insumos faltantes o sin valoración pasa a `unmeasured`
    (`score=0.0`, `recommended=False`).
    """
    measured: list[Scenario] = []
    unmeasured: list[Scenario] = []

    def _add_evaluated(label: str, summary: str, action: str, vmap: Mapping[LawId, LawVerdict], lctx: Mapping[str, object]) -> None:
        metrics, note = _metrics_from_evaluation(vmap, lctx)
        if metrics is not None:
            measured.append(Scenario(label, summary, metrics, action=action, tradeoffs=note))
        else:
            unmeasured.append(
                Scenario(
                    label,
                    f"No medido: {note}.",
                    {},
                    action=action,
                    tradeoffs=f"No puntuado ({note}); prohibido imputar $0.0000.",
                )
            )

    # 1. Camino del operador (evaluado directamente en esta corrida).
    op_label = (
        f"Propuesta operador ({intent.operator_proposal_id})"
        if intent.operator_proposal_id
        else f"Propuesta operador ({intent.kind})"
    )
    _add_evaluated(
        op_label,
        "Propuesta tal cual ingresó al Tronco Operativo Canónico.",
        OPERATOR_PREFIX + f"{intent.kind}:proposed",
        verdicts_by_law,
        law_context,
    )

    # 2. Caminos contrafactuales del motor (re-evaluados realmente por el DAG; nunca ceros fijos).
    candidate_intents: list[tuple[str, str, str, PerturbationIntent | None]] = []

    if intent.kind in ("negotiation", "replenishment") and (
        verdicts_by_law["L3_ESPACIO_M3"].status == "VIOLATIONS"
        or verdicts_by_law["L4_ABSORCION_ENTROPIA"].status == "VIOLATIONS"
        or verdicts_by_law["L6_CAJA_SEMANAL"].status == "VIOLATIONS"
        or verdicts_by_law["L2_TIEMPO_COBERTURA"].status == "VIOLATIONS"
    ):
        splits = _compute_recommended_splits(verdicts_by_law, law_context)
        alt_delta = dict(intent.proposed_delta)
        alt_delta["delivery_splits"] = splits
        alt_delta.pop("moq_qty", None)
        alt_delta.pop("risk_tier", None)
        alt_intent = PerturbationIntent(
            kind="replenishment",
            sku_ids=intent.sku_ids,
            proposed_delta=alt_delta,
        )
        candidate_intents.append(
            (
                f"Entrega escalonada / Blanket PO ({splits} olas)",
                "Contrafactual re-evaluado por las 7 leyes dividiendo el lote en olas.",
                "trunk:staggered_blanket_po",
                alt_intent,
            )
        )

    if intent.kind == "promo_markdown" and verdicts_by_law["L2_TIEMPO_COBERTURA"].status == "VIOLATIONS":
        l2_info = law_context.get("L2_TIEMPO_COBERTURA")
        delay_d = (
            l2_info.get("min_viable_delay_days", Decimal("0"))
            if isinstance(l2_info, dict)
            else Decimal("0")
        )
        alt_delta = dict(intent.proposed_delta)
        alt_delta["promo_lift_pct"] = Decimal("0")
        alt_delta["demand_lift_pct"] = Decimal("0")
        alt_delta.pop("promo_demand_multiplier", None)
        alt_delta.pop("risk_tier", None)
        alt_intent = PerturbationIntent(
            kind="promo_markdown",
            sku_ids=intent.sku_ids,
            proposed_delta=alt_delta,
        )
        candidate_intents.append(
            (
                f"Postergar campaña {delay_d:.0f} días (fecha mínima viable)",
                "Contrafactual re-evaluado sin lift prematuro hasta cubrir lead_time_p90 medido.",
                "trunk:delay_promo_to_viable_date",
                alt_intent,
            )
        )

    if intent.kind == "freight_consolidation" and verdicts_by_law["L5_COLAS_BYPASS"].status == "VIOLATIONS":
        splits = _compute_recommended_splits(verdicts_by_law, law_context)
        alt_delta = dict(intent.proposed_delta)
        alt_delta["delivery_splits"] = splits
        alt_delta.pop("risk_tier", None)
        alt_intent = PerturbationIntent(
            kind="freight_consolidation",
            sku_ids=intent.sku_ids,
            proposed_delta=alt_delta,
        )
        candidate_intents.append(
            (
                f"Desconsolidar llegadas en {splits} ventanas (B < 0.80)",
                "Contrafactual re-evaluado repartiendo arribos para mantener muelle subcrítico.",
                "trunk:split_dock_waves",
                alt_intent,
            )
        )

    if intent.kind == "cash_cut" and verdicts_by_law["L6_CAJA_SEMANAL"].status == "VIOLATIONS":
        # Re-evaluar mitigación vía extensión DPO (+15d) si hay compra nueva; si el corte afecta solo
        # compromisos ya existentes, reportarlo como camino no medido (requiere renegociación humana).
        alt_delta = dict(intent.proposed_delta)
        alt_delta["dpo_delta_days"] = 15
        alt_delta.pop("risk_tier", None)
        alt_intent = PerturbationIntent(
            kind="cash_cut",
            sku_ids=intent.sku_ids,
            proposed_delta=alt_delta,
        )
        candidate_intents.append(
            (
                "Diferir por cost_at_risk + liquidar E&O + extender DPO (+15d)",
                "Contrafactual re-evaluado por las 7 leyes bajo extensión DPO y priorización de buffers.",
                "trunk:priority_deferral_and_dpo",
                alt_intent,
            )
        )

    if verdicts_by_law["L1_MASA_FISICA"].status == "VIOLATIONS":
        # El conteo ciego físico aún no ocurrió: no puede puntuarse como 0 violaciones fabricadas.
        candidate_intents.append(
            (
                "Conteo ciego selectivo previo (conciliar S4)",
                "Acción física previa requerida antes de puntuar compra o BATNA.",
                "trunk:blind_cycle_count_before_commit",
                None,
            )
        )

    for label, summary, action, alt_intent in candidate_intents:
        if alt_intent is None:
            unmeasured.append(
                Scenario(
                    label,
                    f"No medido hasta ejecutar acción física: {summary}",
                    {},
                    action=action,
                    tradeoffs="Requiere medición física real antes de recibir puntaje PR-1.",
                )
            )
        else:
            alt_vmap, alt_lctx = run_laws(state, alt_intent)
            _add_evaluated(label, summary, action, alt_vmap, alt_lctx)

    # 3. Camino status_quo (inacción: re-evaluado realmente con deltas en cero).
    sq_intent = PerturbationIntent(
        kind="replenishment",
        sku_ids=intent.sku_ids,
        proposed_delta={},
    )
    sq_vmap, sq_lctx = run_laws(state, sq_intent)
    _add_evaluated(
        "No hacer nada (status quo)",
        "Contrafactual de inacción re-evaluado sobre el estado real por las 7 leyes.",
        STATUS_QUO_PREFIX + f"{intent.kind}:hold",
        sq_vmap,
        sq_lctx,
    )

    objectives = [
        Objective("violaciones_leyes", weight=3.0),
        Objective("penalizacion_fisica_usd", weight=2.0),
        Objective("caja_comprometida_usd", weight=1.0),
    ]
    if not measured:
        # Regla dura PR-1: si ningún camino tiene costo medido, todos salen score=0.0, recommended=False.
        return tuple(
            ExecutionOption(
                label=s.label,
                summary=s.summary,
                score=0.0,
                recommended=False,
                action=s.action,
                tradeoffs=s.tradeoffs,
            )
            for s in unmeasured
        )
    return tuple(rank_paths(measured, objectives, unmeasured))


def _comex_broker_handoff_outcome(
    intent: PerturbationIntent,
    violations: list[LawVerdict],
    confidence: float,
    residuals: list[Residual],
    law_context: Mapping[str, object],
) -> GuidedOutcome | None:
    l6_info = law_context.get("L6_CAJA_SEMANAL")
    if not isinstance(l6_info, dict):
        return None
    handoff = l6_info.get("comex_broker_handoff")
    if handoff is None or not getattr(handoff, "required", False):
        return None
    steps = [
        f"Remitir carpeta Comex a Agente de Aduanas (régimen {handoff.regime}).",
        "Confirmar clasificación arancelaria (HS/SACH), vistos buenos SAG/ISP/Seremi y declaración DIN oficial.",
    ]
    packet = HandoffPacket(
        title=f"Handoff Agente de Aduanas ({handoff.regime})",
        steps=steps,
        artifact=f"regime={handoff.regime}; missing_hs={','.join(handoff.missing_hs_skus)}; conflicts={len(handoff.unresolved_doc_conflicts)}",
        data={
            "regime": handoff.regime,
            "reasons": list(handoff.reasons),
            "missing_hs_skus": list(handoff.missing_hs_skus),
            "restricted_skus": list(handoff.restricted_skus),
            "n_doc_conflicts": len(handoff.unresolved_doc_conflicts),
            "violated_laws": [v.law_id for v in violations],
        },
        risk_if_skipped="Declaración DIN sin agente licenciado, multa aduanera o retención sanitaria/portuaria.",
    )
    return as_handoff(
        summary=(
            f"Handoff obligatorio a Agente de Aduanas ({handoff.regime}) en '{intent.kind}': "
            + ("; ".join(handoff.reasons) or "revisión documental/arancelaria")
        ),
        packets=[packet],
        confidence=confidence,
        residuals=residuals,
    )


def _build_guided_outcome(
    intent: PerturbationIntent,
    verdicts: tuple[LawVerdict, ...],
    pr1_paths: tuple[ExecutionOption, ...],
    law_context: Mapping[str, object],
) -> GuidedOutcome:
    """Construye un `GuidedOutcome` que pasa `verify_guided` con 0 issues y respeta T15-T19."""
    violations = [v for v in verdicts if v.status == "VIOLATIONS"]
    unevaluable = [v for v in verdicts if v.status == "NOT_EVALUABLE"]

    residuals: list[Residual] = [
        Residual(
            description=f"{v.law_id} [{v.status}]: {v.detail or ', '.join(v.missing_columns)}",
            owner=OWNER_HUMAN,
            risk_if_skipped=v.risk_if_skipped,
        )
        for v in verdicts
        if v.status != "PASSED"
    ]

    confidence = max(CONFIDENCE_FLOOR, round(1.0 - 0.12 * len(unevaluable), 4))

    l7_info = law_context.get("L7_INCENTIVOS_AUTORIDAD")
    antitrust = bool(l7_info.get("antitrust_escalation")) if isinstance(l7_info, dict) else False
    is_irreversible = (
        bool(l7_info.get("is_irreversible"))
        if isinstance(l7_info, dict)
        else _is_irreversible_intent(intent)
    )
    hmac_authorized = (
        bool(l7_info.get("irreversible_authorized")) if isinstance(l7_info, dict) else False
    )
    hmac_reason = (
        str(l7_info.get("hmac_reason", "requiere firma HMAC vigente <= 120s"))
        if isinstance(l7_info, dict)
        else "requiere firma HMAC vigente <= 120s"
    )

    if antitrust:
        outcome = escalate(
            summary=f"Escalamiento LEGAL obligatorio para {intent.kind}: participación de competidores horizontales.",
            trigger=LEGAL,
            reason="ANTITRUST_HORIZONTAL_GATE activado (Sherman Act §1 / Art. 101 TFUE / DL 211).",
            recommendation="Detener cooperación horizontal y remitir a asesoría legal antes de cualquier intercambio.",
            options=list(pr1_paths),
            sla="before any action",
            confidence=confidence,
        )
        return GuidedOutcome(
            status=outcome.status,
            summary=outcome.summary,
            confidence=outcome.confidence,
            options=outcome.options,
            handoffs=outcome.handoffs,
            escalation=outcome.escalation,
            residuals=residuals,
        )

    if is_irreversible:
        if hmac_authorized and not violations and not unevaluable:
            return as_executed(
                summary=f"Intención irreversible '{intent.kind}' validada por las 7 leyes con Approval HMAC vigente.",
                confidence=confidence,
                residuals=residuals,
            )
        if not hmac_authorized:
            residuals.append(
                Residual(
                    description="Aprobación humana explícita HMAC (TTL <= 120s) requerida para compromiso irreversible (T15-T19).",
                    owner=OWNER_HUMAN,
                    risk_if_skipped="Compromiso vinculante sin autorización humana ni trazabilidad de firma.",
                )
            )
        steps = [
            f"Revisar los 7 veredictos acoplados ({len(violations)} violación(es), {len(unevaluable)} no evaluable(s)).",
            "Comparar propuesta del operador contra caminos acoplados PR-1.",
            f"Emitir firma humana HMAC vigente (<= 120s) si se autoriza compromiso ({hmac_reason}).",
        ]
        packet = HandoffPacket(
            title=f"Compuerta humana T15-T19 ({intent.kind})",
            steps=steps,
            artifact=f"intent={intent.kind}; skus={','.join(intent.sku_ids)}; violations={len(violations)}; unevaluable={len(unevaluable)}",
            data={
                "violated_laws": [v.law_id for v in violations],
                "unevaluable_laws": [v.law_id for v in unevaluable],
                "hmac_authorized": hmac_authorized,
            },
            deadline="TTL HMAC <= 120s",
            risk_if_skipped="Compromiso irreversible ejecutado sin revisión humana ni cierre de las 7 leyes.",
        )
        return as_handoff(
            summary=(
                f"Handoff humano obligatorio para '{intent.kind}': "
                f"{len(violations)} violación(es), {len(unevaluable)} no evaluable(s), "
                f"autorización HMAC={'OK' if hmac_authorized else 'PENDIENTE'}."
            ),
            packets=[packet],
            confidence=confidence,
            residuals=residuals,
        )

    if unevaluable:
        missing_all = sorted({c for v in unevaluable for c in v.missing_columns})
        packet = HandoffPacket(
            title=f"Completar insumos Nivel 0 ({intent.kind})",
            steps=[
                f"Suministrar columnas faltantes: {', '.join(missing_all)}.",
                "Re-ejecutar OperationalConstraintDAG para promover leyes NOT_EVALUABLE a veredicto medido.",
            ],
            artifact=f"missing_columns={','.join(missing_all)}",
            data={"unevaluable_laws": [v.law_id for v in unevaluable], "missing_columns": missing_all},
            risk_if_skipped="Decidir a ciegas sobre leyes sin dato medido.",
        )
        return as_handoff(
            summary=(
                f"Degradación honesta Nivel 0 en '{intent.kind}': "
                f"{len(unevaluable)} ley(es) en NOT_EVALUABLE, {len(violations)} violación(es)."
            ),
            packets=[packet],
            confidence=confidence,
            residuals=residuals,
        )

    if not pr1_paths or not any(o.recommended for o in pr1_paths):
        packet = HandoffPacket(
            title=f"Completar valoración financiera/física ({intent.kind})",
            steps=[
                "Suministrar los insumos faltantes (ej. list_price_e6 o unit_cost_e6) para puntuar caminos PR-1.",
                "Re-ejecutar OperationalConstraintDAG sin opciones recomendadas a ciegas.",
            ],
            artifact=f"intent={intent.kind}; violations={len(violations)}; unmeasured_pr1=true",
            data={"violated_laws": [v.law_id for v in violations]},
            risk_if_skipped="Recomendar un camino con costos no medidos imputados como $0.0000.",
        )
        return as_handoff(
            summary=(
                f"Handoff en '{intent.kind}': {len(violations)} violación(es) y ningún camino PR-1 "
                "totalmente medido (prohibido auto-recomendar score=0.0)."
            ),
            packets=[packet],
            confidence=confidence,
            residuals=residuals,
        )

    broker_outcome = _comex_broker_handoff_outcome(intent, violations, confidence, residuals, law_context)
    if broker_outcome is not None:
        return broker_outcome

    if violations:
        return as_options(
            summary=(
                f"Tronco Canónico detectó {len(violations)} violación(es) en '{intent.kind}': "
                + ", ".join(v.law_id for v in violations)
            ),
            options=list(pr1_paths),
            confidence=confidence,
            residuals=residuals,
        )

    return as_options(
        summary=f"Las 7 Leyes de Conservación aprobaron '{intent.kind}'; se presentan caminos PR-1.",
        options=list(pr1_paths),
        confidence=confidence,
        residuals=residuals,
    )


class OperationalConstraintDAG:
    """Propagador determinista topológico de las 7 Leyes de Conservación Operativa."""

    def __init__(self, gates: Mapping[LawId, object] | None = None) -> None:
        resolved = dict(build_default_law_gates()) if gates is None else dict(gates)
        if tuple(resolved.keys()) != ALL_LAWS and set(resolved.keys()) != set(ALL_LAWS):
            raise ValueError(f"OperationalConstraintDAG exige exactamente las 7 leyes ALL_LAWS={ALL_LAWS}")
        self._gates: dict[LawId, object] = {law: resolved[law] for law in ALL_LAWS}

    def order_for(self, kind: IntentKind) -> tuple[LawId, ...]:
        """Devuelve el orden topológico exacto para el tipo de perturbación."""
        return TOPOLOGICAL_ORDERS[kind]

    def _run_laws(
        self,
        state: CanonicalWorldState,
        intent: PerturbationIntent,
        *,
        now: float | None = None,
    ) -> tuple[dict[LawId, LawVerdict], dict[str, object]]:
        order = self.order_for(intent.kind)
        law_context: dict[str, object] = {}
        verdicts_by_law: dict[LawId, LawVerdict] = {}

        for law_id in order:
            gate = self._gates[law_id]
            if law_id == "L7_INCENTIVOS_AUTORIDAD":
                verdict = gate.evaluate(state, intent, context=law_context, now=now)
            else:
                verdict = gate.evaluate(state, intent, context=law_context)
            if verdict.law_id != law_id:
                raise ValueError(
                    f"gate registrado bajo {law_id} devolvió veredicto para {verdict.law_id}"
                )
            verdicts_by_law[law_id] = verdict

        return verdicts_by_law, law_context

    def evaluate_intent(
        self,
        state: CanonicalWorldState,
        intent: PerturbationIntent,
        *,
        now: float | None = None,
    ) -> CoupledDecisionDossier:
        """Evalúa todas las 7 Leyes en orden topológico y retorna `CoupledDecisionDossier`."""
        order = self.order_for(intent.kind)
        verdicts_by_law, law_context = self._run_laws(state, intent, now=now)
        canonical_verdicts = tuple(verdicts_by_law[law_id] for law_id in ALL_LAWS)

        # Conservación exacta en micro-unidades enteras: abs() evita cancelación de errores opuestos.
        vol_delta_e6 = 0
        cash_delta_e6 = 0
        mass_delta_e6 = 0
        pallet_delta = 0
        proration_delta_e6 = 0
        l3_info = law_context.get("L3_ESPACIO_M3")
        if isinstance(l3_info, dict):
            vol_delta_e6 = int(l3_info.get("volume_conservation_delta_e6", 0))
            mass_delta_e6 = int(l3_info.get("mass_conservation_delta_e6", 0))
            pallet_delta = int(l3_info.get("pallet_conservation_delta", 0))
        l6_info = law_context.get("L6_CAJA_SEMANAL")
        if isinstance(l6_info, dict):
            cash_delta_e6 = int(l6_info.get("cash_conservation_delta_e6", 0))
            proration_delta_e6 = int(l6_info.get("proration_conservation_delta_e6", 0))
        conservation_delta_e6 = (
            abs(vol_delta_e6)
            + abs(cash_delta_e6)
            + abs(mass_delta_e6)
            + abs(pallet_delta)
            + abs(proration_delta_e6)
        )

        pr1_paths = _build_pr1_paths(
            state,
            intent,
            verdicts_by_law,
            law_context,
            lambda s, i: self._run_laws(s, i, now=now),
        )
        guided_outcome = _build_guided_outcome(intent, canonical_verdicts, pr1_paths, law_context)
        issues = verify_guided(guided_outcome)
        if issues:
            raise RuntimeError(f"GuidedOutcome inválido en OperationalConstraintDAG: {issues}")

        sha256_inputs = compute_inputs_sha256(state, intent)

        return CoupledDecisionDossier(
            intent=intent,
            verdicts=canonical_verdicts,
            conservation_delta_e6=conservation_delta_e6,
            pr1_paths=pr1_paths,
            guided_outcome=guided_outcome,
            sha256_inputs=sha256_inputs,
            evaluation_order=order,
            law_context=law_context,
        )


def evaluate_intent(
    state: CanonicalWorldState,
    intent: PerturbationIntent,
    *,
    now: float | None = None,
) -> CoupledDecisionDossier:
    """Punto de entrada determinista del Tronco Operativo Canónico."""
    return OperationalConstraintDAG().evaluate_intent(state, intent, now=now)
