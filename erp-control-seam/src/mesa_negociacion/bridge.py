"""Orquestador desacoplado de Mesa de Negociación y adaptador de snapshots de Kern y Costura."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace
from decimal import Decimal
from typing import Any

from erp_control_seam.crypto import canonical_hash

from .advisory import apply_costura_alerts_to_text, evaluate_out_of_margin_advisory
from .contracts import (
    AbsorptionEnvelopeInput,
    CosturaP2PFinding,
    ExternalCapacityRates,
    KraljicQuadrant,
    MesaAdvisoryPackage,
    assert_no_private_leak,
    format_costura_p2p_alerts,
)
from .framework import build_negotiation_framework, costura_levers_for_findings, costura_pillar_for_alerts

_HUMAN_T15_NOTICE = (
    "FRONTERA HUMANA T15: esta salida prepara marco teorico y costos fuera de margen en safe-staging; "
    "el comprador humano negocia con el proveedor y firma con HMAC antes de tocar el ERP."
)

COSTURA_P2P_CODES: tuple[str, ...] = (
    "P2P_4_SPLIT_ORDERS",
    "P2P_7_PRICE_OVER_AGREEMENT",
    "P2P_8_OFF_CONTRACT_PURCHASE",
    "P2P_9_APPROVAL_LATENCY",
)
_ALERT_TITLES: dict[str, str] = {
    "P2P_4_SPLIT_ORDERS": "compras partidas por debajo del umbral",
    "P2P_7_PRICE_OVER_AGREEMENT": "precios sobre convenio vigente",
    "P2P_8_OFF_CONTRACT_PURCHASE": "compras fuera de convenio activo",
    "P2P_9_APPROVAL_LATENCY": "latencia preventiva en cola de aprobacion",
}
_ACTION_HINTS: dict[str, str] = {
    "P2P_4_SPLIT_ORDERS": "Consolidar ordenes fragmentadas en orden marco bajo aprobacion de umbral.",
    "P2P_7_PRICE_OVER_AGREEMENT": "Alinear tarifa unitaria al acuerdo vigente o exigir nota de credito.",
    "P2P_8_OFF_CONTRACT_PURCHASE": "Redirigir compra a proveedor con convenio vigente o licitar.",
    "P2P_9_APPROVAL_LATENCY": (
        "Reducir SLA de aprobacion / pactar entregas programadas para evitar quiebre y sobrestock."
    ),
}


def prepare_mesa_advisory(
    inp: AbsorptionEnvelopeInput,
    rates: ExternalCapacityRates | None = None,
    *,
    forbidden_vault_markers: Iterable[str] = (),
    source_mode: str = "standalone",
) -> MesaAdvisoryPackage:
    """Genera el paquete completo (marco teórico + aviso fuera de margen) con Data Fencing."""
    framework = build_negotiation_framework(inp)
    advisory = evaluate_out_of_margin_advisory(inp, rates=rates)
    costura_findings = inp.costura_p2p_findings
    base_payload = {
        "sku": inp.sku,
        "framework": framework.to_dict(),
        "advisory": advisory.to_dict(),
        "human_boundary_t15": _HUMAN_T15_NOTICE,
        "source_mode": source_mode,
        "costura_findings": [item.to_dict() for item in costura_findings],
    }
    assert_no_private_leak(base_payload, forbidden_vault_markers)
    pkg_hash = canonical_hash(base_payload)
    return MesaAdvisoryPackage(
        sku=inp.sku,
        framework=framework,
        advisory=advisory,
        human_boundary_t15=_HUMAN_T15_NOTICE,
        sha256_package=pkg_hash,
        source_mode=source_mode,
        costura_findings=costura_findings,
    )


def _dec_or_none(val: object) -> Decimal | None:
    if val is None or val == "":
        return None
    return Decimal(str(val))


def _from_shock_report(report: Mapping[str, Any], shock_id: str) -> AbsorptionEnvelopeInput:
    shocks = report.get("shocks") or []
    match = next((s for s in shocks if s.get("shock_id") == shock_id), None)
    if match is None:
        raise KeyError(f"shock_id {shock_id!r} no encontrado en el snapshot de Kern")
    ev = dict(match.get("evidence") or [])
    violated = tuple(
        v["law_id"] for v in (match.get("laws") or []) if v.get("status") in {"VIOLATIONS", "NOT_EVALUABLE"}
    )
    runway_days = _dec_or_none(ev.get("runway_days_base"))
    lt_days = _dec_or_none(ev.get("lead_time_measured_days"))
    dock_b = _dec_or_none(ev.get("trunk_b"))
    cash_orig = int(ev["cash_cap_original_e6"]) if "cash_cap_original_e6" in ev else None
    cash_cut = int(ev["cash_cap_cut_e6"]) if "cash_cap_cut_e6" in ev else None
    return AbsorptionEnvelopeInput(
        sku=shock_id,
        kraljic_quadrant="leverage",
        qualified_alternates=2,
        buyer_incentive_scheme="ppv_only",
        negotiated_qty=1,
        baseline_qty=1,
        baseline_unit_price_e6=0,
        negotiated_unit_price_e6=0,
        runway_days=runway_days,
        measured_lead_time_p90_days=lt_days,
        dock_pressure_b=dock_b,
        weekly_cash_cap_e6=cash_cut if cash_cut is not None else cash_orig,
        kern_violated_laws=violated,
    )


def from_kern_trunk_demo_report(
    report: Mapping[str, Any],
    *,
    shock_id: str | None = None,
) -> AbsorptionEnvelopeInput:
    """Adapta un snapshot JSON de ``Kern`` sin importar ningún módulo Python de ``Kern``."""
    if shock_id is not None:
        return _from_shock_report(report, shock_id)

    pd = report.get("primary_dossier") or {}
    mesa = report.get("negotiation_mesa") or {}
    handoff_vs = (mesa.get("handoff_packet") or {}).get("visible_sheet") or {}
    vparams = handoff_vs.get("visible_buyer_params") or {}
    cachon = mesa.get("cachon_coordination") or {}

    skus = pd.get("sku_ids") or []
    sku = str(mesa.get("sku") or (skus[0] if skus else "SKU-KERN"))
    quadrant = str(vparams.get("kraljic_quadrant") or "leverage")
    alternates = int(vparams.get("qualified_alternates") or 2)
    demand_units = int(mesa.get("demand_units") or vparams.get("demand_units") or 0)
    best_unit_e6 = int(vparams.get("best_landed_per_unit_e6") or 0)
    violated = tuple(
        v["law_id"] for v in (pd.get("verdicts") or []) if v.get("status") in {"VIOLATIONS", "NOT_EVALUABLE"}
    )
    cachon_contracts = tuple(
        str(c.get("contract_type"))
        for c in (cachon.get("contracts") or [])
        if c.get("coordinates_channel")
    )
    return AbsorptionEnvelopeInput(
        sku=sku,
        kraljic_quadrant=quadrant,  # type: ignore[arg-type]
        qualified_alternates=alternates,
        negotiated_qty=demand_units,
        baseline_qty=demand_units,
        baseline_unit_price_e6=best_unit_e6,
        negotiated_unit_price_e6=best_unit_e6,
        runway_days=_dec_or_none(vparams.get("days_to_stockout")),
        measured_lead_time_p90_days=_dec_or_none(vparams.get("measured_lead_time_p90_days")),
        kern_violated_laws=violated,
        cachon_coordinating_contracts=cachon_contracts,
    )


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _latency_highlights(latency_report: Any, sku: str) -> tuple[str, ...]:
    if latency_report is None:
        return ()
    per_sku = _field(latency_report, "per_sku", ()) or ()
    matched = [item for item in per_sku if str(_field(item, "sku", "")) == sku]
    chosen = matched if matched else list(per_sku)
    out: list[str] = []
    for item in chosen[:3]:
        item_sku = str(_field(item, "sku", sku))
        currency = str(_field(item, "currency", ""))
        mean_days = str(_field(item, "mean_delay_days", "0"))
        delta_ss = int(_field(item, "delta_ss_minor", 0))
        total_cap = int(_field(item, "total_added_capital_minor", 0))
        out.append(
            f"{item_sku}: demora media {mean_days}d, delta_ss={delta_ss} {currency}, "
            f"capital_adicional={total_cap} {currency}"
        )
    return tuple(out)


def _extract_rows_data(raw: Any) -> tuple[str, int, tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    status = str(_field(raw, "status", "NOT_EVALUABLE"))
    raw_rows = _field(raw, "rows", None)
    if raw_rows is not None:
        reasons: list[str] = []
        refs: list[str] = []
        highlights: list[str] = []
        for entry in raw_rows:
            ref, reason, detail = str(entry[0]), str(entry[1]), str(entry[2])
            if reason not in reasons:
                reasons.append(reason)
            if ref not in refs:
                refs.append(ref)
            if len(highlights) < 5:
                highlights.append(f"{ref} [{reason}]: {detail}")
        return status, len(raw_rows), tuple(reasons), tuple(refs), tuple(highlights)

    flagged = _field(raw, "flagged", {}) or {}
    unreadable = int(_field(raw, "unreadable", 0) or 0)
    total = sum(int(v) for v in flagged.values()) + unreadable
    reasons_f = tuple(str(k) for k in flagged)
    return status, total, reasons_f, (), ()


def _build_costura_finding(code: str, raw: Any, extra_highlights: tuple[str, ...]) -> CosturaP2PFinding:
    status, count, reasons, refs, highlights = _extract_rows_data(raw)
    merged_highlights = tuple(dict.fromkeys([*highlights, *extra_highlights]))[:6]
    if status == "VIOLATIONS":
        title = _ALERT_TITLES.get(code, code.lower())
        hint = _ACTION_HINTS.get(code, "")
        refs_preview = ", ".join(refs[:4])
        ref_clause = f" ({refs_preview})" if refs_preview else ""
        extra_clause = f" [{'; '.join(extra_highlights)}]" if extra_highlights else ""
        alert_msg = f"ALERTA {code} ({title}): {count} hallazgo(s){ref_clause}.{extra_clause} {hint}".strip()
    else:
        reason = str(_field(raw, "reason", "") or "")
        alert_msg = ""
        if reason and not reasons:
            reasons = (reason,)
    return CosturaP2PFinding(
        code=code,
        status=status,
        finding_count=count,
        reasons=reasons,
        references=refs,
        highlights=merged_highlights,
        alert_message=alert_msg,
    )


def _merge_findings(
    existing: tuple[CosturaP2PFinding, ...], incoming: tuple[CosturaP2PFinding, ...]
) -> tuple[CosturaP2PFinding, ...]:
    by_code: dict[str, CosturaP2PFinding] = {item.code: item for item in existing}
    for item in incoming:
        by_code[item.code] = item
    ordered = [by_code[code] for code in COSTURA_P2P_CODES if code in by_code]
    extras = [item for code, item in sorted(by_code.items()) if code not in COSTURA_P2P_CODES]
    return tuple([*ordered, *extras])


def _parse_costura_p2p_findings(
    findings: Mapping[str, Any],
    *,
    sku: str,
    latency_report: Any = None,
) -> tuple[CosturaP2PFinding, ...]:
    assertions = findings.get("assertions") if isinstance(findings.get("assertions"), Mapping) else findings
    eff_latency = latency_report if latency_report is not None else findings.get("latency_report")
    lat_hints = _latency_highlights(eff_latency, sku)
    parsed: list[CosturaP2PFinding] = []
    for code in COSTURA_P2P_CODES:
        if code not in assertions:
            continue
        extra = lat_hints if code == "P2P_9_APPROVAL_LATENCY" else ()
        parsed.append(_build_costura_finding(code, assertions[code], extra))
    return tuple(parsed)


def from_costura_p2p_findings(
    findings: Mapping[str, Any],
    *,
    base_input: AbsorptionEnvelopeInput | None = None,
    sku: str = "SKU-COSTURA-L0",
    kraljic_quadrant: KraljicQuadrant = "leverage",
    qualified_alternates: int = 2,
    latency_report: Any = None,
    forbidden_vault_markers: Iterable[str] = (),
) -> AbsorptionEnvelopeInput:
    """Construye o enriquece ``AbsorptionEnvelopeInput`` desde hallazgos Nivel 0 de Costura."""
    target_sku = base_input.sku if base_input is not None else sku
    parsed = _parse_costura_p2p_findings(findings, sku=target_sku, latency_report=latency_report)
    assert_no_private_leak([item.to_dict() for item in parsed], forbidden_vault_markers)

    if base_input is not None:
        merged = _merge_findings(base_input.costura_p2p_findings, parsed)
        result = replace(base_input, costura_p2p_findings=merged)
    else:
        result = AbsorptionEnvelopeInput(
            sku=target_sku,
            kraljic_quadrant=kraljic_quadrant,
            qualified_alternates=qualified_alternates,
            buyer_incentive_scheme="ppv_only",
            negotiated_qty=1,
            baseline_qty=1,
            baseline_unit_price_e6=0,
            negotiated_unit_price_e6=0,
            costura_p2p_findings=parsed,
        )
    assert_no_private_leak(result, forbidden_vault_markers)
    return result


def _enrich_existing_package(
    pkg: MesaAdvisoryPackage,
    parsed: tuple[CosturaP2PFinding, ...],
    forbidden_vault_markers: Iterable[str],
) -> MesaAdvisoryPackage:
    merged = _merge_findings(pkg.costura_findings, parsed)
    alerts = format_costura_p2p_alerts(merged)

    new_levers = tuple(dict.fromkeys([*pkg.framework.meso_trade_levers, *costura_levers_for_findings(merged)]))
    base_pillars = tuple(p for p in pkg.framework.pillars if p.pillar_id != "COSTURA_P2P_NIVEL_0")
    p2p_pillar = costura_pillar_for_alerts(alerts)
    new_pillars = (*base_pillars, p2p_pillar) if p2p_pillar is not None else base_pillars
    new_framework = replace(
        pkg.framework,
        pillars=new_pillars,
        meso_trade_levers=new_levers,
        costura_p2p_alerts=alerts,
    )

    new_warning, new_action = apply_costura_alerts_to_text(
        pkg.advisory.emphatic_warning, pkg.advisory.recommended_action, alerts
    )
    new_advisory = replace(
        pkg.advisory,
        emphatic_warning=new_warning,
        recommended_action=new_action,
        costura_p2p_alerts=alerts,
    )

    base_payload = {
        "sku": pkg.sku,
        "framework": new_framework.to_dict(),
        "advisory": new_advisory.to_dict(),
        "human_boundary_t15": pkg.human_boundary_t15,
        "source_mode": "costura_p2p_bridge",
        "costura_findings": [item.to_dict() for item in merged],
    }
    assert_no_private_leak(base_payload, forbidden_vault_markers)
    return MesaAdvisoryPackage(
        sku=pkg.sku,
        framework=new_framework,
        advisory=new_advisory,
        human_boundary_t15=pkg.human_boundary_t15,
        sha256_package=canonical_hash(base_payload),
        source_mode="costura_p2p_bridge",
        costura_findings=merged,
    )


def enrich_with_costura_p2p_findings(
    target: AbsorptionEnvelopeInput | MesaAdvisoryPackage,
    findings: Mapping[str, Any],
    *,
    rates: ExternalCapacityRates | None = None,
    latency_report: Any = None,
    forbidden_vault_markers: Iterable[str] = (),
) -> MesaAdvisoryPackage:
    """Enriquece una entrada o paquete de Mesa con hallazgos Nivel 0 de Costura (P2P_4/7/8/9)."""
    if isinstance(target, AbsorptionEnvelopeInput):
        enriched_inp = from_costura_p2p_findings(
            findings,
            base_input=target,
            latency_report=latency_report,
            forbidden_vault_markers=forbidden_vault_markers,
        )
        return prepare_mesa_advisory(
            enriched_inp,
            rates=rates,
            forbidden_vault_markers=forbidden_vault_markers,
            source_mode="costura_p2p_bridge",
        )
    parsed = _parse_costura_p2p_findings(findings, sku=target.sku, latency_report=latency_report)
    assert_no_private_leak([item.to_dict() for item in parsed], forbidden_vault_markers)
    return _enrich_existing_package(target, parsed, forbidden_vault_markers)
