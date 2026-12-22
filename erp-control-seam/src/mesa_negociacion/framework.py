"""Motor determinista de marco teórico de negociación pre-mesa (0 LLM)."""

from __future__ import annotations

from collections.abc import Sequence

from .contracts import (
    AbsorptionEnvelopeInput,
    CosturaP2PFinding,
    FrameworkPillar,
    NegotiationFrameworkBrief,
    format_costura_p2p_alerts,
)

_HUMAN_T15_RULE = (
    "T15 irreductiblemente humano: este marco prepara la mesa, cuantifica límites y sugiere "
    "paquetes MESO; jamás dialoga con proveedores ni emite compromisos vinculantes sin firma HMAC."
)

_PROHIBITED_TACTICS: tuple[str, ...] = (
    "Prohibido enviar contraofertas o mensajes persuasivos autónomos al proveedor (regla T15).",
    (
        "Prohibido usar tácticas coercitivas o manipulación emocional hacia el proveedor "
        "(Voss/Cialdini: solo lectura defensiva)."
    ),
    "Prohibido exponer límites internos de bóveda privada o precios máximos de reserva.",
    "Prohibido celebrar acuerdos de precio o asignación entre competidores horizontales sin revisión legal.",
)


def _antitrust_brief(inp: AbsorptionEnvelopeInput) -> NegotiationFrameworkBrief:
    costura_alerts = format_costura_p2p_alerts(inp.costura_p2p_findings)
    pillars = (
        FrameworkPillar(
            pillar_id="ANTITRUST_HORIZONTAL_GATE",
            school_and_reference="Regulación de competencia (Sherman Act §1 / Art. 101 TFUE / DL 211)",
            rule_summary=(
                "Compuerta dura previa: suspende toda consolidación o acuerdo si participan competidores directos."
            ),
            actionable_guidance=(
                "Escalar de inmediato a asesoría legal antes de intercambiar datos de tarifas, precios o cuotas."
            ),
        ),
    )
    return NegotiationFrameworkBrief(
        sku=inp.sku,
        primary_framework="BLOQUEO_ANTITRUST_LEGAL",
        recommended_mechanism="ESCALADO_LEGAL_OBLIGATORIO",
        auction_allowed=False,
        auction_veto_reason="ANTITRUST_HORIZONTAL_GATE",
        antitrust_blocked=True,
        ppv_vs_tco_warning=None,
        pillars=pillars,
        meso_trade_levers=("Detener toda negociación horizontal hasta contar con dictamen legal por escrito.",),
        prohibited_tactics=_PROHIBITED_TACTICS,
        human_only_rule_t15=_HUMAN_T15_RULE,
        costura_p2p_alerts=costura_alerts,
    )


def _select_mechanism(
    inp: AbsorptionEnvelopeInput,
) -> tuple[str, str, bool, str | None, FrameworkPillar]:
    if inp.kraljic_quadrant in {"strategic", "bottleneck"} or inp.qualified_alternates < 2:
        reason = (
            f"VETO_AUCTION_ON_SPECIFIC_ASSETS (cuadrante={inp.kraljic_quadrant}, "
            f"alternos={inp.qualified_alternates} < 2)"
        )
        contracts_txt = (
            ", ".join(inp.cachon_coordinating_contracts)
            if inp.cachon_coordinating_contracts
            else "buyback, ingresos compartidos, flexibilidad de volumen o reembolso por ventas"
        )
        pillar = FrameworkPillar(
            pillar_id="HOLDUP_Y_CACHON",
            school_and_reference="Williamson (1985), Hart (1995) y Cachon (2003)",
            rule_summary=(
                "En activos específicos o baja competencia, la subasta inversa induce hold-up y merma de calidad."
            ),
            actionable_guidance=f"Negociar contrato relacional y coordinación de cadena ({contracts_txt}).",
        )
        return (
            "CONTRATO_RELACIONAL_Y_COORDINACION_CACHON",
            "ACUERDO_RELACIONAL_MULTI_ISSUE",
            False,
            reason,
            pillar,
        )

    if inp.qualified_alternates >= 3:
        pillar = FrameworkPillar(
            pillar_id="SUBASTA_TCO_MILGROM",
            school_and_reference="Milgrom (2004), Klemperer (2004) y guía Maersk de subastas",
            rule_summary=(
                "Con >= 3 alternos calificados en categorías leverage/no críticas procede competencia estructurada."
            ),
            actionable_guidance=(
                "Competir por TCO integral (flete, MOQ, DPO, variabilidad de entrega y desborde 3PL), "
                "nunca por precio unitario aislado; auditar ofertas anormalmente bajas (winner's curse)."
            ),
        )
        return (
            "SUBASTA_MULTI_ATRIBUTO_TCO_CON_CONTROLES",
            "LICITACION_TCO_MULTI_ATRIBUTO",
            True,
            None,
            pillar,
        )

    pillar = FrameworkPillar(
        pillar_id="NEGOCIACION_3D_MESO",
        school_and_reference="Lax & Sebenius (3-D Negotiation) y Malhotra & Bazerman (MESO)",
        rule_summary=(
            "Con exactamente 2 oferentes calificados, el valor está en rediseñar el paquete y desarrollar alterno."
        ),
        actionable_guidance=(
            "Presentar ofertas equivalentes simultáneas (MESO) combinando precio, entregas parciales (blanket PO) "
            "y plazo de pago DPO mientras se califica un tercer proveedor."
        ),
    )
    return (
        "NEGOCIACION_BILATERAL_3D_MESO_Y_DESARROLLO_ALTERNO",
        "PAQUETES_MESO_Y_ENTREGAS_ESCALONADAS",
        False,
        f"ALTERNOS_INSUFICIENTES_PARA_SUBASTA ({inp.qualified_alternates} < 3)",
        pillar,
    )


def _ppv_pillar_and_warning(inp: AbsorptionEnvelopeInput) -> tuple[FrameworkPillar, str | None]:
    warning: str | None = None
    if inp.buyer_incentive_scheme == "ppv_only":
        warning = (
            "ALERTA DE INCENTIVOS (Holmström-Milgrom): comprador evaluado solo por ahorro de precio unitario (PPV) "
            "tiende racionalmente a aceptar lotes por sobre la absorción interna destruyendo caja, espacio y merma."
        )
    pillar = FrameworkPillar(
        pillar_id="ALINEACION_INCENTIVOS_Y_CRITERIOS_OBJETIVOS",
        school_and_reference="Holmström & Milgrom (1991) + Fisher & Ury (Criterios objetivos)",
        rule_summary=(
            "Todo descuento nominal debe someterse al filtro de costo total (TCO) y límites físicos de absorción."
        ),
        actionable_guidance=(
            warning
            or (
                "Anclar la conversación en criterios objetivos verificables: m3 disponibles, vida útil, "
                "plazo real P90 y caja semanal."
            )
        ),
    )
    return pillar, warning


def _defense_pillar() -> FrameworkPillar:
    return FrameworkPillar(
        pillar_id="LECTURA_DEFENSIVA_ANTI_MANIPULACION",
        school_and_reference="Voss / Cialdini (solo lectura defensiva) + Protocolo Nivel 0",
        rule_summary="Detectar escasez fabricada, anclas iniciales infladas y falsos ultimátums en cotizaciones.",
        actionable_guidance=(
            "Exigir evidencia histórica de precios acordados y plazos reales de recepción antes de ceder volumen."
        ),
    )


def costura_levers_for_findings(findings: Sequence[CosturaP2PFinding]) -> tuple[str, ...]:
    """Palancas concretas derivadas de hallazgos P2P Nivel 0 activos en Costura."""
    violated = {item.code for item in findings if item.status == "VIOLATIONS"}
    levers: list[str] = []
    if "P2P_4_SPLIT_ORDERS" in violated:
        levers.append(
            "Consolidar compras partidas (P2P_4) en orden marco unica bajo aprobacion formal de umbral."
        )
    if violated & {"P2P_7_PRICE_OVER_AGREEMENT", "P2P_8_OFF_CONTRACT_PURCHASE"}:
        levers.append(
            "Exigir apego a tarifa pactada vigente / convenio activo (P2P_7/P2P_8) y nota de credito por desvio."
        )
    if "P2P_9_APPROVAL_LATENCY" in violated:
        levers.append(
            "Pactar entregas programadas o pre-aprobacion T1 para neutralizar latencia de cola (P2P_9)."
        )
    return tuple(levers)


def costura_pillar_for_alerts(alerts: Sequence[str]) -> FrameworkPillar | None:
    """Construye un pilar de evidencia Costura Nivel 0 cuando existen alertas P2P activas."""
    if not alerts:
        return None
    return FrameworkPillar(
        pillar_id="COSTURA_P2P_NIVEL_0",
        school_and_reference="Auditoria P2P Nivel 0 (Costura de Compras: P2P_4 / P2P_7 / P2P_8 / P2P_9)",
        rule_summary=(
            "La mesa no cierra precios ni lotes sin resolver compras partidas, desvios sobre convenio o latencias."
        ),
        actionable_guidance=" ".join(alerts),
    )


def _build_meso_levers(inp: AbsorptionEnvelopeInput) -> tuple[str, ...]:
    levers: list[str] = []
    laws = set(inp.kern_violated_laws)
    if "L3_ESPACIO_M3" in laws or "L4_ABSORCION_ENTROPIA" in laws:
        levers.append("Dividir el lote en entregas escalonadas (blanket PO) manteniendo el precio de volumen.")
    if "L6_CAJA_SEMANAL" in laws:
        levers.append("Canjear compromiso de volumen por extensión de plazo de pago (DPO) para proteger caja semanal.")
    if "L2_TIEMPO_COBERTURA" in laws:
        levers.append("Pactar despacho dividido: tramo 1 inmediato de cobertura y tramo 2 al plazo regular.")
    if inp.sku_eo_status in {"excess", "dead"}:
        levers.append("Frenar compra de volumen; negociar devolución, buyback o liquidación de sobrestock.")
    levers.extend(costura_levers_for_findings(inp.costura_p2p_findings))
    if not levers:
        levers.append("Intercambiar estabilidad de programa (blanket PO) por rebaja TCO sin exceder techo físico.")
    return tuple(levers)


def build_negotiation_framework(inp: AbsorptionEnvelopeInput) -> NegotiationFrameworkBrief:
    """Construye el marco teórico ejecutable para orientar la mesa humana de compras."""
    if inp.participants_include_horizontal_competitors:
        return _antitrust_brief(inp)

    primary, mech, auction_ok, veto_reason, core_pillar = _select_mechanism(inp)
    ppv_pillar, ppv_warning = _ppv_pillar_and_warning(inp)
    costura_alerts = format_costura_p2p_alerts(inp.costura_p2p_findings)
    costura_pillar = costura_pillar_for_alerts(costura_alerts)
    pillars: tuple[FrameworkPillar, ...] = (
        (core_pillar, ppv_pillar, _defense_pillar(), costura_pillar)
        if costura_pillar is not None
        else (core_pillar, ppv_pillar, _defense_pillar())
    )

    return NegotiationFrameworkBrief(
        sku=inp.sku,
        primary_framework=primary,
        recommended_mechanism=mech,
        auction_allowed=auction_ok,
        auction_veto_reason=veto_reason,
        antitrust_blocked=False,
        ppv_vs_tco_warning=ppv_warning,
        pillars=pillars,
        meso_trade_levers=_build_meso_levers(inp),
        prohibited_tactics=_PROHIBITED_TACTICS,
        human_only_rule_t15=_HUMAN_T15_RULE,
        costura_p2p_alerts=costura_alerts,
    )
