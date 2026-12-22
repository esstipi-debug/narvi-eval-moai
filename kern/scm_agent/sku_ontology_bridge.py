"""Operational-to-Ontology Bridge for Canonical SKU Dossiers (Layer 3).

Connects live governed ``SkuDossier`` read models (health axes, replenishment
policies, demand profiles, epistemic ``MeasuredSignal``s, and open conflicts) to
the formal Supply Chain x NARVI ontology (``ScmOntology``).

Pure Python stdlib + Kern Layer 1/3 imports only. Strictly respects
``dossier.withheld`` governance: dropped (``DROP``) or sensitive fields never
leak into ``SkuOntologyOverlay`` dicts or rendered Markdown.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.sku_dossier import SkuDossier, render_dossier_markdown

from .scm_ontology import ScmDiagnosis, ScmNarviBridge, ScmOntology, ScmTradeoff

_DEFAULT_ONTOLOGY_PATH = (
    Path(__file__).resolve().parents[1] / "knowledge" / "scm-books" / "scm_ontology.json"
)
_PERISHABLE_HINTS = ("perish", "perecib", "cold", "chill", "shelf_life", "expiry", "expire", "fefo")


@dataclass(frozen=True)
class UnverifiedAssumption:
    """Fragile precondition assumed by an active SKU model that is unmeasured or violated."""

    model_id: str
    model_label: str
    assumed_id: str
    assumed_label: str
    status: str  # "not_measured" | "violated"
    reason: str
    narvi_links: tuple[ScmNarviBridge, ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize strictly for JSON output."""
        return {
            "model_id": self.model_id,
            "model_label": self.model_label,
            "assumed_id": self.assumed_id,
            "assumed_label": self.assumed_label,
            "status": self.status,
            "reason": self.reason,
            "narvi_links": [
                {
                    "relation": b.relation,
                    "narvi_id": b.narvi_id,
                    "rationale": b.rationale,
                }
                for b in self.narvi_links
            ],
        }


@dataclass(frozen=True)
class SkuOntologyOverlay:
    """Deductive SCM x NARVI interpretation layered onto one governed ``SkuDossier``."""

    sku_code: str
    nosilo_id: str | None
    as_of: str
    active_models: tuple[tuple[str, str], ...]
    active_pathologies: tuple[ScmDiagnosis, ...]
    unverified_assumptions: tuple[UnverifiedAssumption, ...]
    tradeoffs: tuple[tuple[str, ScmTradeoff], ...]
    narvi_warnings: tuple[tuple[str, ScmNarviBridge], ...]
    kern_modules: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return a strict, NaN-free JSON-serializable dictionary."""
        return {
            "sku_code": self.sku_code,
            "nosilo_id": self.nosilo_id,
            "as_of": self.as_of,
            "active_models": [
                {"scm_id": scm_id, "label": label} for scm_id, label in self.active_models
            ],
            "active_pathologies": [
                {
                    "pathology_id": d.pathology_id,
                    "pathology_label": d.pathology_label,
                    "causes": list(d.causes),
                    "measured_by": list(d.measured_by),
                    "mitigated_by": list(d.mitigated_by),
                    "kern_modules": list(d.kern_modules),
                }
                for d in self.active_pathologies
            ],
            "unverified_assumptions": [u.to_dict() for u in self.unverified_assumptions],
            "tradeoffs": [
                {
                    "source": src_label,
                    "other_id": to.other_id,
                    "other_label": to.other_label,
                    "other_class": to.other_class,
                    "rationale": to.rationale,
                }
                for src_label, to in self.tradeoffs
            ],
            "narvi_warnings": [
                {
                    "source": src_label,
                    "relation": b.relation,
                    "narvi_id": b.narvi_id,
                    "rationale": b.rationale,
                }
                for src_label, b in self.narvi_warnings
            ],
            "kern_modules": list(self.kern_modules),
        }

    def render_markdown(self) -> str:
        """Render the formal ontological overlay as Spanish Markdown."""
        lines: list[str] = ["", "## Lectura Ontológica (SCM × NARVI)", ""]

        if self.active_models:
            lines.append("- **Modelos SCM activos:** " + ", ".join(
                f"{label} (`{scm_id}`)" for scm_id, label in self.active_models
            ))
        else:
            lines.append("- **Modelos SCM activos:** ninguno inferido desde la política actual.")

        if self.active_pathologies:
            lines.append("- **Patologías diagnosticadas:**")
            for diag in self.active_pathologies:
                mits = ", ".join(diag.mitigated_by) if diag.mitigated_by else "sin mitigación mapeada"
                lines.append(
                    f"  - **{diag.pathology_label}** (`{diag.pathology_id}`) — mitigado por: {mits}"
                )

        if self.unverified_assumptions:
            lines.append("- **Supuestos frágiles no verificados o violados:**")
            for ua in self.unverified_assumptions:
                lines.append(
                    f"  - [{ua.status}] **{ua.model_label}** asume **{ua.assumed_label}**: {ua.reason}"
                )

        if self.tradeoffs:
            lines.append("- **Tensiones / Trade-offs:**")
            for src_label, to in self.tradeoffs:
                lines.append(f"  - `{src_label}` <-> **{to.other_label}**: {to.rationale}")

        if self.kern_modules:
            lines.append("- **Módulos Kern vinculados:** " + ", ".join(
                f"`{m}`" for m in self.kern_modules
            ))

        if self.narvi_warnings:
            lines.append("- **Advertencias de despliegue NARVI:**")
            for src_label, b in self.narvi_warnings:
                lines.append(f"  - `{src_label}` [{b.relation} -> `{b.narvi_id}`]: {b.rationale}")

        return "\n".join(lines) + "\n"


def _has_perishable_context(dossier: SkuDossier) -> bool:
    if dossier.replenishment.get("perishable_verdict"):
        return True
    for mapping in (dossier.master, dossier.site_context):
        for k, v in mapping.items():
            if k in dossier.withheld:
                continue
            blob = f"{k} {v}".lower()
            if any(hint in blob for hint in _PERISHABLE_HINTS):
                return True
    return False


def _detect_active_model_ids(dossier: SkuDossier, ontology: ScmOntology) -> list[str]:
    candidates: list[str] = []
    rep = dossier.replenishment
    dp = dossier.demand_profile

    policy_kind = str(rep.get("policy_kind") or "").strip()
    if policy_kind == "(s, Q)":
        candidates.extend([
            "knowledge::reorder_point",
            "knowledge::safety_stock",
            "knowledge::economic_order_quantity",
        ])
    elif policy_kind == "(R, S)":
        candidates.extend([
            "knowledge::periodic_review_policy",
            "knowledge::reorder_point",
            "knowledge::safety_stock",
        ])

    for key, cid in (
        ("safety_stock", "knowledge::safety_stock"),
        ("reorder_point", "knowledge::reorder_point"),
    ):
        val = rep.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
            candidates.append(cid)

    method_text = f"{rep.get('method') or ''} {dp.get('recommended_method') or ''}".lower()
    if "croston" in method_text or "sba" in method_text:
        candidates.append("knowledge::crostons_method")
    if "newsvendor" in method_text or rep.get("perishable_verdict"):
        candidates.append("knowledge::newsvendor_model")
    if dp.get("quadrant"):
        candidates.append("knowledge::sbc_classification")
    if dp.get("abc"):
        candidates.append("knowledge::abc_classification")

    resolved: list[str] = []
    seen: set[str] = set()
    for raw_id in candidates:
        nid = ontology.resolve_id(raw_id)
        if nid and nid not in seen:
            seen.add(nid)
            resolved.append(nid)
    return resolved


def _detect_active_pathology_ids(dossier: SkuDossier, ontology: ScmOntology) -> list[str]:
    candidates: list[str] = []
    for ax in dossier.health_axes:
        if ax.status not in ("watch", "critical"):
            continue
        if ax.axis == "availability":
            candidates.append("knowledge::stockout")
        elif ax.axis == "forecastability":
            quadrant = str(ax.evidence.get("quadrant") or "").lower()
            if quadrant in ("intermittent", "lumpy"):
                candidates.append("knowledge::intermittent_demand")
            candidates.append("knowledge::forecast_error")
        elif ax.axis == "excess_obsolescence":
            candidates.append("knowledge::expected_overstock")
            if _has_perishable_context(dossier):
                candidates.extend([
                    "knowledge::expired_stockpile_inventory",
                    "knowledge::spoilage_and_spill",
                ])
        elif ax.axis == "quality":
            candidates.append("knowledge::sub_tier_supplier_risk")

    resolved: list[str] = []
    seen: set[str] = set()
    for raw_id in candidates:
        nid = ontology.resolve_id(raw_id)
        if nid and nid not in seen and ontology.class_of(nid) == "Pathology":
            seen.add(nid)
            resolved.append(nid)
    return resolved


def _dedup_narvi(links: tuple[ScmNarviBridge, ...] | list[ScmNarviBridge]) -> tuple[ScmNarviBridge, ...]:
    seen: set[tuple[str, str]] = set()
    out: list[ScmNarviBridge] = []
    for link in links:
        key = (link.relation, link.narvi_id)
        if key not in seen:
            seen.add(key)
            out.append(link)
    return tuple(out)


def _check_unverified_assumptions(
    dossier: SkuDossier,
    ontology: ScmOntology,
    active_model_ids: list[str],
) -> tuple[UnverifiedAssumption, ...]:
    axes_by_name = {ax.axis: ax for ax in dossier.health_axes}
    phys_ax = axes_by_name.get("physical_integrity")
    ira_sig = dossier.signals.get("ira_rate")
    phys_not_measured = (
        phys_ax is None
        or phys_ax.status == "not_measured"
        or ira_sig is None
        or ira_sig.epistemic_class == "not_measured"
    )
    phys_degraded = phys_ax is not None and phys_ax.status in ("watch", "critical")
    quadrant = str(dossier.demand_profile.get("quadrant") or "").lower()

    cycle_links = ontology.narvi_links("kernatlasgraphify_kern_atlas_sombreros_scm_cycle_count")
    ira_links = ontology.narvi_links("knowledge::inventory_record_accuracy")

    out: list[UnverifiedAssumption] = []
    seen: set[tuple[str, str, str]] = set()

    for mid in active_model_ids:
        m_label = ontology.label_of(mid) or mid
        for assump in ontology.assumptions_inherited(mid):
            tid = assump.target_id
            if tid == "knowledge::inventory_record_accuracy":
                if phys_not_measured:
                    key = (mid, tid, "not_measured")
                    if key not in seen:
                        seen.add(key)
                        out.append(
                            UnverifiedAssumption(
                                model_id=mid,
                                model_label=m_label,
                                assumed_id=tid,
                                assumed_label=assump.target_label,
                                status="not_measured",
                                reason=(
                                    f"El modelo asume exactitud de registro de inventario "
                                    f"({assump.rationale}), pero la integridad física no está medida en este SKU."
                                ),
                                narvi_links=_dedup_narvi([*ira_links, *cycle_links]),
                            )
                        )
                elif phys_degraded and phys_ax is not None:
                    key = (mid, tid, "violated")
                    if key not in seen:
                        seen.add(key)
                        out.append(
                            UnverifiedAssumption(
                                model_id=mid,
                                model_label=m_label,
                                assumed_id=tid,
                                assumed_label=assump.target_label,
                                status="violated",
                                reason=(
                                    f"El modelo asume exactitud de registro de inventario "
                                    f"({assump.rationale}), pero la integridad física del SKU está en estado '{phys_ax.status}'."
                                ),
                                narvi_links=_dedup_narvi([*ira_links, *cycle_links]),
                            )
                        )
            elif tid in ("knowledge::lead_time", "knowledge::lead_time_demand"):
                if dossier.replenishment.get("lead_periods") is None:
                    key = (mid, tid, "not_measured")
                    if key not in seen:
                        seen.add(key)
                        out.append(
                            UnverifiedAssumption(
                                model_id=mid,
                                model_label=m_label,
                                assumed_id=tid,
                                assumed_label=assump.target_label,
                                status="not_measured",
                                reason=(
                                    f"El modelo asume tiempo de reposición medido "
                                    f"({assump.rationale}), pero lead_periods no está informado."
                                ),
                                narvi_links=_dedup_narvi(ontology.narvi_links(tid)),
                            )
                        )

        if mid == "knowledge::economic_order_quantity" and quadrant in ("intermittent", "lumpy"):
            fc_id = ontology.resolve_id("knowledge::forecast_error") or "knowledge::forecast_error"
            fc_label = ontology.label_of(fc_id) or "Forecast Error"
            key = (mid, fc_id, "violated")
            if key not in seen:
                seen.add(key)
                out.append(
                    UnverifiedAssumption(
                        model_id=mid,
                        model_label=m_label,
                        assumed_id=fc_id,
                        assumed_label=fc_label,
                        status="violated",
                        reason=(
                            "EOQ asume demanda estacionaria y continua, pero el SKU está en cuadrante "
                            f"'{quadrant}' (preferir Croston/SBA y revisión periódica o cobertura probabilística)."
                        ),
                        narvi_links=_dedup_narvi(ontology.narvi_links(mid)),
                    )
                )

    return tuple(out)


class _OverlayAccumulator:
    """Deduplicating collector for active SKU ontology trade-offs, warnings, and modules."""

    def __init__(self) -> None:
        self.tradeoffs: list[tuple[str, ScmTradeoff]] = []
        self._seen_tradeoffs: set[tuple[str, str]] = set()
        self.narvi_warnings: list[tuple[str, ScmNarviBridge]] = []
        self._seen_warnings: set[tuple[str, str]] = set()
        self.kern_mods: list[str] = []
        self._seen_mods: set[str] = set()

    def add_tradeoff(self, src_label: str, to: ScmTradeoff) -> None:
        key = tuple(sorted((src_label, to.other_label)))
        if key not in self._seen_tradeoffs:
            self._seen_tradeoffs.add(key)
            self.tradeoffs.append((src_label, to))

    def add_warning(self, src_label: str, bridge: ScmNarviBridge) -> None:
        key = (bridge.relation, bridge.narvi_id)
        if key not in self._seen_warnings:
            self._seen_warnings.add(key)
            self.narvi_warnings.append((src_label, bridge))

    def add_mods(self, mods: tuple[str, ...]) -> None:
        for mod in mods:
            if mod not in self._seen_mods:
                self._seen_mods.add(mod)
                self.kern_mods.append(mod)


def _collect_overlay_from_ontology(
    ontology: ScmOntology,
    active_models: tuple[tuple[str, str], ...],
    active_pathologies: list[ScmDiagnosis],
    unverified: tuple[Any, ...],
    open_conflicts: Any,
) -> _OverlayAccumulator:
    acc = _OverlayAccumulator()
    for mid, m_label in active_models:
        for to in ontology.tradeoffs(mid):
            acc.add_tradeoff(m_label, to)
        for bridge in ontology.narvi_links(mid):
            acc.add_warning(m_label, bridge)
        acc.add_mods(ontology.kern_modules_for(mid))

    for diag in active_pathologies:
        for mit_id, tos in diag.mitigation_tradeoffs.items():
            mit_label = ontology.label_of(mit_id) or mit_id
            for to in tos:
                acc.add_tradeoff(mit_label, to)
        for bridge in diag.narvi_links:
            acc.add_warning(diag.pathology_label, bridge)
        acc.add_mods(diag.kern_modules)

    for ua in unverified:
        for bridge in ua.narvi_links:
            acc.add_warning(f"{ua.model_label} -> {ua.assumed_label}", bridge)

    if open_conflicts:
        for bridge in ontology.narvi_links("knowledge::inventory_record_accuracy"):
            acc.add_warning("open_conflicts", bridge)
    return acc


def analyze_sku_dossier(
    dossier: SkuDossier,
    ontology: ScmOntology | None = None,
) -> SkuOntologyOverlay:
    """Connect a governed ``SkuDossier`` to the formal SCM x NARVI ontology."""
    if ontology is None:
        if not _DEFAULT_ONTOLOGY_PATH.is_file():
            return SkuOntologyOverlay(
                sku_code=dossier.sku_code,
                nosilo_id=dossier.nosilo_id,
                as_of=dossier.as_of,
                active_models=(),
                active_pathologies=(),
                unverified_assumptions=(),
                tradeoffs=(),
                narvi_warnings=(),
                kern_modules=(),
            )
        ontology = ScmOntology.from_file(_DEFAULT_ONTOLOGY_PATH)

    model_ids = _detect_active_model_ids(dossier, ontology)
    active_models = tuple((mid, ontology.label_of(mid) or mid) for mid in model_ids)
    active_pathologies = [
        diag
        for pid in _detect_active_pathology_ids(dossier, ontology)
        if (diag := ontology.diagnose(pid)) is not None
    ]
    unverified = _check_unverified_assumptions(dossier, ontology, model_ids)
    acc = _collect_overlay_from_ontology(
        ontology, active_models, active_pathologies, unverified, dossier.open_conflicts
    )

    return SkuOntologyOverlay(
        sku_code=dossier.sku_code,
        nosilo_id=dossier.nosilo_id,
        as_of=dossier.as_of,
        active_models=active_models,
        active_pathologies=tuple(active_pathologies),
        unverified_assumptions=unverified,
        tradeoffs=tuple(acc.tradeoffs),
        narvi_warnings=tuple(acc.narvi_warnings),
        kern_modules=tuple(sorted(acc.kern_mods)),
    )


def render_enriched_dossier_markdown(dossier: SkuDossier, overlay: SkuOntologyOverlay) -> str:
    """Combine the governed ``SkuDossier`` Markdown sheet with its ontological overlay."""
    return render_dossier_markdown(dossier).rstrip() + "\n" + overlay.render_markdown()
