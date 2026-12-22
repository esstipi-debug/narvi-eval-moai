"""Trabajo de Auditoría Forense Física Nivel 0 (`jobs/physical_audit_job.py`, 0 LLM).

Orquesta ``jobs.physical_intake`` -> ``src.physical`` -> ``src.trunk.OperationalConstraintDAG``
emitiendo diagnósticos deterministas, conservación exacta ``|Δ| == 0``, degradación honesta a
``NOT_EVALUABLE``, entregables CSV/Markdown/JSON y derivación explícita a Agente de Aduanas.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Literal

from jobs.physical_intake import (
    ComexIntakeResult,
    IntakeRowIssue,
    Level0PhysicalBundle,
    PackagingFaultRecord,
    PackagingIntakeResult,
    StorageZoneIntakeResult,
    TableHygieneSummary,
    TransportIntakeResult,
    build_world_state_from_level0,
    discover_level0_bundle,
    parse_comex_shipment_rows,
    parse_packaging_rows,
    parse_storage_zone_rows,
    parse_transport_rows,
)
from src.deliverable import DataSource, Deliverable, Finding, Kpi
from src.export import write_summary_csv
from src.logistics.temperature import normalize_thermal_class
from src.physical import (
    EquipmentLoadEvaluation,
    HoldStatus,
    ImportShipmentValuation,
    PackagingProjection,
    PackagingSpec,
    SkuZoneDemand,
    ZoneCapacityEvaluation,
    evaluate_equipment_load,
    evaluate_zone_capacity,
    project_units,
    rate_with_deficit_weight,
    valuate_shipment,
)
from src.physical.units import e6_to_decimal, to_decimal
from src.trunk.dag import OperationalConstraintDAG
from src.trunk.types import ALL_LAWS, CoupledDecisionDossier, PerturbationIntent

_ZERO = Decimal("0")
_REPO_ROOT = Path(__file__).resolve().parents[1]
_FORBIDDEN_WRITE_DIRS = ("src", "jobs", "webapp", "config", "documentation")
DomainEvalStatus = Literal["EVALUATED", "PARTIAL", "NOT_EVALUABLE"]

_RISK_BY_DOMAIN: dict[str, str] = {
    "packaging": "Volumen líquido subestimado por falta de empaque discreto, cajas rotas y honeycombing FEFO oculto.",
    "storage_zones": "Mezcla prohibida HazMat/alimentos, sobrecarga de rack o desborde 3PL sin tarifa por zona.",
    "transport": "Multas viales D.S. 158 (precipicio mar-carretera), rechazo de puerta de contenedor y cotización sin peso volumétrico.",
    "comex": "Liquidación errónea de CIF/Ad Valorem, IVA Aduanero mezclado al costo o estadía portuaria vencida sobre LFD.",
    "trunk": "Decisiones aisladas sin acoplar las 7 leyes de conservación ni caja semanal.",
}


@dataclass(frozen=True)
class PhysicalAuditReport:
    """Reporte completo e inmutable de la Auditoría Forense Física Nivel 0."""

    source_files: tuple[str, ...]
    hygiene: tuple[TableHygieneSummary, ...]
    domain_statuses: dict[str, DomainEvalStatus]
    missing_by_domain: dict[str, tuple[str, ...]]
    risk_if_skipped_by_domain: dict[str, str]
    packaging_specs: dict[str, PackagingSpec]
    packaging_faults: tuple[PackagingFaultRecord, ...]
    packaging_projections: dict[str, PackagingProjection]
    zone_evaluation: ZoneCapacityEvaluation | None
    transport_evaluations: dict[str, EquipmentLoadEvaluation]
    transport_freight_quotes_e6: dict[str, tuple[int, Decimal, int]]
    comex_valuations: tuple[ImportShipmentValuation, ...]
    row_issues: tuple[IntakeRowIssue, ...]
    trunk_dossier: CoupledDecisionDossier | None
    conservation_delta_e6: int
    sha256_report: str
    summary: str


def prepare(
    data_path: str | Path,
    params: Mapping[str, object] | None = None,
) -> Level0PhysicalBundle:
    """Descubre y limpia planillas Nivel 0 desde archivo CSV/XLSX o carpeta."""
    return discover_level0_bundle(data_path, params=params)


def _bundle_from_payload(payload: object) -> Level0PhysicalBundle:
    if isinstance(payload, Level0PhysicalBundle):
        return payload
    if not isinstance(payload, Mapping):
        raise TypeError(f"payload inválido para physical_audit_job.run: {type(payload).__name__}")
    return Level0PhysicalBundle(
        source_files=tuple(payload.get("source_files") or ("in_memory",)),
        hygiene=tuple(payload.get("hygiene") or ()),
        packaging_rows=tuple(payload.get("packaging_rows") or ()),
        zone_rows=tuple(payload.get("zone_rows") or ()),
        transport_rows=tuple(payload.get("transport_rows") or ()),
        comex_rows=tuple(payload.get("comex_rows") or ()),
        stock_rows=tuple(payload.get("stock_rows") or ()),
        sales_rows=tuple(payload.get("sales_rows") or ()),
        unmapped_sources=tuple(payload.get("unmapped_sources") or ()),
        receipts_rows=tuple(payload.get("receipts_rows") or ()),
        cycle_count_rows=tuple(payload.get("cycle_count_rows") or ()),
        space_rows=tuple(payload.get("space_rows") or ()),
        dock_rows=tuple(payload.get("dock_rows") or ()),
        cash_rows=tuple(payload.get("cash_rows") or ()),
    )


def _stock_on_hand_by_sku(stock_rows: tuple[dict[str, object], ...]) -> dict[str, Decimal]:
    out: dict[str, Decimal] = {}
    for row in stock_rows:
        lowered = {str(k).strip().lower(): v for k, v in row.items()}
        sku_raw = next((lowered.get(k) for k in ("product_id", "sku", "sku_id") if lowered.get(k)), None)
        oh_raw = next((lowered.get(k) for k in ("on_hand", "book_on_hand", "stock", "stock_actual") if lowered.get(k) not in (None, "")), None)
        if sku_raw is None or oh_raw is None:
            continue
        try:
            d = to_decimal(str(oh_raw).strip())
            if d > _ZERO:
                out[str(sku_raw).strip()] = d
        except ValueError:
            continue
    return out


def _project_all_packaging(
    pkg_res: PackagingIntakeResult,
    stock_qty: Mapping[str, Decimal],
) -> dict[str, PackagingProjection]:
    out: dict[str, PackagingProjection] = {}
    for sku_id, spec in sorted(pkg_res.specs.items()):
        lots = pkg_res.lot_qtys_by_sku.get(sku_id)
        if lots:
            total_lot_qty = sum(lots, _ZERO)
            out[sku_id] = project_units(spec, total_lot_qty, lot_qtys=lots)
            continue
        q = pkg_res.order_qtys_by_sku.get(sku_id) or stock_qty.get(sku_id)
        if q is not None and q > _ZERO:
            out[sku_id] = project_units(spec, q)
    return out


def _evaluate_zones_section(
    pkg_res: PackagingIntakeResult,
    pkg_projections: Mapping[str, PackagingProjection],
    zone_res: StorageZoneIntakeResult,
    params: Mapping[str, object],
) -> tuple[ZoneCapacityEvaluation | None, DomainEvalStatus, tuple[str, ...]]:
    if not zone_res.zones:
        return None, "NOT_EVALUABLE", ("storage_zones",)
    if not pkg_projections:
        return None, "PARTIAL", ("packaging_specs_with_qty",)

    demands: list[SkuZoneDemand] = []
    for sku_id, proj in sorted(pkg_projections.items()):
        spec = pkg_res.specs[sku_id]
        prof = pkg_res.sku_zone_profiles.get(sku_id, (spec.unit.thermal_class, "RELEASED", spec.unit.hazmat_class))
        t_raw, hold_raw, hm_raw = prof
        hold_val: HoldStatus = "QUARANTINE" if str(hold_raw).upper() == "QUARANTINE" else "RELEASED"
        demands.append(
            SkuZoneDemand(
                sku_id=sku_id,
                thermal_class=normalize_thermal_class(t_raw),
                hold_status=hold_val,
                hazmat_class=hm_raw,
                is_food_grade=spec.unit.is_food_grade,
                pallets_required=proj.pallets_required or 0,
                max_single_pallet_gross_kg=proj.max_single_pallet_gross_kg,
                pallet_height_mm=proj.pallet_height_mm,
                occupied_volume_m3=(proj.discrete_pallet_envelope_m3 or proj.discrete_cases_volume_m3),
                honeycombing_wasted_m3=proj.honeycombing_wasted_m3,
                gross_mass_kg=proj.gross_mass_kg,
                requires_ground_containment=(hm_raw is not None),
            )
        )

    allow_ov = bool(params.get("allow_3pl_overflow", False))
    ov_days = to_decimal(params["overflow_days"]) if params.get("overflow_days") is not None else Decimal("30")
    ev = evaluate_zone_capacity(zone_res.zones, demands, allow_3pl_overflow=allow_ov, overflow_days=ov_days)
    return ev, "EVALUATED", ()


def _evaluate_transport_section(
    tr_res: TransportIntakeResult,
) -> tuple[dict[str, EquipmentLoadEvaluation], dict[str, tuple[int, Decimal, int]], DomainEvalStatus, tuple[str, ...]]:
    if not tr_res.loads:
        return {}, {}, "NOT_EVALUABLE", ("transport_loads",)
    evals: dict[str, EquipmentLoadEvaluation] = {}
    quotes: dict[str, tuple[int, Decimal, int]] = {}
    for ld in tr_res.loads:
        ev = evaluate_equipment_load(
            ld.equipment,
            ld.lines,
            road_jurisdiction=ld.road_jurisdiction,
            tractor_chassis_tare_kg=ld.tractor_chassis_tare_kg,
        )
        evals[ld.load_id] = ev
        if ld.weight_breaks:
            quotes[ld.load_id] = rate_with_deficit_weight(ev.chargeable_weight_kg, ld.weight_breaks)
    return evals, quotes, "EVALUATED", ()


def _evaluate_comex_section(
    cmx_res: ComexIntakeResult,
) -> tuple[tuple[ImportShipmentValuation, ...], DomainEvalStatus, tuple[str, ...]]:
    if not cmx_res.shipments and not cmx_res.unevaluable_headers:
        return (), "NOT_EVALUABLE", ("comex_shipments",)

    vals: list[ImportShipmentValuation] = []
    for cx in cmx_res.shipments:
        vals.append(
            valuate_shipment(
                cx.shipment,
                gate_out_date=cx.gate_out_date,
                empty_return_date=cx.empty_return_date,
                equipment_count=cx.equipment_count,
                reporting_currency=cx.reporting_currency,
            )
        )
    for sid, miss_cols in cmx_res.unevaluable_headers:
        vals.append(
            ImportShipmentValuation(
                shipment_id=sid,
                status="NOT_EVALUABLE",
                reporting_currency="N/A",
                shipment_currency="N/A",
                regime="FORMAL_DIN",
                fob_total_e6=None,
                freight_total_e6=None,
                cif_insurance_total_e6=None,
                actual_insurance_total_e6=None,
                cif_total_e6=None,
                ad_valorem_total_e6=None,
                customs_vat_cash_outflow_e6=None,
                tgr_total_cash_e6=None,
                inventory_landed_cost_e6=None,
                port_charges_e6=None,
                total_cash_outflow_e6=None,
                theoretical_insurance_applied=False,
                proration_conservation_delta_e6=0,
                lines=(),
                broker_handoff=None,
                port_clock=None,
                missing_columns=miss_cols,
            )
        )

    passed = sum(1 for v in vals if v.status == "PASSED")
    if passed == len(vals) and passed > 0:
        return tuple(vals), "EVALUATED", ()
    missing_cols = tuple(dict.fromkeys(c for v in vals for c in v.missing_columns))
    return tuple(vals), ("PARTIAL" if passed > 0 else "NOT_EVALUABLE"), (missing_cols or ("comex_shipments",))


def _evaluate_trunk_section(
    bundle: Level0PhysicalBundle,
    pkg_res: PackagingIntakeResult,
    zone_res: StorageZoneIntakeResult,
    tr_res: TransportIntakeResult,
    cmx_res: ComexIntakeResult,
    params: Mapping[str, object],
) -> CoupledDecisionDossier | None:
    state = build_world_state_from_level0(bundle, pkg_res, zone_res, tr_res, cmx_res, params=params)
    if state is None or not state.skus.sku_ids:
        return None
    delta: dict[str, Decimal | int | str] = {}
    for sku_id, oq in pkg_res.order_qtys_by_sku.items():
        delta[f"order_qty:{sku_id}"] = oq
    for sku_id, lots in pkg_res.lot_qtys_by_sku.items():
        if f"order_qty:{sku_id}" not in delta:
            delta[f"order_qty:{sku_id}"] = sum(lots, _ZERO)
        delta[f"lot_qtys:{sku_id}"] = ",".join(str(x) for x in lots)
    if params.get("allow_3pl_overflow"):
        delta["allow_3pl_overflow"] = 1
    if cmx_res.shipments:
        first_cx = cmx_res.shipments[0]
        delta["shipment_id"] = first_cx.shipment.shipment_id
        if first_cx.gate_out_date is not None:
            delta["gate_out_date"] = first_cx.gate_out_date.isoformat()
        if first_cx.empty_return_date is not None:
            delta["empty_return_date"] = first_cx.empty_return_date.isoformat()
        delta["equipment_count"] = first_cx.equipment_count
    intent = PerturbationIntent(kind="replenishment", sku_ids=state.skus.sku_ids, proposed_delta=delta)
    return OperationalConstraintDAG().evaluate_intent(state, intent)


def _compute_report_sha256(
    source_files: tuple[str, ...],
    domain_statuses: Mapping[str, str],
    pkg_res: PackagingIntakeResult,
    zone_ev: ZoneCapacityEvaluation | None,
    tr_evals: Mapping[str, EquipmentLoadEvaluation],
    cmx_vals: tuple[ImportShipmentValuation, ...],
    issues: tuple[IntakeRowIssue, ...],
    trunk_dossier: CoupledDecisionDossier | None,
    conservation_delta_e6: int,
) -> str:
    payload = {
        "source_files": list(source_files),
        "domain_statuses": dict(domain_statuses),
        "packaging_skus": sorted(pkg_res.specs),
        "packaging_faults": [(f.sku_id, f.fault.code, f.fault.field) for f in pkg_res.faults],
        "zone_eval": None if zone_ev is None else {
            "feasible": zone_ev.is_feasible,
            "added_pallets": zone_ev.total_added_pallets,
            "breaches": [(b.zone_id, b.sku_id, b.code) for b in zone_ev.breaches],
        },
        "transport_evals": {
            k: {
                "feasible": v.is_feasible,
                "units": v.units_required,
                "binding": v.binding_constraint,
                "cliff": v.intermodal_cliff_hit,
            }
            for k, v in sorted(tr_evals.items())
        },
        "comex_valuations": [
            {
                "id": v.shipment_id,
                "status": v.status,
                "regime": v.regime,
                "cif_e6": v.cif_total_e6,
                "inv_e6": v.inventory_landed_cost_e6,
                "vat_e6": v.customs_vat_cash_outflow_e6,
            }
            for v in cmx_vals
        ],
        "issues": [(i.domain, i.row_index, i.entity_id, i.code) for i in issues],
        "trunk_sha256": None if trunk_dossier is None else trunk_dossier.sha256_inputs,
        "conservation_delta_e6": conservation_delta_e6,
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def run(
    payload: object,
    params: Mapping[str, object] | None = None,
) -> PhysicalAuditReport:
    """Ejecuta la auditoría forense física determinista sobre el bundle Nivel 0."""
    p = params or {}
    bundle = _bundle_from_payload(payload)
    pkg_res = parse_packaging_rows(bundle.packaging_rows, params=p)
    zone_res = parse_storage_zone_rows(bundle.zone_rows, params=p)
    tr_res = parse_transport_rows(bundle.transport_rows, packaging_by_sku=pkg_res.specs, params=p)
    cmx_res = parse_comex_shipment_rows(bundle.comex_rows, packaging_by_sku=pkg_res.specs, params=p)

    pkg_projections = _project_all_packaging(pkg_res, _stock_on_hand_by_sku(bundle.stock_rows))
    zone_ev, zone_status, zone_miss = _evaluate_zones_section(pkg_res, pkg_projections, zone_res, p)
    tr_evals, tr_quotes, tr_status, tr_miss = _evaluate_transport_section(tr_res)
    cmx_vals, cmx_status, cmx_miss = _evaluate_comex_section(cmx_res)
    trunk_dossier = _evaluate_trunk_section(bundle, pkg_res, zone_res, tr_res, cmx_res, p)

    pkg_status: DomainEvalStatus = "EVALUATED" if pkg_res.specs else "NOT_EVALUABLE"
    pkg_miss: tuple[str, ...] = () if pkg_res.specs else ("packaging_master",)
    trunk_status: DomainEvalStatus = "EVALUATED" if trunk_dossier is not None else "NOT_EVALUABLE"
    trunk_miss: tuple[str, ...] = () if trunk_dossier is not None else ("sku_ids",)

    domain_statuses: dict[str, DomainEvalStatus] = {
        "packaging": pkg_status,
        "storage_zones": zone_status,
        "transport": tr_status,
        "comex": cmx_status,
        "trunk": trunk_status,
    }
    missing_by_domain: dict[str, tuple[str, ...]] = {}
    risk_by_domain: dict[str, str] = {}
    for dom, miss in (
        ("packaging", pkg_miss),
        ("storage_zones", zone_miss),
        ("transport", tr_miss),
        ("comex", cmx_miss),
        ("trunk", trunk_miss),
    ):
        if domain_statuses[dom] in ("NOT_EVALUABLE", "PARTIAL") and miss:
            missing_by_domain[dom] = miss
            risk_by_domain[dom] = _RISK_BY_DOMAIN[dom]

    all_issues = (*pkg_res.row_issues, *zone_res.row_issues, *tr_res.row_issues, *cmx_res.row_issues)
    cons_delta = (
        sum(abs(pr.mass_conservation_delta_e6) for pr in pkg_projections.values())
        + (
            abs(zone_ev.mass_conservation_delta_e6)
            + abs(zone_ev.pallet_conservation_delta)
            + abs(zone_ev.volume_conservation_delta_e6)
            if zone_ev is not None
            else 0
        )
        + sum(abs(ev.mass_conservation_delta_e6) for ev in tr_evals.values())
        + sum(abs(val.proration_conservation_delta_e6) for val in cmx_vals)
        + (abs(trunk_dossier.conservation_delta_e6) if trunk_dossier is not None else 0)
    )
    sha = _compute_report_sha256(
        bundle.source_files, domain_statuses, pkg_res, zone_ev, tr_evals, cmx_vals, all_issues, trunk_dossier, cons_delta
    )
    eval_cnt = sum(1 for s in domain_statuses.values() if s == "EVALUATED")
    summary = (
        f"Physical Audit Nivel 0: {eval_cnt}/5 dominios evaluados, {len(pkg_res.specs)} SKUs packaging, "
        f"{len(pkg_res.faults)} falla(s) física(s), {len(tr_evals)} despacho(s), {len(cmx_vals)} embarque(s) Comex."
    )
    return PhysicalAuditReport(
        source_files=bundle.source_files,
        hygiene=bundle.hygiene,
        domain_statuses=domain_statuses,
        missing_by_domain=missing_by_domain,
        risk_if_skipped_by_domain=risk_by_domain,
        packaging_specs=pkg_res.specs,
        packaging_faults=pkg_res.faults,
        packaging_projections=pkg_projections,
        zone_evaluation=zone_ev,
        transport_evaluations=tr_evals,
        transport_freight_quotes_e6=tr_quotes,
        comex_valuations=cmx_vals,
        row_issues=all_issues,
        trunk_dossier=trunk_dossier,
        conservation_delta_e6=cons_delta,
        sha256_report=sha,
        summary=summary,
    )


def verify(report: PhysicalAuditReport) -> list[str]:
    """QA: verifica conservación exacta, degradación honesta, aislamiento IVA y BrokerHandoff."""
    issues: list[str] = []
    if all(s == "NOT_EVALUABLE" for s in report.domain_statuses.values()):
        issues.append("ningún dominio físico pudo evaluarse ni parcialmente")
    for dom, status in report.domain_statuses.items():
        if status == "NOT_EVALUABLE":
            if not report.missing_by_domain.get(dom):
                issues.append(f"{dom} NOT_EVALUABLE sin missing_by_domain")
            if not report.risk_if_skipped_by_domain.get(dom):
                issues.append(f"{dom} NOT_EVALUABLE sin risk_if_skipped")
    if report.conservation_delta_e6 != 0:
        issues.append(f"conservation_delta_e6={report.conservation_delta_e6} != 0")
    if report.trunk_dossier is not None:
        laws = tuple(v.law_id for v in report.trunk_dossier.verdicts)
        if laws != ALL_LAWS:
            issues.append(f"trunk_dossier leyes esperadas {ALL_LAWS}, obtenidas {laws}")
        if report.trunk_dossier.conservation_delta_e6 != 0:
            issues.append("trunk_dossier.conservation_delta_e6 != 0")
    for val in report.comex_valuations:
        if val.status == "PASSED":
            assert val.inventory_landed_cost_e6 is not None and val.customs_vat_cash_outflow_e6 is not None
            assert val.total_cash_outflow_e6 is not None
            if val.inventory_landed_cost_e6 + val.customs_vat_cash_outflow_e6 != val.total_cash_outflow_e6:
                issues.append(f"{val.shipment_id}: fuga IVA aduanero hacia inventory_landed_cost_e6")
            if val.broker_handoff is None or (
                val.regime in ("FORMAL_DIN", "FORMAL_DIN_RESTRICTED") and not val.broker_handoff.required
            ):
                issues.append(f"{val.shipment_id}: falta BrokerHandoff obligatorio en régimen {val.regime}")
    if len(report.sha256_report) != 64:
        issues.append(f"sha256_report inválido: {report.sha256_report!r}")
    return issues


def _destino_permitido(destino: Path) -> Path:
    resolved = destino.resolve()
    for folder in _FORBIDDEN_WRITE_DIRS:
        forbidden = (_REPO_ROOT / folder).resolve()
        if resolved == forbidden or forbidden in resolved.parents:
            raise ValueError(f"write_operational no puede escribir dentro de {folder}/: {resolved}")
    return resolved


def _render_audit_markdown(report: PhysicalAuditReport, client: str) -> str:
    lines = [
        f"# Auditoría Forense Física Nivel 0 - {client}",
        "",
        f"* **SHA-256:** `{report.sha256_report}`",
        f"* **Conservación |Delta|:** `{report.conservation_delta_e6}` micro-unidades",
        f"* **Resumen:** {report.summary}",
        "",
        "## Estado por dominio",
        "",
        "| Dominio | Estado | Faltantes |",
        "|---|---|---|",
    ]
    for dom, st in report.domain_statuses.items():
        miss = ", ".join(report.missing_by_domain.get(dom, ())) or "-"
        lines.append(f"| `{dom}` | **{st}** | {miss} |")
    if report.packaging_faults:
        lines.extend(["", "## Fallas de consistencia física en Packaging", ""])
        for pf in report.packaging_faults:
            lines.append(f"- `{pf.sku_id}` [{pf.fault.code}] `{pf.fault.field}`: {pf.fault.message}")
    if report.zone_evaluation is not None and report.zone_evaluation.breaches:
        lines.extend(["", "## Quiebres de zonas no fungibles y rack", ""])
        for b in report.zone_evaluation.breaches:
            lines.append(f"- `{b.zone_id}` / `{b.sku_id}` [{b.code}]: {b.detail}")
    if report.transport_evaluations:
        lines.extend(["", "## Transporte intermodal y restricciones de equipo", ""])
        for lid, ev in sorted(report.transport_evaluations.items()):
            lines.append(
                f"- `{lid}` ({ev.equipment_id}): feasible=`{ev.is_feasible}`, units=`{ev.units_required}`, "
                f"binding=`{ev.binding_constraint}`, intermodal_cliff=`{ev.intermodal_cliff_hit}`"
            )
    if report.comex_valuations:
        lines.extend(["", "## Valoración Comex / Dos Libros / Aduana", ""])
        for val in report.comex_valuations:
            inv_s = f"${e6_to_decimal(val.inventory_landed_cost_e6):,.2f}" if val.inventory_landed_cost_e6 is not None else "NOT_EVALUABLE"
            vat_s = f"${e6_to_decimal(val.customs_vat_cash_outflow_e6):,.2f}" if val.customs_vat_cash_outflow_e6 is not None else "NOT_EVALUABLE"
            lines.append(f"- `{val.shipment_id}` [{val.status}] ({val.regime}): Inventario={inv_s}, IVA_Caja={vat_s}")
    lines.append("")
    return "\n".join(lines)


def write_operational(
    report: PhysicalAuditReport,
    out_dir: str | Path,
    client: str = "Client",
) -> dict[str, Path]:
    """Escribe artefactos operativos en ``out_dir`` respetando guarda contra dirs de código."""
    d = _destino_permitido(Path(out_dir))
    d.mkdir(parents=True, exist_ok=True)
    json_payload = {
        "client": client,
        "sha256_report": report.sha256_report,
        "conservation_delta_e6": report.conservation_delta_e6,
        "summary": report.summary,
        "domain_statuses": report.domain_statuses,
        "missing_by_domain": {k: list(v) for k, v in report.missing_by_domain.items()},
        "risk_if_skipped_by_domain": report.risk_if_skipped_by_domain,
        "hygiene": [
            {
                "source": h.source_name,
                "domain": h.domain,
                "rows_in": h.rows_in,
                "rows_kept": h.rows_kept,
                "rows_dropped_blank": h.rows_dropped_blank,
                "rows_dropped_total": h.rows_dropped_total,
                "merged_cells_filled": h.merged_cells_filled,
            }
            for h in report.hygiene
        ],
    }
    json_path = d / "physical_audit.json"
    md_path = d / "physical_audit.md"
    json_path.write_text(json.dumps(json_payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    md_path.write_text(_render_audit_markdown(report, client), encoding="utf-8")
    out: dict[str, Path] = {"json": json_path, "md": md_path}

    if report.packaging_faults:
        out["packaging_faults_csv"] = write_summary_csv(
            [{"sku_id": pf.sku_id, "code": pf.fault.code, "field": pf.fault.field, "message": pf.fault.message} for pf in report.packaging_faults],
            d / "packaging_faults.csv",
        )
    if report.zone_evaluation is not None and report.zone_evaluation.breaches:
        out["storage_zone_breaches_csv"] = write_summary_csv(
            [{"zone_id": b.zone_id, "sku_id": b.sku_id, "code": b.code, "detail": b.detail} for b in report.zone_evaluation.breaches],
            d / "storage_zone_breaches.csv",
        )
    if report.transport_evaluations:
        out["transport_loads_csv"] = write_summary_csv(
            [
                {
                    "load_id": lid,
                    "equipment_id": ev.equipment_id,
                    "is_feasible": ev.is_feasible,
                    "units_required": ev.units_required,
                    "binding_constraint": ev.binding_constraint,
                    "intermodal_cliff_hit": ev.intermodal_cliff_hit,
                    "chargeable_weight_kg": str(ev.chargeable_weight_kg),
                }
                for lid, ev in sorted(report.transport_evaluations.items())
            ],
            d / "transport_loads.csv",
        )
    if report.comex_valuations:
        out["comex_valuations_csv"] = write_summary_csv(
            [
                {
                    "shipment_id": v.shipment_id,
                    "status": v.status,
                    "regime": v.regime,
                    "inventory_landed_cost_e6": v.inventory_landed_cost_e6,
                    "customs_vat_cash_outflow_e6": v.customs_vat_cash_outflow_e6,
                    "missing_columns": ";".join(v.missing_columns),
                }
                for v in report.comex_valuations
            ],
            d / "comex_valuations.csv",
        )
    if report.row_issues:
        out["intake_degradations_csv"] = write_summary_csv(
            [
                {
                    "source": i.source,
                    "domain": i.domain,
                    "row_index": i.row_index,
                    "entity_id": i.entity_id,
                    "severity": i.severity,
                    "code": i.code,
                    "missing_columns": ";".join(i.missing_columns),
                    "detail": i.detail,
                }
                for i in report.row_issues
            ],
            d / "intake_degradations.csv",
        )
    return out


def deck_confidence(report: PhysicalAuditReport) -> float:
    """Confianza determinista basada en cobertura real de dominios y degradaciones."""
    eval_share = sum(1.0 if s == "EVALUATED" else (0.5 if s == "PARTIAL" else 0.0) for s in report.domain_statuses.values()) / 5.0
    penalty = 0.05 * sum(1 for i in report.row_issues if i.severity == "DEGRADED")
    return round(max(0.15, min(0.90, 0.35 + 0.55 * eval_share - penalty)), 4)


def build_deck(
    report: PhysicalAuditReport,
    *,
    client: str = "Client",
    prepared: str = "",
    citations: tuple[str, ...] = (),
    confidence: float | None = None,
    lang: str = "en",
) -> Deliverable:
    """Compone el entregable ejecutivo de Auditoría Forense Física Nivel 0."""
    conf = deck_confidence(report) if confidence is None else confidence
    findings: list[Finding] = [
        Finding(
            "Level-0 Physical Audit Coverage",
            report.summary,
            impact=f"conservation_delta_e6={report.conservation_delta_e6}",
        )
    ]
    if report.packaging_faults:
        findings.append(
            Finding(
                "Physically Impossible ERP Packaging Masters Detected",
                f"{len(report.packaging_faults)} master data fault(s): {report.packaging_faults[0].sku_id} [{report.packaging_faults[0].fault.code}].",
                impact="block volume understatement before sizing storage or freight",
            )
        )
    if report.zone_evaluation is not None and report.zone_evaluation.breaches:
        findings.append(
            Finding(
                "Non-Fungible Zone / Rack Breaches",
                f"{len(report.zone_evaluation.breaches)} zone/structural breach(es) across storage pools.",
                impact="avoid incompatible hazmat/thermal co-storage or rack overload",
            )
        )
    if any(ev.intermodal_cliff_hit or not ev.is_feasible for ev in report.transport_evaluations.values()):
        findings.append(
            Finding(
                "Transport Physical or Legal Ceiling Hit",
                "One or more shipments hit door aperture, road-weight cliff, or segregation breaches.",
                impact="re-split loads or assign compliant equipment before dispatch",
            )
        )

    kpis = (
        Kpi("Evaluated Domains", f"{sum(1 for s in report.domain_statuses.values() if s == 'EVALUATED')}/5", target="5/5"),
        Kpi("Packaging Faults", str(len(report.packaging_faults)), target="0"),
        Kpi("Conservation Delta", str(report.conservation_delta_e6), target="0"),
        Kpi("Degraded/Fault Rows", str(len(report.row_issues)), target="0"),
    )
    sources = tuple(DataSource(h.domain, h.source_name, f"{h.rows_kept}/{h.rows_in} rows") for h in report.hygiene)
    residual = "; ".join(f"{k}: {', '.join(v)}" for k, v in sorted(report.missing_by_domain.items()))
    return Deliverable(
        title="Level-0 Physical Forensic Audit",
        client=client,
        summary=report.summary,
        findings=tuple(findings),
        kpis=kpis,
        data_sources=sources,
        recommendations=(
            "Fix physically impossible SKU master rows flagged in packaging_faults.csv before sizing inventory.",
            "Hand off FORMAL_DIN / restricted Comex packs to licensed customs broker (Kern never files DIN).",
        ),
        citations=tuple(citations),
        confidence=conf,
        residual=residual,
        prepared=prepared,
        lang=lang,
    )


def main(argv: list[str] | None = None) -> int:
    """CLI Nivel 0: ``python -m jobs.physical_audit_job --input <path> --out <dir>``."""
    parser = argparse.ArgumentParser(description="Auditoría Forense Física Nivel 0 para Kern.")
    parser.add_argument("--input", required=True, help="Archivo CSV/XLSX o carpeta con datos Nivel 0.")
    parser.add_argument("--out", required=True, help="Directorio de salida para artefactos.")
    parser.add_argument("--jurisdiction", default="cl", help="Jurisdicción vial (ej. cl, us, eu).")
    parser.add_argument("--currency", default="USD", help="Moneda de reporte Comex.")
    args = parser.parse_args(argv)

    params = {"jurisdiction": args.jurisdiction, "reporting_currency": args.currency}
    try:
        bundle = prepare(args.input, params=params)
        report = run(bundle, params=params)
        qa = verify(report)
        if qa:
            print(f"QA_FAILED: {qa}", file=sys.stderr)
            return 2
        files = write_operational(report, args.out)
    except (ValueError, FileNotFoundError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    print(f"AUDIT_OK sha256={report.sha256_report} files={len(files)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "PhysicalAuditReport",
    "build_deck",
    "deck_confidence",
    "main",
    "prepare",
    "run",
    "verify",
    "write_operational",
]
