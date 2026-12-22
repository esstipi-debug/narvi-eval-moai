"""Supply Chain Management (SCM) formal ontology layer over knowledge/scm-books.

Additive, read-only, stdlib-only TBox + deterministic node classifier + curated
causal/trade-off/assumption backbone + Kern code & NARVI bridges.

Never mutates knowledge/scm-books/graph.json (whose exact node/link/work counts
are locked by tests/test_l3_source_inventory.py). Instead, provides:
  1. A closed 9-class SCM taxonomy partitioning 100% of graph.json nodes.
  2. An 8-predicate relational algebra (CAUSES, MITIGATES, MEASURES,
     TRADES_OFF_WITH, ASSUMES, USES_METHOD, PART_OF, IMPLEMENTED_IN_KERN).
  3. A 3-predicate bridge to the NARVI architecture/deployment ontology.
  4. Formal closed-world validation (cycles, domain/range, symmetric trade-offs,
     dangling references, missing Kern modules, missing NARVI IDs).
  5. Read-only deductive queries (ScmOntology.diagnose, tradeoffs, mitigations_for
     with PART_OF+ inheritance, assumptions_of, narvi_links).
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCM_ONTOLOGY_VERSION = "1.0"

SCM_CLASSES: frozenset[str] = frozenset({
    "Pathology",
    "Metric",
    "MethodModel",
    "DecisionLever",
    "ResourceConstraint",
    "Role",
    "CaseEntity",
    "SourceWork",
    "ArtifactOrNote",
})

SCM_DOMAIN_CLASSES: frozenset[str] = frozenset({
    "Pathology",
    "Metric",
    "MethodModel",
    "DecisionLever",
    "ResourceConstraint",
    "Role",
    "CaseEntity",
})

SCM_HIERARCHY_CLASSES: frozenset[str] = frozenset({
    "Pathology",
    "Metric",
    "MethodModel",
    "DecisionLever",
    "ResourceConstraint",
    "Role",
})

SCM_CATALOG: dict[str, set[tuple[str, str]]] = {
    "CAUSES": {
        ("Pathology", "Pathology"),
        ("ResourceConstraint", "Pathology"),
        ("DecisionLever", "Pathology"),
    },
    "MITIGATES": {
        ("DecisionLever", "Pathology"),
        ("MethodModel", "Pathology"),
    },
    "MEASURES": {
        ("Metric", "Pathology"),
        ("Metric", "DecisionLever"),
        ("Metric", "ResourceConstraint"),
        ("Metric", "MethodModel"),
    },
    "TRADES_OFF_WITH": {
        (a, b)
        for a in ("DecisionLever", "MethodModel", "Metric")
        for b in ("DecisionLever", "MethodModel", "Metric")
    },
    "ASSUMES": {
        (a, b)
        for a in ("MethodModel", "DecisionLever")
        for b in ("Metric", "ResourceConstraint", "Pathology")
    },
    "USES_METHOD": {
        ("DecisionLever", "MethodModel"),
        ("Role", "MethodModel"),
        ("Role", "DecisionLever"),
    },
    "PART_OF": {(c, c) for c in SCM_HIERARCHY_CLASSES},
}

SCM_IMPLEMENTABLE_CLASSES: frozenset[str] = frozenset({
    "MethodModel",
    "DecisionLever",
    "Metric",
    "Pathology",
    "ResourceConstraint",
})

NARVI_BRIDGE_RELATIONS: frozenset[str] = frozenset({
    "GROUNDS_IN_THEORY",
    "EXPOSES_DEPLOYMENT_CHASM",
    "CONSTRAINED_BY_NARVI_LAW",
})


# ── Curated SCM Backbone (all IDs verified against knowledge/scm-books/graph.json) ──

CURATED_CLASSES: dict[str, str] = {
    # Pathologies (failure modes, disruptions, variance traps)
    "knowledge::bullwhip_effect": "Pathology",
    "knowledge::stockout": "Pathology",
    "knowledge::intermittent_demand": "Pathology",
    "knowledge::forecast_error": "Pathology",
    "knowledge::supply_chain_disruption": "Pathology",
    "knowledge::supply_chain_risk": "Pathology",
    "knowledge::supply_chain_vulnerability": "Pathology",
    "knowledge::port_congestion": "Pathology",
    "knowledge::single_sourcing_risk": "Pathology",
    "knowledge::sub_tier_supplier_risk": "Pathology",
    "knowledge::price_war": "Pathology",
    "knowledge::expected_overstock": "Pathology",
    "knowledge::ppe_shortage": "Pathology",
    "knowledge::authenticity_and_vulnerability": "Pathology",
    "knowledge::resource_risk": "Pathology",

    # Metrics (KPIs, ratios, error measures, financial indicators)
    "knowledge::fill_rate": "Metric",
    "knowledge::service_level": "Metric",
    "knowledge::product_availability": "Metric",
    "knowledge::perfect_order": "Metric",
    "knowledge::vollmann_inventory_turnover": "Metric",
    "knowledge::mean_absolute_error": "Metric",
    "knowledge::mean_absolute_percentage_error": "Metric",
    "knowledge::lead_time": "Metric",
    "knowledge::lead_time_demand": "Metric",
    "knowledge::inventory_record_accuracy": "Metric",
    "knowledge::cash_conversion_cycle": "Metric",
    "knowledge::working_capital": "Metric",
    "knowledge::working_capital_efficiency": "Metric",
    "knowledge::cost_to_serve": "Metric",
    "knowledge::landed_cost": "Metric",
    "knowledge::total_cost_analysis": "Metric",
    "knowledge::price_elasticity_of_demand": "Metric",

    # MethodModels (mathematical & formal planning/pricing models)
    "knowledge::economic_order_quantity": "MethodModel",
    "knowledge::newsvendor_model": "MethodModel",
    "knowledge::generalized_newsvendor_problem": "MethodModel",
    "knowledge::safety_stock": "MethodModel",
    "knowledge::safety_inventory": "MethodModel",
    "knowledge::reorder_point": "MethodModel",
    "knowledge::periodic_review_policy": "MethodModel",
    "knowledge::continuous_review": "MethodModel",
    "knowledge::crostons_method": "MethodModel",
    "knowledge::sbc_classification": "MethodModel",
    "knowledge::single_exponential_smoothing": "MethodModel",
    "cohen-dai-ai-in-supply-chains::ch16lee_arima": "MethodModel",
    "knowledge::kingman_ggc": "MethodModel",
    "knowledge::mm1_queue": "MethodModel",
    "knowledge::drum_buffer_rope": "MethodModel",
    "knowledge::theory_of_constraints": "MethodModel",
    "knowledge::material_requirements_planning": "MethodModel",
    "knowledge::abc_classification": "MethodModel",
    "knowledge::kraljic_matrix": "MethodModel",
    "knowledge::multinomial_logit_model": "MethodModel",
    "knowledge::littlewood_rule": "MethodModel",
    "knowledge::vollmann_available_to_promise": "MethodModel",
    "knowledge::vollmann_finite_scheduling": "MethodModel",
    "knowledge::vollmann_drp": "MethodModel",
    "knowledge::vollmann_mps": "MethodModel",

    # DecisionLevers (strategic & operational levers, governance policies)
    "knowledge::postponement": "DecisionLever",
    "knowledge::just_in_time": "DecisionLever",
    "knowledge::jit_vs_jic": "DecisionLever",
    "knowledge::lean": "DecisionLever",
    "knowledge::six_sigma": "DecisionLever",
    "knowledge::kanban": "DecisionLever",
    "knowledge::dual_sourcing": "DecisionLever",
    "knowledge::single_sourcing": "DecisionLever",
    "knowledge::nearshoring": "DecisionLever",
    "knowledge::offshoring": "DecisionLever",
    "knowledge::outsourcing": "DecisionLever",
    "knowledge::sales_and_operations_planning": "DecisionLever",
    "knowledge::aggregate_planning": "DecisionLever",
    "knowledge::capacity_planning": "DecisionLever",
    "knowledge::demand_forecasting": "DecisionLever",
    "knowledge::demand_driven_forecasting": "DecisionLever",
    "knowledge::distribution_network_design": "DecisionLever",
    "knowledge::network_design": "DecisionLever",
    "knowledge::vendor_managed_inventory": "DecisionLever",
    "knowledge::cpfr": "DecisionLever",
    "knowledge::quick_response": "DecisionLever",
    "knowledge::dynamic_pricing": "DecisionLever",
    "knowledge::markdown_pricing": "DecisionLever",
    "knowledge::revenue_management": "DecisionLever",
    "knowledge::reverse_logistics": "DecisionLever",
    "knowledge::supply_chain_resilience": "DecisionLever",
    "knowledge::supply_chain_agility": "DecisionLever",
    "knowledge::supply_chain_flexibility": "DecisionLever",
    "knowledge::supply_chain_visibility": "DecisionLever",
    "knowledge::end_to_end_visibility": "DecisionLever",
    "knowledge::supply_chain_finance": "DecisionLever",
    "knowledge::supply_chain_strategy": "DecisionLever",
    "knowledge::supply_chain_collaboration": "DecisionLever",
    "knowledge::supplier_risk_tower": "DecisionLever",
    "knowledge::procurement": "DecisionLever",
    "knowledge::sustainable_procurement": "DecisionLever",
    "knowledge::sustainability": "DecisionLever",
    "knowledge::sales_incentive_alignment": "DecisionLever",
    "knowledge::judgmental_adjustment": "DecisionLever",
    "knowledge::three_tier_reserve": "DecisionLever",
    "kernatlasgraphify_kern_atlas_sombreros_scm_cycle_count": "DecisionLever",
    "knowledge::supply_chain_orchestration": "DecisionLever",
    "knowledge::demand_management": "DecisionLever",
    "knowledge::mass_customisation": "DecisionLever",
    "knowledge::agile_supply_chain": "DecisionLever",
    "knowledge::supply_chain_integration": "DecisionLever",
    "knowledge::supplier_relationship_management": "DecisionLever",
    "knowledge::multi_tier_visibility": "DecisionLever",
    "knowledge::supplier_partnerships": "DecisionLever",
    "knowledge::redundancy": "DecisionLever",
    "knowledge::change_management": "DecisionLever",
    "knowledge::building_trust": "DecisionLever",
    "knowledge::product_recovery_management": "DecisionLever",
    "knowledge::waste_hierarchy": "DecisionLever",
    "knowledge::ivanov_intermodal_transportation": "DecisionLever",
    "knowledge::vollmann_tightly_coupled_jit": "Pathology",
    "knowledge::carbon_footprint": "Metric",
    "knowledge::customer_service": "Metric",
    "knowledge::economies_of_scale": "Metric",
    "knowledge::decision_analysis": "MethodModel",
    "knowledge::facility_location": "MethodModel",
    "knowledge::process_analysis": "MethodModel",
    "knowledge::transfer_pricing": "MethodModel",

    # ResourceConstraints (physical nodes, bottlenecks, decoupling points, batches)
    "knowledge::bottleneck": "ResourceConstraint",
    "knowledge::decoupling_point": "ResourceConstraint",
    "knowledge::ivanov_order_penetration_point": "ResourceConstraint",
    "knowledge::push_pull_view": "ResourceConstraint",
    "knowledge::perishable_asset": "ResourceConstraint",
    "knowledge::warehouse_location": "ResourceConstraint",
    "knowledge::vollmann_work_center": "ResourceConstraint",
    "knowledge::vollmann_process_batch": "ResourceConstraint",
    "knowledge::vollmann_transfer_batch": "ResourceConstraint",
    "knowledge::vollmann_erp": "ResourceConstraint",
    "knowledge::vollmann_cycle_stock": "ResourceConstraint",
    "knowledge::vollmann_transit_stock": "ResourceConstraint",
    "knowledge::vollmann_anticipation_stock": "ResourceConstraint",

    # Roles (24 roles from KERN_ATLAS_SOMBREROS_SCM)
    "kernatlasgraphify_kern_atlas_sombreros_scm_demand_planner": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_inventory_planner": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_sop_manager_director": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_buyer_tactico": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_category_manager": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_sourcing_manager": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_cpo": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_production_planner_make": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_plant_manager": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_continuous_improvement_manager": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_logistics_manager": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_warehouse_dc_manager": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_transportation_manager": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_distribution_manager": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_returns_manager": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_reverse_logistics_manager": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_circular_economy_manager": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_supply_chain_risk_manager": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_quality_manager": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_trade_compliance_officer": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_pricing_revenue_manager": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_csco": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_asq_cmq_oe": "Role",
    "kernatlasgraphify_kern_atlas_sombreros_scm_pecb_iso31000": "Role",

    # CaseEntities
    "knowledge::covid19_supply_chain_disruption": "CaseEntity",
    "knowledge::modum_io_blockchain_cold_chain": "CaseEntity",

    # Verticals (Cold-Chain, Healthcare/Pharma, MRO, Omnichannel Retail)
    "knowledge::cold_chain_condition_monitoring": "DecisionLever",
    "knowledge::shelf_life": "ResourceConstraint",
    "knowledge::expired_stockpile_inventory": "Pathology",
    "knowledge::spoilage_and_spill": "Pathology",
    "knowledge::obsolescence_cost": "Metric",
    "knowledge::predictive_maintenance": "DecisionLever",
    "knowledge::vollmann_tpm": "DecisionLever",
    "knowledge::medical_supply_chain_resilience": "DecisionLever",
    "knowledge::pharmaceutical_supply_chain": "ResourceConstraint",
    "knowledge::omnichannel_fulfillment": "DecisionLever",
    "knowledge::omnichannel_retailing": "DecisionLever",

    # Sociotechnical & Tight Coupling
    "knowledge::normal_accident_theory": "MethodModel",
    "knowledge::bounded_rationality": "Pathology",
    "knowledge::adverse_selection": "Pathology",
    "knowledge::vollmann_pokayoke": "DecisionLever",

    # Classic SCM, Optimization & ML Methods
    "knowledge::vollmann_smed": "DecisionLever",
    "knowledge::vollmann_edd": "MethodModel",
    "knowledge::vollmann_gantt_chart": "MethodModel",
    "knowledge::vollmann_mixed_integer_programming": "MethodModel",
    "knowledge::vollmann_rop": "MethodModel",
    "knowledge::vollmann_toc": "MethodModel",
    "knowledge::ivanov_cross_docking": "DecisionLever",
    "knowledge::ivanov_milk_run": "DecisionLever",
    "knowledge::ivanov_transshipment": "DecisionLever",
    "knowledge::just_in_sequence": "DecisionLever",
    "knowledge::ivanov_branch_and_bound": "MethodModel",
    "knowledge::k_fold_cross_validation": "MethodModel",
    "knowledge::random_forest": "MethodModel",
    "knowledge::adaptive_boosting": "MethodModel",
    "knowledge::servqual": "Metric",
    "knowledge::scale_invariant_intraday_exposure_recovery": "MethodModel",
    "knowledge::kaplan_meier_lead_time_survival": "MethodModel",
    "knowledge::damped_weighted_inventory_position": "MethodModel",

    # Kern Launch Boundaries
    "kernlanzamiento_frontera_odoo_online": "ResourceConstraint",
    "kernlanzamiento_frontera_plazo_shopify": "ResourceConstraint",
}

_KERN_CAPABILITY_PREFIX = "kernatlasgraphify_kern_atlas_sombreros_scm_"

_KERN_CAPABILITY_CLASSES: dict[str, str] = {
    "abc_xyz": "MethodModel",
    "dea": "MethodModel",
    "mcdm": "MethodModel",
    "multi_echelon": "MethodModel",
    "learning_curve": "MethodModel",
    "whatif": "MethodModel",
    "slotting_affinity": "MethodModel",
    "earned_value": "MethodModel",
    "financial_kpis": "Metric",
    "data_quality": "Metric",
    "supplier_scorecard": "Metric",
    "working_capital": "Metric",
    "writeback": "DecisionLever",
    "autonomy": "DecisionLever",
    "autonomy_promotion": "DecisionLever",
    "liquidation": "DecisionLever",
    "liquidation_calendar": "DecisionLever",
    "reconciliation": "DecisionLever",
    "sop": "DecisionLever",
    "pricing_guardrails": "DecisionLever",
    "pricing_intel": "DecisionLever",
    "logistics_routing": "DecisionLever",
    "logistics_modes": "DecisionLever",
    "decision_support": "DecisionLever",
    "inventory_optimization": "DecisionLever",
    "leadership_chain": "DecisionLever",
    "scm_agent_orchestrator": "DecisionLever",
    "excess_obsolete": "Pathology",
    "space": "ResourceConstraint",
    "audit_evidence": "ArtifactOrNote",
}

_ARTIFACT_NODE_RE = re.compile(
    r"(^reminder::|(?:^|_)(?:asq|cips|cscmp|ibf|informs|iscea|iwla|ncbfaa|rims|afp|cilt|iassc)_|iso[_ ]10013)",
    re.IGNORECASE,
)

_CASE_ENTITY_TITLE_RE = re.compile(
    r"(?<![a-z0-9])(?:airbus|aldi|seven[-_ ]eleven|abbott|homeplus|eads|"
    r"bavarian[-_ ]wood|deichmann|niedersachsen(?:park)?|otlg|lawn[-_ ]king|"
    r"ross[-_ ]products|supplyon|airsupply|boostaerospace)(?![a-z0-9])",
    re.IGNORECASE,
)


_RULE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "Role",
        re.compile(
            r"\b(manager|director|officer|planner|buyer|comprador|chief|csco|cpo|"
            r"leader|leadership|steward|auditor|supervisor|operator|engineer|team|committee|"
            r"board|regulator|executive|ceo|cfo|coo|vp|owner|analyst|talent|people|"
            r"mindset|culture|champion|sponsor|stakeholder|workforce|staff|crew|human)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "CaseEntity",
        re.compile(
            r"\b(case|company|corp|inc\.|gmbh|tesla|adidas|walmart|amazon|toyota|"
            r"apple|zara|dell|boeing|barilla|procter|nokia|ericsson|honda|ikea|"
            r"samsung|covid-19|pandemic|ever given|fukushima|suez|brazos|maersk|"
            r"nvidia|openai|tsmc|asml|microsoft|mckinsey|haier|deepseek|chatgpt|"
            r"ascm|gartner|sap|oracle|epic|cerner|navis|cisco|intel|google|meta|"
            r"alibaba|jd\.com|shein|unicorns?|wall street)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Pathology",
        re.compile(
            r"\b(risk|disruption|shortage|stockout|bullwhip|error|bias|failure|"
            r"delay|congestion|bottleneck|vulnerability|uncertainty|variability|"
            r"variance|volatility|overstock|obsolescence|shrinkage|phantom|"
            r"leakage|gaming|war|collapse|decay|spoilage|damage|defect|crisis|"
            r"shock|hazard|distortion|censorship|bypass|drift|gap|brecha|falla|"
            r"quiebre|merma|atraso|churn|loss|penalty|problem|effect|cause|"
            r"seasonal|seasonality|inflation|tariff|sanction|cyber|attack|fraud|"
            r"theft|waste|scrap|rework|downtime|starvation|backorder|backlog|"
            r"understock|mismatch|silo|friction|conflict|resistance|fatigue|"
            r"burnout|overfitting|hallucination)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Metric",
        re.compile(
            r"\b(rate|ratio|index|score|scorecard|benchmark|kpi|metric|accuracy|"
            r"turnover|cycle|time|cost|margin|revenue|profit|roi|roa|working capital|"
            r"cash|ebit|ebitda|gmroi|mape|smape|mae|mse|rmse|mad|otif|otd|dpo|dso|dio|"
            r"fill|fill rate|service level|elasticity|utilization|throughput|availability|"
            r"yield|capacity factor|sla|percentile|quantile|pinball|value|price|"
            r"demand|level|growth|efficiency|productivity|footprint|emissions|carbon|"
            r"payback|npv|irr)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "MethodModel",
        re.compile(
            r"\b(model|method|algorithm|formula|equation|theorem|law|rule|"
            r"heuristic|regression|arima|ets|croston|newsvendor|eoq|kingman|"
            r"markov|mdp|reinforcement learning|neural|lstm|prophet|xgboost|"
            r"optimization|milp|lp|linear programming|stochastic|simulation|"
            r"monte carlo|bayesian|kalman|clustering|classification|kraljic|abc|sbc|min-?t|"
            r"decomposition|smoothing|queue|queuing|m/m/1|g/g/c|logit|matrix|"
            r"knapsack|branch and bound|dynamic programming|game theory|stackelberg|"
            r"llm|large language|generative ai|genai|fine-?tuning|in-context|"
            r"foundation model|lasso|picard|digital twin|prediction|forecast|forecasting|"
            r"analysis|analytics|learning|ml|machine learning|ai|statistical|"
            r"econometric|time series|causal|scoring|indexation|differentiable|agent)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "ResourceConstraint",
        re.compile(
            r"\b(warehouse|facility|plant|factory|port|terminal|dock|truck|"
            r"fleet|vessel|container|shelf|pallet|inventory|stock|buffer|"
            r"capacity|resource|constraint|machine|work center|batch|moq|"
            r"supplier|vendor|carrier|lane|corridor|route|network|node|"
            r"echelon|tier|hub|spoke|decoupling point|order penetration|"
            r"perishable|cold chain|data center|gpu|packaging|lithography|"
            r"erp|wms|tms|mes|platform|system|order|freight|transport|"
            r"transportation|distribution|manufacturing|production|product|"
            r"market|energy|power|grid|equipment|asset|material|sku|store|"
            r"channel|retail|site)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "DecisionLever",
        re.compile(
            r"\b(strategy|policy|planning|scheduling|sourcing|procurement|"
            r"purchasing|replenishment|allocation|pricing|markdown|postponement|"
            r"jit|just-in-time|lean|six sigma|kanban|kaizen|tqm|cpfr|vmi|s&op|"
            r"mrp|drp|mps|atp|dbr|drum-buffer-rope|outsourcing|offshoring|"
            r"nearshoring|reshoring|collaboration|visibility|agility|"
            r"flexibility|resilience|sustainability|reverse logistics|control|"
            r"governance|staging|audit|review|segmentation|assortment|"
            r"consolidation|hedging|contract|incentive|design|management|"
            r"execution|monitoring|triage|override|quarantine|cycle count|"
            r"process|processes|transformation|operations|driven|continuous|"
            r"cross-functional|integration|orchestration|purpose|responsibility|"
            r"trust|transparency|change|empowerment|partnership|thinking|"
            r"framework|program|roadmap|initiative|recovery|circular)\b",
            re.IGNORECASE,
        ),
    ),
)


_EXTRA_PATHO_RE = re.compile(
    r"\b(blank / lost sailing|information sharing|breakdown of)\b",
    re.IGNORECASE,
)

_EXTRA_METHOD_RE = re.compile(
    r"\b(extremely randomized trees|reformulation-linearization|integer encoding|"
    r"correlogram|correlation coefficient|validation set|post hoc|population adjustment|"
    r"horizontal loading|vertical loading|backflushing|deduct point|implosion|explosion|"
    r"final assembly schedule|dispatch list|dynamic due dates|repetitive lots|weekly wash)\b",
    re.IGNORECASE,
)

_EXTRA_RESOURCE_RE = re.compile(
    r"\b(electronic data interchange|edi|containerization|food and agri-food|supply chain flows|"
    r"letter of credit|trade credit insurance|early payment discount|receivables financing|"
    r"volume-based discount|push-pull view|strategic business units)\b",
    re.IGNORECASE,
)


def classify_node(node: dict[str, Any]) -> tuple[str, str]:
    """Deterministically assign (scm_class, method) to any graph.json node."""
    nid = node.get("id", "")
    if nid in CURATED_CLASSES:
        return CURATED_CLASSES[nid], "curated"

    ft = node.get("file_type")
    if ft in ("paper", "document"):
        return "SourceWork", "file_type"
    if ft in ("code", "rationale", "contradiction"):
        return "ArtifactOrNote", "file_type"

    label = node.get("label", "")
    if _ARTIFACT_NODE_RE.search(nid) or _ARTIFACT_NODE_RE.search(label):
        return "ArtifactOrNote", "rule"

    if nid.startswith(_KERN_CAPABILITY_PREFIX):
        slug = nid[len(_KERN_CAPABILITY_PREFIX) :]
        if slug in _KERN_CAPABILITY_CLASSES:
            return _KERN_CAPABILITY_CLASSES[slug], "rule"

    title_text = f"{label} {nid}"
    if _CASE_ENTITY_TITLE_RE.search(title_text):
        return "CaseEntity", "rule"

    text = f"{title_text} {node.get('rationale') or ''}"
    for cls, pattern in _RULE_PATTERNS:
        if pattern.search(text):
            return cls, "rule"
    if _EXTRA_PATHO_RE.search(text):
        return "Pathology", "rule"
    if _EXTRA_METHOD_RE.search(text):
        return "MethodModel", "rule"
    if _EXTRA_RESOURCE_RE.search(text):
        return "ResourceConstraint", "rule"
    return "DecisionLever", "fallback_lever"


def _edge(
    source: str,
    relation: str,
    target: str,
    rationale: str = "",
) -> dict[str, str]:
    out = {"source": source, "relation": relation, "target": target}
    if rationale:
        out["rationale"] = rationale
    return out


CURATED_EDGES: tuple[dict[str, str], ...] = (
    # ── PART_OF (same-class strict DAG for inheritance) ──
    _edge("knowledge::port_congestion", "PART_OF", "knowledge::supply_chain_disruption"),
    _edge("knowledge::single_sourcing_risk", "PART_OF", "knowledge::supply_chain_risk"),
    _edge("knowledge::sub_tier_supplier_risk", "PART_OF", "knowledge::supply_chain_risk"),
    _edge("knowledge::ppe_shortage", "PART_OF", "knowledge::stockout"),
    _edge("knowledge::safety_inventory", "PART_OF", "knowledge::safety_stock"),
    _edge("knowledge::continuous_review", "PART_OF", "knowledge::reorder_point"),
    _edge("knowledge::periodic_review_policy", "PART_OF", "knowledge::reorder_point"),
    _edge("knowledge::end_to_end_visibility", "PART_OF", "knowledge::supply_chain_visibility"),
    _edge("knowledge::multi_tier_visibility", "PART_OF", "knowledge::supply_chain_visibility"),
    _edge("knowledge::supply_chain_agility", "PART_OF", "knowledge::supply_chain_resilience"),
    _edge("knowledge::supply_chain_flexibility", "PART_OF", "knowledge::supply_chain_resilience"),
    _edge("knowledge::agile_supply_chain", "PART_OF", "knowledge::supply_chain_agility"),
    _edge("knowledge::supplier_partnerships", "PART_OF", "knowledge::supplier_relationship_management"),
    _edge("knowledge::product_recovery_management", "PART_OF", "knowledge::reverse_logistics"),
    _edge("knowledge::waste_hierarchy", "PART_OF", "knowledge::sustainability"),
    _edge("knowledge::vollmann_tightly_coupled_jit", "PART_OF", "knowledge::supply_chain_vulnerability"),
    _edge("knowledge::markdown_pricing", "PART_OF", "knowledge::dynamic_pricing"),
    _edge("knowledge::lead_time_demand", "PART_OF", "knowledge::lead_time"),

    # ── CAUSES (acyclic causal chains) ──
    _edge("knowledge::forecast_error", "CAUSES", "knowledge::bullwhip_effect", "Forecast bias amplifies order swings upstream."),
    _edge("knowledge::judgmental_adjustment", "CAUSES", "knowledge::bullwhip_effect", "Unstructured manual overrides distort demand signals."),
    _edge("knowledge::vollmann_process_batch", "CAUSES", "knowledge::bullwhip_effect", "Large order batching creates artificial demand spikes."),
    _edge("knowledge::price_war", "CAUSES", "knowledge::bullwhip_effect", "Promotional price swings trigger forward buying."),
    _edge("knowledge::bullwhip_effect", "CAUSES", "knowledge::stockout", "Upstream oscillation leaves downstream nodes dry during troughs."),
    _edge("knowledge::bullwhip_effect", "CAUSES", "knowledge::expected_overstock", "Upstream oscillation leaves excess inventory after demand peaks."),
    _edge("knowledge::single_sourcing_risk", "CAUSES", "knowledge::supply_chain_vulnerability", "Zero backup suppliers turns single-point failure into systemic exposure."),
    _edge("knowledge::sub_tier_supplier_risk", "CAUSES", "knowledge::supply_chain_disruption", "Hidden tier-2/tier-3 failures cascade unexpectedly."),
    _edge("knowledge::port_congestion", "CAUSES", "knowledge::stockout", "Transit delays starve downstream safety buffers."),
    _edge("knowledge::intermittent_demand", "CAUSES", "knowledge::forecast_error", "Lumpy zero-heavy series break standard smoothing models."),
    _edge("knowledge::bottleneck", "CAUSES", "knowledge::port_congestion", "Constrained throughput builds exponential waiting queues."),
    _edge("knowledge::offshoring", "CAUSES", "knowledge::sub_tier_supplier_risk", "Long multi-tier chains reduce visibility and lengthen recovery."),
    _edge("knowledge::single_sourcing", "CAUSES", "knowledge::single_sourcing_risk", "Consolidating to one supplier creates single-point failure."),
    _edge("knowledge::supply_chain_disruption", "CAUSES", "knowledge::stockout", "Supply shocks interrupt replenishment flows."),
    _edge("knowledge::vollmann_tightly_coupled_jit", "CAUSES", "knowledge::supply_chain_disruption", "Zero-slack sequential coupling propagates local stops system-wide."),
    _edge("knowledge::vollmann_erp", "CAUSES", "knowledge::forecast_error", "Stale ERP master data and unrecorded floor transactions corrupt demand/stock inputs."),

    # ── MITIGATES (DecisionLever / MethodModel -> Pathology) ──
    _edge("knowledge::vendor_managed_inventory", "MITIGATES", "knowledge::bullwhip_effect", "Centralizes downstream consumption signals at supplier."),
    _edge("knowledge::cpfr", "MITIGATES", "knowledge::bullwhip_effect", "Shared forecasts dampen multi-echelon amplification."),
    _edge("knowledge::postponement", "MITIGATES", "knowledge::bullwhip_effect", "Delays SKU differentiation until real demand is observed."),
    _edge("knowledge::end_to_end_visibility", "MITIGATES", "knowledge::bullwhip_effect", "Replaces distorted orders with actual point-of-sale demand."),
    _edge("knowledge::supply_chain_orchestration", "MITIGATES", "knowledge::bullwhip_effect", "Synchronizes multi-echelon orders against true consumption."),
    _edge("knowledge::drum_buffer_rope", "MITIGATES", "knowledge::bullwhip_effect", "Paces releases to the system bottleneck instead of local forecasts."),
    _edge("knowledge::sales_and_operations_planning", "MITIGATES", "knowledge::bullwhip_effect", "Aligns commercial promos with supply capacity."),
    _edge("knowledge::safety_stock", "MITIGATES", "knowledge::stockout", "Absorbs demand and lead-time variance during replenishment."),
    _edge("knowledge::dual_sourcing", "MITIGATES", "knowledge::single_sourcing_risk", "Splits volume across independent suppliers."),
    _edge("knowledge::dual_sourcing", "MITIGATES", "knowledge::supply_chain_disruption", "Provides immediate switchover capacity when primary fails."),
    _edge("knowledge::three_tier_reserve", "MITIGATES", "knowledge::supply_chain_disruption", "Maintains inventory, capacity, and capability reserves."),
    _edge("knowledge::redundancy", "MITIGATES", "knowledge::supply_chain_disruption", "Provides buffer capacity and backup inventory against shocks."),
    _edge("knowledge::nearshoring", "MITIGATES", "knowledge::supply_chain_disruption", "Shortens transit lanes and customs exposure."),
    _edge("knowledge::supply_chain_resilience", "MITIGATES", "knowledge::supply_chain_disruption", "Absorbs and recovers from structural shocks."),
    _edge("knowledge::crostons_method", "MITIGATES", "knowledge::intermittent_demand", "Separates inter-arrival interval from non-zero demand size."),
    _edge("knowledge::sbc_classification", "MITIGATES", "knowledge::intermittent_demand", "Routes erratic/lumpy items to intermittent-specific estimators."),
    _edge("knowledge::kingman_ggc", "MITIGATES", "knowledge::port_congestion", "Quantifies nonlinear queue explosion near high utilization."),
    _edge("kernatlasgraphify_kern_atlas_sombreros_scm_cycle_count", "MITIGATES", "knowledge::forecast_error", "Restores physical stock truth feeding replenishment plans."),
    _edge("knowledge::demand_management", "MITIGATES", "knowledge::forecast_error", "Separates baseline demand signal from promotional shaping."),
    _edge("knowledge::markdown_pricing", "MITIGATES", "knowledge::expected_overstock", "Clears slow or aging stock before obsolescence."),
    _edge("knowledge::supplier_risk_tower", "MITIGATES", "knowledge::sub_tier_supplier_risk", "Monitors multi-tier vendor failure signals early."),
    _edge("knowledge::multi_tier_visibility", "MITIGATES", "knowledge::sub_tier_supplier_risk", "Exposes upstream tier-2/tier-3 bottlenecks before disruption."),
    _edge("knowledge::supplier_relationship_management", "MITIGATES", "knowledge::single_sourcing_risk", "Formalizes dual-source contingency and supplier health audits."),
    _edge("knowledge::product_recovery_management", "MITIGATES", "knowledge::resource_risk", "Recovers scarce materials through structured return loops."),
    _edge("knowledge::building_trust", "MITIGATES", "knowledge::supply_chain_vulnerability", "Encourages early reporting of floor anomalies without blame."),
    _edge("knowledge::change_management", "MITIGATES", "knowledge::supply_chain_vulnerability", "Aligns frontline adoption so new controls are not bypassed."),
    _edge("knowledge::sales_incentive_alignment", "MITIGATES", "knowledge::price_war", "Removes end-of-quarter volume dumping incentives."),

    # ── MEASURES (Metric -> Pathology / DecisionLever / ResourceConstraint / MethodModel) ──
    _edge("knowledge::fill_rate", "MEASURES", "knowledge::stockout", "Share of demand fulfilled immediately from on-hand stock."),
    _edge("knowledge::service_level", "MEASURES", "knowledge::stockout", "Cycle probability of avoiding stockout."),
    _edge("knowledge::product_availability", "MEASURES", "knowledge::stockout", "Physical shelf availability against demand."),
    _edge("knowledge::customer_service", "MEASURES", "knowledge::stockout", "Downstream delivery reliability experienced by the customer."),
    _edge("knowledge::perfect_order", "MEASURES", "knowledge::supply_chain_disruption", "End-to-end OTIF and damage-free delivery reliability."),
    _edge("knowledge::mean_absolute_error", "MEASURES", "knowledge::forecast_error", "Average absolute forecast deviation in units."),
    _edge("knowledge::mean_absolute_percentage_error", "MEASURES", "knowledge::forecast_error", "Relative forecast deviation percentage."),
    _edge("knowledge::vollmann_inventory_turnover", "MEASURES", "knowledge::expected_overstock", "Velocity of inventory consumption vs average holding."),
    _edge("knowledge::inventory_record_accuracy", "MEASURES", "knowledge::material_requirements_planning", "Alignment between ERP ledger stock and physical count."),
    _edge("knowledge::cash_conversion_cycle", "MEASURES", "knowledge::supply_chain_finance", "Net days cash is tied in inventory and receivables."),
    _edge("knowledge::cash_conversion_cycle", "PART_OF", "knowledge::working_capital"),
    _edge("knowledge::cost_to_serve", "MEASURES", "knowledge::distribution_network_design", "True landed and handling cost per customer/channel."),
    _edge("knowledge::landed_cost", "MEASURES", "knowledge::offshoring", "Total purchase, freight, duty, and holding cost."),
    _edge("knowledge::economies_of_scale", "MEASURES", "knowledge::offshoring", "Unit cost compression from centralized high-volume runs."),
    _edge("knowledge::carbon_footprint", "MEASURES", "knowledge::sustainability", "Lifecycle CO2e impact across sourcing and freight lanes."),
    _edge("knowledge::lead_time", "MEASURES", "knowledge::bottleneck", "Elapsed replenishment/queue cycle across constrained nodes."),
    _edge("knowledge::price_elasticity_of_demand", "MEASURES", "knowledge::dynamic_pricing", "Demand sensitivity governing price changes."),

    # ── TRADES_OFF_WITH (Symmetric unordered pairs; requires non-empty rationale) ──
    _edge("knowledge::just_in_time", "TRADES_OFF_WITH", "knowledge::supply_chain_resilience", "Lean zero-buffer efficiency increases fragility to supply shocks."),
    _edge("knowledge::offshoring", "TRADES_OFF_WITH", "knowledge::supply_chain_resilience", "Lower unit labor cost comes with longer lead times and disruption exposure."),
    _edge("knowledge::single_sourcing", "TRADES_OFF_WITH", "knowledge::supply_chain_resilience", "Volume discount leverage increases single-point failure exposure."),
    _edge("knowledge::fill_rate", "TRADES_OFF_WITH", "knowledge::working_capital", "Higher immediate availability requires larger cash buffers tied in stock."),
    _edge("knowledge::service_level", "TRADES_OFF_WITH", "knowledge::working_capital", "Tail service-level targets drive nonlinear safety-stock cash lockup."),
    _edge("knowledge::economic_order_quantity", "TRADES_OFF_WITH", "knowledge::working_capital", "Larger cycle batches cut setup cost but tie up working capital."),
    _edge("knowledge::safety_stock", "TRADES_OFF_WITH", "knowledge::working_capital", "Protective stock buffers consume warehouse cash and space."),
    _edge("knowledge::redundancy", "TRADES_OFF_WITH", "knowledge::working_capital", "Holding redundant inventory/capacity reserves protects continuity at direct cash cost."),
    _edge("knowledge::nearshoring", "TRADES_OFF_WITH", "knowledge::landed_cost", "Shorter lead times and resilience often carry higher unit production cost."),
    _edge("knowledge::postponement", "TRADES_OFF_WITH", "knowledge::lead_time", "Late-stage customization reduces forecast error at the cost of final assembly time."),
    _edge("knowledge::dual_sourcing", "TRADES_OFF_WITH", "knowledge::total_cost_analysis", "Splitting orders protects continuity while sacrificing single-vendor scale."),
    _edge("knowledge::dynamic_pricing", "TRADES_OFF_WITH", "knowledge::price_elasticity_of_demand", "Aggressive price moves risk demand erosion and customer trust."),
    _edge("knowledge::mass_customisation", "TRADES_OFF_WITH", "knowledge::economies_of_scale", "Higher SKU variety satisfies demand while eroding batch production scale."),
    _edge("knowledge::ivanov_intermodal_transportation", "TRADES_OFF_WITH", "knowledge::lead_time", "Rail/sea intermodal lowers freight cost and carbon footprint at longer transit times."),
    _edge("knowledge::sustainability", "TRADES_OFF_WITH", "knowledge::landed_cost", "Decarbonized sourcing and circular recovery often carry higher short-term landed cost."),
    _edge("knowledge::supply_chain_integration", "TRADES_OFF_WITH", "knowledge::outsourcing", "Deep end-to-end integration trades off against flexible arm's-length outsourcing."),
    _edge("knowledge::transfer_pricing", "TRADES_OFF_WITH", "knowledge::total_cost_analysis", "Tax-driven internal transfer pricing can distort global landed-cost incentives."),

    # ── ASSUMES (Fragile preconditions; requires non-empty rationale) ──
    _edge("knowledge::material_requirements_planning", "ASSUMES", "knowledge::inventory_record_accuracy", "MRP netting collapses when ERP book stock diverges from physical count."),
    _edge("knowledge::material_requirements_planning", "ASSUMES", "knowledge::lead_time", "MRP assumes fixed deterministic lead times rather than queue-dependent delays."),
    _edge("knowledge::economic_order_quantity", "ASSUMES", "knowledge::inventory_record_accuracy", "EOQ triggers fail if on-hand inventory position is phantom or understated."),
    _edge("knowledge::economic_order_quantity", "ASSUMES", "knowledge::lead_time", "Classic EOQ assumes constant demand and zero lead-time variance."),
    _edge("knowledge::reorder_point", "ASSUMES", "knowledge::inventory_record_accuracy", "ROP replenishment fires falsely or too late when book != physical."),
    _edge("knowledge::supply_chain_orchestration", "ASSUMES", "knowledge::inventory_record_accuracy", "Cross-echelon orchestration fails if underlying ledger stock diverges from physical floor."),
    _edge("knowledge::demand_management", "ASSUMES", "knowledge::forecast_error", "Requires measuring baseline forecast error to separate signal from promotional noise."),
    _edge("knowledge::safety_stock", "ASSUMES", "knowledge::lead_time_demand", "Parametric safety stock assumes stationary LTD distribution."),
    _edge("knowledge::newsvendor_model", "ASSUMES", "knowledge::perishable_asset", "Single-period marginal trade-off assumes unsold stock salvages at loss."),
    _edge("knowledge::facility_location", "ASSUMES", "knowledge::warehouse_location", "Network optimization assumes candidate facility capacities and fixed costs are accurate."),
    _edge("knowledge::reverse_logistics", "ASSUMES", "knowledge::perishable_asset", "Recovery value decays rapidly with return cycle time and product obsolescence."),
    _edge("knowledge::just_in_time", "ASSUMES", "knowledge::port_congestion", "Assumes absence of port/transit congestion; stalls without buffer protection."),
    _edge("knowledge::crostons_method", "ASSUMES", "knowledge::intermittent_demand", "Designed specifically for sporadic demand with zero-heavy intervals."),
    _edge("knowledge::kingman_ggc", "ASSUMES", "knowledge::bottleneck", "Approximates queue explosion at capacity-constrained servers."),
    _edge("knowledge::drum_buffer_rope", "ASSUMES", "knowledge::bottleneck", "Requires identifying the true system constraint to place buffers before it."),
    _edge("knowledge::sales_and_operations_planning", "ASSUMES", "knowledge::bottleneck", "Consensus plans break if true system capacity bottlenecks are hidden."),

    # ── USES_METHOD (DecisionLever / Role -> MethodModel / DecisionLever) ──
    _edge("knowledge::demand_forecasting", "USES_METHOD", "knowledge::crostons_method"),
    _edge("knowledge::demand_forecasting", "USES_METHOD", "knowledge::single_exponential_smoothing"),
    _edge("knowledge::demand_forecasting", "USES_METHOD", "cohen-dai-ai-in-supply-chains::ch16lee_arima"),
    _edge("knowledge::capacity_planning", "USES_METHOD", "knowledge::kingman_ggc"),
    _edge("knowledge::capacity_planning", "USES_METHOD", "knowledge::theory_of_constraints"),
    _edge("knowledge::procurement", "USES_METHOD", "knowledge::kraljic_matrix"),
    _edge("knowledge::dynamic_pricing", "USES_METHOD", "knowledge::multinomial_logit_model"),
    _edge("knowledge::revenue_management", "USES_METHOD", "knowledge::littlewood_rule"),
    _edge("knowledge::sales_and_operations_planning", "USES_METHOD", "knowledge::vollmann_mps"),
    _edge("knowledge::supply_chain_strategy", "USES_METHOD", "knowledge::decision_analysis"),
    _edge("kernatlasgraphify_kern_atlas_sombreros_scm_demand_planner", "USES_METHOD", "knowledge::demand_forecasting"),
    _edge("kernatlasgraphify_kern_atlas_sombreros_scm_inventory_planner", "USES_METHOD", "knowledge::safety_stock"),
    _edge("kernatlasgraphify_kern_atlas_sombreros_scm_inventory_planner", "USES_METHOD", "knowledge::newsvendor_model"),
    _edge("kernatlasgraphify_kern_atlas_sombreros_scm_sourcing_manager", "USES_METHOD", "knowledge::kraljic_matrix"),
    _edge("kernatlasgraphify_kern_atlas_sombreros_scm_cpo", "USES_METHOD", "knowledge::supplier_relationship_management"),
    _edge("kernatlasgraphify_kern_atlas_sombreros_scm_csco", "USES_METHOD", "knowledge::supply_chain_orchestration"),
    _edge("kernatlasgraphify_kern_atlas_sombreros_scm_sop_manager_director", "USES_METHOD", "knowledge::sales_and_operations_planning"),
    _edge("kernatlasgraphify_kern_atlas_sombreros_scm_pricing_revenue_manager", "USES_METHOD", "knowledge::dynamic_pricing"),
    _edge("kernatlasgraphify_kern_atlas_sombreros_scm_supply_chain_risk_manager", "USES_METHOD", "knowledge::supply_chain_resilience"),
    _edge("kernatlasgraphify_kern_atlas_sombreros_scm_warehouse_dc_manager", "USES_METHOD", "kernatlasgraphify_kern_atlas_sombreros_scm_cycle_count"),
    _edge("kernatlasgraphify_kern_atlas_sombreros_scm_logistics_manager", "USES_METHOD", "knowledge::ivanov_intermodal_transportation"),
    _edge("kernatlasgraphify_kern_atlas_sombreros_scm_reverse_logistics_manager", "USES_METHOD", "knowledge::reverse_logistics"),
    _edge("kernatlasgraphify_kern_atlas_sombreros_scm_circular_economy_manager", "USES_METHOD", "knowledge::sustainability"),
    _edge("kernatlasgraphify_kern_atlas_sombreros_scm_plant_manager", "USES_METHOD", "knowledge::capacity_planning"),
    _edge("kernatlasgraphify_kern_atlas_sombreros_scm_distribution_manager", "USES_METHOD", "knowledge::distribution_network_design"),

    # ── Verticals: Cold-Chain & Perishables ──
    _edge("knowledge::perishable_asset", "CAUSES", "knowledge::spoilage_and_spill", "Thermal or dwell-time exposure turns perishable stock into spoilage and spill."),
    _edge("knowledge::shelf_life", "CAUSES", "knowledge::expired_stockpile_inventory", "Finite shelf-life expiration converts slow-moving stock into expired stockpile."),
    _edge("knowledge::obsolescence_cost", "MEASURES", "knowledge::spoilage_and_spill", "Quantifies financial loss from spoiled or damaged perishable inventory."),
    _edge("knowledge::obsolescence_cost", "MEASURES", "knowledge::expired_stockpile_inventory", "Quantifies write-off cost of expired stockpile inventory."),
    _edge("knowledge::cold_chain_condition_monitoring", "MITIGATES", "knowledge::spoilage_and_spill", "Real-time thermal telemetry triggers early intervention before spoilage threshold."),
    _edge("knowledge::cold_chain_condition_monitoring", "ASSUMES", "knowledge::shelf_life", "Condition monitoring depends on calibrated thermal kinetics and remaining shelf-life limits."),
    _edge("knowledge::newsvendor_model", "MITIGATES", "knowledge::expired_stockpile_inventory", "Balances overage expiry cost against underage stockout penalty in replenishment."),

    # ── Verticals: Maintenance/MRO, Healthcare & Omnichannel Retail ──
    _edge("knowledge::predictive_maintenance", "MITIGATES", "knowledge::supply_chain_disruption", "Detects equipment degradation before unplanned downtime stops supply flow."),
    _edge("knowledge::vollmann_tpm", "MITIGATES", "knowledge::supply_chain_disruption", "Preventive equipment stewardship reduces unexpected line stoppages."),
    _edge("knowledge::medical_supply_chain_resilience", "MITIGATES", "knowledge::ppe_shortage", "Diversified reserves and surge routing prevent critical PPE stockouts."),
    _edge("knowledge::medical_supply_chain_resilience", "MITIGATES", "knowledge::expired_stockpile_inventory", "Active stock rotation and regional pooling reduce medical stockpile expiry."),
    _edge("knowledge::omnichannel_fulfillment", "TRADES_OFF_WITH", "knowledge::working_capital", "Distributed retail inventory improves fulfillment speed at higher working capital and fragmentation cost."),
    _edge("knowledge::ivanov_cross_docking", "TRADES_OFF_WITH", "knowledge::safety_stock", "Cross-docking minimizes warehouse holding time but eliminates buffer cushion against upstream arrival variance."),

    # ── Sociotechnical & Tight Coupling ──
    _edge("knowledge::bounded_rationality", "CAUSES", "knowledge::forecast_error", "Cognitive limits and heuristic shortcuts introduce systematic planning bias."),
    _edge("knowledge::adverse_selection", "CAUSES", "knowledge::sub_tier_supplier_risk", "Hidden vendor quality/capacity weaknesses concentrate risk in lower tiers."),
    _edge("knowledge::normal_accident_theory", "ASSUMES", "knowledge::vollmann_tightly_coupled_jit", "Normal accident dynamics arise when interactive complexity meets tightly coupled zero-slack processes."),
    _edge("knowledge::vollmann_pokayoke", "MITIGATES", "knowledge::bounded_rationality", "Mistake-proofing constrains workflow errors without relying on perfect human attention."),
)


CURATED_KERN_IMPLEMENTATIONS: tuple[tuple[str, str], ...] = (
    ("knowledge::economic_order_quantity", "src/eoq.py"),
    ("knowledge::newsvendor_model", "src/newsvendor.py"),
    ("knowledge::generalized_newsvendor_problem", "src/newsvendor.py"),
    ("knowledge::safety_stock", "src/safety_stock.py"),
    ("knowledge::safety_inventory", "src/safety_stock.py"),
    ("knowledge::reorder_point", "src/policies.py"),
    ("knowledge::periodic_review_policy", "src/policies.py"),
    ("knowledge::continuous_review", "src/policies.py"),
    ("knowledge::fill_rate", "src/fill_rate.py"),
    ("knowledge::service_level", "src/fill_rate.py"),
    ("knowledge::kingman_ggc", "src/queuing.py"),
    ("knowledge::mm1_queue", "src/queuing.py"),
    ("knowledge::inventory_record_accuracy", "src/reconciliation.py"),
    ("kernatlasgraphify_kern_atlas_sombreros_scm_cycle_count", "src/cycle_count.py"),
    ("knowledge::cost_to_serve", "src/cost_to_serve.py"),
    ("knowledge::landed_cost", "src/landed_cost.py"),
    ("knowledge::working_capital", "src/working_capital.py"),
    ("knowledge::cash_conversion_cycle", "src/financial_kpis.py"),
    ("knowledge::abc_classification", "src/classification.py"),
    ("knowledge::capacity_planning", "src/capacity_planning.py"),
    ("knowledge::distribution_network_design", "src/network_design.py"),
    ("knowledge::network_design", "src/network_design.py"),
    ("knowledge::warehouse_location", "src/facility_location.py"),
    ("knowledge::dynamic_pricing", "src/price_optimizer.py"),
    ("knowledge::markdown_pricing", "src/liquidation.py"),
    ("knowledge::price_elasticity_of_demand", "src/elasticity_batch.py"),
    ("knowledge::sales_and_operations_planning", "src/sop.py"),
    ("knowledge::kanban", "src/kanban.py"),
    ("knowledge::reverse_logistics", "src/reverse_logistics.py"),
    ("knowledge::vollmann_available_to_promise", "src/atp_allocation.py"),
    ("knowledge::perishable_asset", "src/perishables.py"),
    ("knowledge::supply_chain_disruption", "src/disruption.py"),
    ("knowledge::supply_chain_risk", "src/risk.py"),
    ("knowledge::demand_forecasting", "src/forecasting.py"),
    ("knowledge::mean_absolute_error", "src/forecast_metrics.py"),
    ("knowledge::mean_absolute_percentage_error", "src/forecast_metrics.py"),
    ("knowledge::decoupling_point", "src/ddmrp_decoupling.py"),
    ("knowledge::expected_overstock", "src/excess_obsolete.py"),
    ("knowledge::supplier_risk_tower", "src/supplier_scorecard.py"),
    ("knowledge::cold_chain_condition_monitoring", "src/perishables.py"),
    ("knowledge::shelf_life", "src/perishables.py"),
    ("knowledge::spoilage_and_spill", "src/perishables.py"),
    ("knowledge::expired_stockpile_inventory", "src/perishables.py"),
    ("knowledge::expired_stockpile_inventory", "src/excess_obsolete.py"),
    ("knowledge::obsolescence_cost", "src/excess_obsolete.py"),
    ("knowledge::omnichannel_fulfillment", "src/order_fulfillment.py"),
    ("knowledge::perfect_order", "src/order_fulfillment.py"),
    ("knowledge::bounded_rationality", "src/org_friction.py"),
    ("knowledge::judgmental_adjustment", "src/org_friction.py"),
    ("knowledge::vollmann_drp", "src/drp.py"),
    ("knowledge::vollmann_finite_scheduling", "src/finite.py"),
    ("knowledge::vollmann_edd", "src/scheduling.py"),
    ("knowledge::vollmann_toc", "src/constraints.py"),
    ("knowledge::bottleneck", "src/constraints.py"),
    ("knowledge::theory_of_constraints", "src/constraints.py"),
    ("knowledge::vollmann_rop", "src/policies.py"),
    ("knowledge::supplier_relationship_management", "src/supplier_management.py"),
    ("kernatlasgraphify_kern_atlas_sombreros_scm_abc_xyz", "src/multi_criteria_classification.py"),
    ("kernatlasgraphify_kern_atlas_sombreros_scm_dea", "src/dea.py"),
    ("kernatlasgraphify_kern_atlas_sombreros_scm_mcdm", "src/mcdm.py"),
    ("kernatlasgraphify_kern_atlas_sombreros_scm_multi_echelon", "src/multi_echelon.py"),
    ("kernatlasgraphify_kern_atlas_sombreros_scm_learning_curve", "src/learning_curve.py"),
    ("kernatlasgraphify_kern_atlas_sombreros_scm_whatif", "src/whatif.py"),
    ("kernatlasgraphify_kern_atlas_sombreros_scm_slotting_affinity", "src/slotting_affinity.py"),
    ("kernatlasgraphify_kern_atlas_sombreros_scm_earned_value", "src/earned_value.py"),
    ("kernatlasgraphify_kern_atlas_sombreros_scm_data_quality", "src/data_quality.py"),
    ("kernatlasgraphify_kern_atlas_sombreros_scm_financial_kpis", "src/financial_kpis.py"),
    ("kernatlasgraphify_kern_atlas_sombreros_scm_supplier_scorecard", "src/supplier_scorecard.py"),
    ("kernatlasgraphify_kern_atlas_sombreros_scm_excess_obsolete", "src/excess_obsolete.py"),
    ("kernatlasgraphify_kern_atlas_sombreros_scm_space", "src/space.py"),
    ("kernatlasgraphify_kern_atlas_sombreros_scm_pricing_guardrails", "src/pricing_guardrails.py"),
    ("kernatlasgraphify_kern_atlas_sombreros_scm_reconciliation", "src/reconciliation.py"),
    ("kernatlasgraphify_kern_atlas_sombreros_scm_liquidation", "src/liquidation.py"),
    ("kernatlasgraphify_kern_atlas_sombreros_scm_sop", "src/sop.py"),
    ("kernatlasgraphify_kern_atlas_sombreros_scm_working_capital", "src/working_capital.py"),
    ("knowledge::scale_invariant_intraday_exposure_recovery", "src/intraday_censoring.py"),
    ("knowledge::kaplan_meier_lead_time_survival", "src/lead_time_survival.py"),
    ("knowledge::damped_weighted_inventory_position", "src/lead_time_survival.py"),
)


CURATED_NARVI_BRIDGES: tuple[dict[str, str], ...] = (
    {
        "scm_id": "knowledge::kingman_ggc",
        "relation": "GROUNDS_IN_THEORY",
        "narvi_id": "ISO_KINGMAN",
        "rationale": "Kingman G/G/c wait approximation is formalized as ISO_KINGMAN in Kern.",
    },
    {
        "scm_id": "knowledge::perishable_asset",
        "relation": "GROUNDS_IN_THEORY",
        "narvi_id": "ISO_DEGRADATION",
        "rationale": "Perishable decay kinetics map to ISO_DEGRADATION (Arrhenius/expiry).",
    },
    {
        "scm_id": "knowledge::drum_buffer_rope",
        "relation": "GROUNDS_IN_THEORY",
        "narvi_id": "ISO_DBR",
        "rationale": "Theory of Constraints DBR grounds the ISO_DBR mathematical isomorphism.",
    },
    {
        "scm_id": "knowledge::bullwhip_effect",
        "relation": "GROUNDS_IN_THEORY",
        "narvi_id": "MECH_BULLWHIP_CONTROL",
        "rationale": "Classical Bullwhip amplification grounds Kern's MECH_BULLWHIP_CONTROL.",
    },
    {
        "scm_id": "knowledge::inventory_record_accuracy",
        "relation": "GROUNDS_IN_THEORY",
        "narvi_id": "RECONCILIATION",
        "rationale": "IRA variance against physical count grounds Kern's reconciliation module.",
    },
    {
        "scm_id": "knowledge::economic_order_quantity",
        "relation": "EXPOSES_DEPLOYMENT_CHASM",
        "narvi_id": "PROBLEM_DECISION",
        "rationale": "Local MOQ/EOQ optimization destroys working capital if decoupled from flow physics.",
    },
    {
        "scm_id": "knowledge::material_requirements_planning",
        "relation": "EXPOSES_DEPLOYMENT_CHASM",
        "narvi_id": "PROBLEM_TRUTH",
        "rationale": "MRP assumes accurate ERP inventory records, which diverge from physical floor stock.",
    },
    {
        "scm_id": "knowledge::inventory_record_accuracy",
        "relation": "EXPOSES_DEPLOYMENT_CHASM",
        "narvi_id": "LAYER_SEMANTIC",
        "rationale": "Record inaccuracy arises partly from UoM and master-vs-pallet semantic seams.",
    },
    {
        "scm_id": "knowledge::port_congestion",
        "relation": "EXPOSES_DEPLOYMENT_CHASM",
        "narvi_id": "LAYER_PHYSICS",
        "rationale": "Queue saturation under high utilization triggers supercritical bypass pressure B >= 1.",
    },
    {
        "scm_id": "knowledge::judgmental_adjustment",
        "relation": "EXPOSES_DEPLOYMENT_CHASM",
        "narvi_id": "LAYER_INCENTIVE",
        "rationale": "Unlogged overrides and shift workarounds follow local incentives (s > p*F).",
    },
    {
        "scm_id": "knowledge::sales_incentive_alignment",
        "relation": "EXPOSES_DEPLOYMENT_CHASM",
        "narvi_id": "LAYER_INCENTIVE",
        "rationale": "Misaligned commercial incentives distort S&OP and induce period-end gaming.",
    },
    {
        "scm_id": "knowledge::inventory_record_accuracy",
        "relation": "CONSTRAINED_BY_NARVI_LAW",
        "narvi_id": "LAW_1",
        "rationale": "Transactional systems diverge from floor truth unless closed by edge sensing (L1).",
    },
    {
        "scm_id": "knowledge::working_capital",
        "relation": "CONSTRAINED_BY_NARVI_LAW",
        "narvi_id": "LAW_2",
        "rationale": "Capital and inventory conservation must hold strictly without LLM approximation (L2).",
    },
    {
        "scm_id": "knowledge::supplier_risk_tower",
        "relation": "CONSTRAINED_BY_NARVI_LAW",
        "narvi_id": "LAW_3",
        "rationale": "Early weak signals fail when middle management censors bad news (L3).",
    },
    {
        "scm_id": "knowledge::reorder_point",
        "relation": "CONSTRAINED_BY_NARVI_LAW",
        "narvi_id": "LAW_4",
        "rationale": "Automated purchase/replenishment writes require safe-staging and human sign-off (L4).",
    },
    {
        "scm_id": "kernatlasgraphify_kern_atlas_sombreros_scm_cycle_count",
        "relation": "CONSTRAINED_BY_NARVI_LAW",
        "narvi_id": "LAW_5",
        "rationale": "Physical cycle counting collapses if operators are penalized for exposing discrepancies (L5).",
    },
    {
        "scm_id": "knowledge::vollmann_erp",
        "relation": "EXPOSES_DEPLOYMENT_CHASM",
        "narvi_id": "STRANGLER_FIG",
        "rationale": "ERP keeps the accounting books while specialized modules replace seams incrementally.",
    },
    {
        "scm_id": "knowledge::change_management",
        "relation": "GROUNDS_IN_THEORY",
        "narvi_id": "GEMBA_UX",
        "rationale": "Sustainable adoption requires making the compliant floor path cheaper than the shortcut.",
    },
    {
        "scm_id": "knowledge::building_trust",
        "relation": "GROUNDS_IN_THEORY",
        "narvi_id": "GEMBA_TIME_DIVIDEND",
        "rationale": "Reinvesting freed shift hours into frontline stewardship builds trust without coercive surveillance.",
    },
    {
        "scm_id": "knowledge::supply_chain_vulnerability",
        "relation": "EXPOSES_DEPLOYMENT_CHASM",
        "narvi_id": "RED_TEAM_SOCIOTECH",
        "rationale": "Hidden shift incentives and siloed vulnerabilities must be red-teamed prior to go-live.",
    },
    {
        "scm_id": "knowledge::supply_chain_orchestration",
        "relation": "CONSTRAINED_BY_NARVI_LAW",
        "narvi_id": "GUARDRAIL_LADDER",
        "rationale": "Autonomous cross-echelon orchestration climbs guardrail rungs only on verified evidence.",
    },
    {
        "scm_id": "knowledge::vollmann_tightly_coupled_jit",
        "relation": "EXPOSES_DEPLOYMENT_CHASM",
        "narvi_id": "STING",
        "rationale": "Tightly coupled zero-buffer lines amplify misplaced friction into supercritical queues (detected by STING).",
    },
    {
        "scm_id": "knowledge::cold_chain_condition_monitoring",
        "relation": "GROUNDS_IN_THEORY",
        "narvi_id": "DOM_HEALTH",
        "rationale": "Cold-chain thermal condition monitoring grounds healthcare/pharma perishable distribution safety.",
    },
    {
        "scm_id": "knowledge::medical_supply_chain_resilience",
        "relation": "GROUNDS_IN_THEORY",
        "narvi_id": "DOM_HEALTH",
        "rationale": "Medical supply resilience policies ground healthcare surge and critical inventory defense.",
    },
    {
        "scm_id": "knowledge::omnichannel_fulfillment",
        "relation": "GROUNDS_IN_THEORY",
        "narvi_id": "DOM_RETAIL",
        "rationale": "Omnichannel fulfillment synchronization grounds retail multi-channel allocation trade-offs.",
    },
    {
        "scm_id": "knowledge::predictive_maintenance",
        "relation": "GROUNDS_IN_THEORY",
        "narvi_id": "DOM_AERO",
        "rationale": "Predictive maintenance and MRO scheduling ground aerospace/critical-asset uptime reliability.",
    },
    {
        "scm_id": "knowledge::normal_accident_theory",
        "relation": "GROUNDS_IN_THEORY",
        "narvi_id": "LAW_5",
        "rationale": "Normal Accident Theory explains why tightly coupled sociotechnical systems require blame-free anomaly reporting (L5).",
    },
    {
        "scm_id": "knowledge::bounded_rationality",
        "relation": "EXPOSES_DEPLOYMENT_CHASM",
        "narvi_id": "ORG_FRICTION",
        "rationale": "Bounded rationality and local cognitive heuristics manifest as informal workarounds and organizational friction.",
    },
)


# ── Builder & Validation ─────────────────────────────────────────────────────

def _detect_cycle(node_ids: list[str], directed_edges: list[tuple[str, str]]) -> list[str] | None:
    adj: dict[str, list[str]] = defaultdict(list)
    for src, tgt in directed_edges:
        adj[src].append(tgt)
    state: dict[str, int] = {}

    def dfs(u: str, path: list[str]) -> list[str] | None:
        state[u] = 1
        for v in adj[u]:
            if state.get(v) == 1:
                return path[path.index(v) :] + [v]
            if state.get(v, 0) == 0:
                cyc = dfs(v, path + [v])
                if cyc is not None:
                    return cyc
        state[u] = 2
        return None

    for nid in node_ids:
        if state.get(nid, 0) == 0:
            cyc = dfs(nid, [nid])
            if cyc is not None:
                return cyc
    return None


def build_ontology_artifact(books_graph: dict[str, Any]) -> dict[str, Any]:
    """Build the complete SCM ontology artifact dict from books_graph (read-only)."""
    raw_nodes = books_graph.get("nodes", [])
    classifications: dict[str, dict[str, Any]] = {}
    class_counts: dict[str, int] = defaultdict(int)
    method_counts: dict[str, int] = defaultdict(int)

    for node in sorted(raw_nodes, key=lambda n: n.get("id", "")):
        nid = node.get("id")
        if not nid:
            continue
        cls, method = classify_node(node)
        classifications[nid] = {
            "scm_class": cls,
            "method": method,
            "label": node.get("label", nid),
            "file_type": node.get("file_type"),
            "community": node.get("community"),
        }
        class_counts[cls] += 1
        method_counts[method] += 1

    implementations = [
        {"scm_id": scm_id, "module": mod}
        for scm_id, mod in CURATED_KERN_IMPLEMENTATIONS
    ]

    return {
        "meta": {
            "version": SCM_ONTOLOGY_VERSION,
            "source_graph": "knowledge/scm-books/graph.json",
            "total_nodes_classified": len(classifications),
            "curated_backbone_nodes": len(CURATED_CLASSES),
            "backbone_edges": len(CURATED_EDGES),
            "kern_implementations": len(implementations),
            "narvi_bridges": len(CURATED_NARVI_BRIDGES),
            "class_counts": dict(sorted(class_counts.items())),
            "method_counts": dict(sorted(method_counts.items())),
        },
        "classes": sorted(SCM_CLASSES),
        "relation_catalog": {
            rel: sorted([f"{s} -> {t}" for s, t in pairs])
            for rel, pairs in sorted(SCM_CATALOG.items())
        },
        "node_classifications": classifications,
        "edges": [dict(e) for e in CURATED_EDGES],
        "implementations": implementations,
        "narvi_bridges": [dict(b) for b in CURATED_NARVI_BRIDGES],
    }


def _validate_classifications(
    classifications: dict[str, Any],
    books_node_ids: set[str] | None,
) -> list[str]:
    errors: list[str] = []
    for nid, info in classifications.items():
        cls = info.get("scm_class")
        if cls not in SCM_CLASSES:
            errors.append(f"node {nid}: invalid scm_class {cls!r}")
    if books_node_ids is not None:
        classified_ids = set(classifications)
        missing = sorted(books_node_ids - classified_ids)
        extra = sorted(classified_ids - books_node_ids)
        if missing:
            errors.append(f"unclassified books nodes ({len(missing)}): {missing[:5]}")
        if extra:
            errors.append(f"unknown classified nodes not in books graph ({len(extra)}): {extra[:5]}")
    return errors


def _validate_single_edge(
    idx: int,
    edge: dict[str, Any],
    classifications: dict[str, Any],
    seen_edges: set[tuple[str, str, str]],
    seen_tradeoffs: set[tuple[str, str]],
    part_of_pairs: list[tuple[str, str]],
    causes_pairs: list[tuple[str, str]],
) -> list[str]:
    errors: list[str] = []
    src = edge.get("source", "")
    rel = edge.get("relation", "")
    tgt = edge.get("target", "")
    rat = (edge.get("rationale") or "").strip()

    if src not in classifications:
        return [f"edge[{idx}]: unknown source {src!r}"]
    if tgt not in classifications:
        return [f"edge[{idx}]: unknown target {tgt!r}"]
    if rel not in SCM_CATALOG:
        return [f"edge[{idx}]: unknown relation {rel!r}"]

    s_cls = classifications[src].get("scm_class")
    t_cls = classifications[tgt].get("scm_class")
    if (s_cls, t_cls) not in SCM_CATALOG[rel]:
        errors.append(f"edge[{idx}]: invalid signature ({s_cls}, {rel}, {t_cls}) for {src} -> {tgt}")

    key = (src, rel, tgt)
    if key in seen_edges:
        errors.append(f"edge[{idx}]: duplicate edge {key}")
    seen_edges.add(key)

    if rel in ("PART_OF", "CAUSES"):
        if src == tgt:
            errors.append(f"edge[{idx}]: self-loop forbidden in {rel}: {src}")
        (part_of_pairs if rel == "PART_OF" else causes_pairs).append((src, tgt))
    elif rel == "TRADES_OFF_WITH":
        if src == tgt:
            errors.append(f"edge[{idx}]: self-tradeoff forbidden on {src}")
        if not rat:
            errors.append(f"edge[{idx}]: TRADES_OFF_WITH requires non-empty rationale ({src} <-> {tgt})")
        unordered = tuple(sorted((src, tgt)))
        if unordered in seen_tradeoffs:
            errors.append(f"edge[{idx}]: duplicate symmetric trade-off {unordered}")
        seen_tradeoffs.add(unordered)
    elif rel == "ASSUMES" and not rat:
        errors.append(f"edge[{idx}]: ASSUMES requires non-empty rationale ({src} -> {tgt})")
    return errors


def _validate_edges(edges: list[dict[str, Any]], classifications: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    seen_edges: set[tuple[str, str, str]] = set()
    seen_tradeoffs: set[tuple[str, str]] = set()
    part_of_pairs: list[tuple[str, str]] = []
    causes_pairs: list[tuple[str, str]] = []

    for idx, edge in enumerate(edges):
        errors.extend(
            _validate_single_edge(
                idx, edge, classifications, seen_edges, seen_tradeoffs, part_of_pairs, causes_pairs
            )
        )

    all_ids = sorted(classifications)
    for rel_name, pairs in (("PART_OF", part_of_pairs), ("CAUSES", causes_pairs)):
        cyc = _detect_cycle(all_ids, pairs)
        if cyc is not None:
            errors.append(f"cycle detected in {rel_name}: {' -> '.join(cyc)}")
    return errors


def _validate_implementations(
    items: list[dict[str, Any]],
    classifications: dict[str, Any],
    repo_root: Path | None,
) -> list[str]:
    errors: list[str] = []
    seen_impls: set[tuple[str, str]] = set()
    for idx, item in enumerate(items):
        scm_id = item.get("scm_id", "")
        mod = item.get("module", "")
        if scm_id not in classifications:
            errors.append(f"impl[{idx}]: unknown scm_id {scm_id!r}")
            continue
        cls = classifications[scm_id].get("scm_class")
        if cls not in SCM_IMPLEMENTABLE_CLASSES:
            errors.append(f"impl[{idx}]: class {cls!r} cannot be implemented ({scm_id})")
        if not mod:
            errors.append(f"impl[{idx}]: empty module path for {scm_id}")
        elif repo_root is not None and not (repo_root / mod).is_file():
            errors.append(f"impl[{idx}]: missing Kern module on disk: {mod}")
        pair = (scm_id, mod)
        if pair in seen_impls:
            errors.append(f"impl[{idx}]: duplicate implementation {pair}")
        seen_impls.add(pair)
    return errors


def _validate_bridges(
    bridges: list[dict[str, Any]],
    classifications: dict[str, Any],
    narvi_ids: set[str] | None,
) -> list[str]:
    errors: list[str] = []
    seen_bridges: set[tuple[str, str, str]] = set()
    for idx, b in enumerate(bridges):
        scm_id = b.get("scm_id", "")
        rel = b.get("relation", "")
        narvi_id = b.get("narvi_id", "")
        if scm_id not in classifications:
            errors.append(f"bridge[{idx}]: unknown scm_id {scm_id!r}")
        if rel not in NARVI_BRIDGE_RELATIONS:
            errors.append(f"bridge[{idx}]: invalid relation {rel!r}")
        if not narvi_id:
            errors.append(f"bridge[{idx}]: empty narvi_id")
        elif narvi_ids is not None and narvi_id not in narvi_ids:
            errors.append(f"bridge[{idx}]: unknown narvi_id {narvi_id!r}")
        if not (b.get("rationale") or "").strip():
            errors.append(f"bridge[{idx}]: empty rationale")
        bkey = (scm_id, rel, narvi_id)
        if bkey in seen_bridges:
            errors.append(f"bridge[{idx}]: duplicate bridge {bkey}")
        seen_bridges.add(bkey)
    return errors


def validate_ontology(
    data: dict[str, Any],
    books_node_ids: set[str] | None = None,
    repo_root: Path | None = None,
    narvi_ids: set[str] | None = None,
) -> list[str]:
    """Closed-world formal validator. Empty list == valid."""
    classifications = data.get("node_classifications", {})
    if not isinstance(classifications, dict):
        return ["node_classifications must be a dict"]

    errors: list[str] = []
    errors.extend(_validate_classifications(classifications, books_node_ids))
    errors.extend(_validate_edges(data.get("edges", []), classifications))
    errors.extend(_validate_implementations(data.get("implementations", []), classifications, repo_root))
    errors.extend(_validate_bridges(data.get("narvi_bridges", []), classifications, narvi_ids))
    return errors


# ── Read-only Query & Reasoning Surface ──────────────────────────────────────

@dataclass(frozen=True)
class ScmTradeoff:
    other_id: str
    other_label: str
    other_class: str
    rationale: str


@dataclass(frozen=True)
class ScmAssumption:
    target_id: str
    target_label: str
    target_class: str
    rationale: str


@dataclass(frozen=True)
class ScmNarviBridge:
    relation: str
    narvi_id: str
    rationale: str


@dataclass(frozen=True)
class ScmDiagnosis:
    pathology_id: str
    pathology_label: str
    causes: tuple[str, ...]
    measured_by: tuple[str, ...]
    mitigated_by: tuple[str, ...]
    mitigation_tradeoffs: dict[str, tuple[ScmTradeoff, ...]]
    fragile_assumptions: dict[str, tuple[ScmAssumption, ...]]
    kern_modules: tuple[str, ...]
    narvi_links: tuple[ScmNarviBridge, ...]


class ScmOntology:
    """Read-only deductive query engine over scm_ontology.json."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data
        self._nodes: dict[str, dict[str, Any]] = data.get("node_classifications", {})
        self._edges: list[dict[str, str]] = data.get("edges", [])
        self._impls: dict[str, list[str]] = defaultdict(list)
        for item in data.get("implementations", []):
            self._impls[item["scm_id"]].append(item["module"])
        self._bridges: dict[str, list[ScmNarviBridge]] = defaultdict(list)
        for b in data.get("narvi_bridges", []):
            self._bridges[b["scm_id"]].append(
                ScmNarviBridge(b["relation"], b["narvi_id"], b.get("rationale", ""))
            )
        self._bare_index: dict[str, str] = {}
        for nid in self._nodes:
            bare = nid.split("::", 1)[1] if "::" in nid else nid
            if bare not in self._bare_index or nid.startswith("knowledge::"):
                self._bare_index[bare] = nid

        # Precompute PART_OF parents (child -> transitive parents including self)
        self._part_parents: dict[str, set[str]] = defaultdict(set)
        for e in self._edges:
            if e["relation"] == "PART_OF":
                self._part_parents[e["source"]].add(e["target"])

    @classmethod
    def from_file(cls, path: Path) -> ScmOntology:
        return cls(json.loads(path.read_text(encoding="utf-8")))

    def resolve_id(self, concept_id: str) -> str | None:
        if concept_id in self._nodes:
            return concept_id
        if f"knowledge::{concept_id}" in self._nodes:
            return f"knowledge::{concept_id}"
        return self._bare_index.get(concept_id)

    def class_of(self, concept_id: str) -> str | None:
        nid = self.resolve_id(concept_id)
        return self._nodes[nid]["scm_class"] if nid else None

    def label_of(self, concept_id: str) -> str | None:
        nid = self.resolve_id(concept_id)
        return self._nodes[nid]["label"] if nid else None

    def _ancestors_and_self(self, nid: str) -> list[str]:
        seen = {nid}
        stack = [nid]
        order = [nid]
        while stack:
            cur = stack.pop()
            for parent in sorted(self._part_parents.get(cur, ())):
                if parent not in seen:
                    seen.add(parent)
                    stack.append(parent)
                    order.append(parent)
        return order

    def tradeoffs(self, concept_id: str) -> tuple[ScmTradeoff, ...]:
        nid = self.resolve_id(concept_id)
        if not nid:
            return ()
        out: list[ScmTradeoff] = []
        for e in self._edges:
            if e["relation"] != "TRADES_OFF_WITH":
                continue
            other = None
            if e["source"] == nid:
                other = e["target"]
            elif e["target"] == nid:
                other = e["source"]
            if other and other in self._nodes:
                info = self._nodes[other]
                out.append(
                    ScmTradeoff(
                        other_id=other,
                        other_label=info["label"],
                        other_class=info["scm_class"],
                        rationale=e.get("rationale", ""),
                    )
                )
        return tuple(sorted(out, key=lambda t: t.other_id))

    def assumptions_of(self, concept_id: str) -> tuple[ScmAssumption, ...]:
        nid = self.resolve_id(concept_id)
        if not nid:
            return ()
        out: list[ScmAssumption] = []
        for e in self._edges:
            if e["relation"] == "ASSUMES" and e["source"] == nid:
                tgt = e["target"]
                info = self._nodes[tgt]
                out.append(
                    ScmAssumption(
                        target_id=tgt,
                        target_label=info["label"],
                        target_class=info["scm_class"],
                        rationale=e.get("rationale", ""),
                    )
                )
        return tuple(sorted(out, key=lambda a: a.target_id))

    def assumptions_inherited(self, concept_id: str) -> tuple[ScmAssumption, ...]:
        """Direct ASSUMES plus assumptions inherited from PART_OF+ ancestors."""
        nid = self.resolve_id(concept_id)
        if not nid:
            return ()
        seen: dict[str, ScmAssumption] = {}
        for anc in self._ancestors_and_self(nid):
            for assump in self.assumptions_of(anc):
                seen.setdefault(assump.target_id, assump)
        return tuple(sorted(seen.values(), key=lambda a: a.target_id))

    def mitigations_for(self, pathology_id: str) -> tuple[str, ...]:
        """Direct mitigations plus mitigations inherited from PART_OF+ super-pathologies."""
        nid = self.resolve_id(pathology_id)
        if not nid:
            return ()
        targets = set(self._ancestors_and_self(nid))
        levers = {
            e["source"]
            for e in self._edges
            if e["relation"] == "MITIGATES" and e["target"] in targets
        }
        return tuple(sorted(levers))

    def kern_modules_for(self, concept_id: str) -> tuple[str, ...]:
        nid = self.resolve_id(concept_id)
        if not nid:
            return ()
        return tuple(sorted(dict.fromkeys(self._impls.get(nid, ()))))

    def narvi_links(self, concept_id: str) -> tuple[ScmNarviBridge, ...]:
        nid = self.resolve_id(concept_id)
        if not nid:
            return ()
        return tuple(self._bridges.get(nid, ()))

    def diagnose(self, pathology_id: str) -> ScmDiagnosis | None:
        nid = self.resolve_id(pathology_id)
        if not nid or self._nodes[nid]["scm_class"] != "Pathology":
            return None
        causes = tuple(
            sorted({e["source"] for e in self._edges if e["relation"] == "CAUSES" and e["target"] == nid})
        )
        measured_by = tuple(
            sorted({e["source"] for e in self._edges if e["relation"] == "MEASURES" and e["target"] == nid})
        )
        mitigated_by = self.mitigations_for(nid)
        mitigation_tradeoffs: dict[str, tuple[ScmTradeoff, ...]] = {}
        fragile_assumptions: dict[str, tuple[ScmAssumption, ...]] = {}
        kern_mods: set[str] = set()
        narvi_all: list[ScmNarviBridge] = []
        for anc in self._ancestors_and_self(nid):
            kern_mods.update(self.kern_modules_for(anc))
            narvi_all.extend(self.narvi_links(anc))

        for m_id in mitigated_by:
            tos = self.tradeoffs(m_id)
            if tos:
                mitigation_tradeoffs[m_id] = tos
            assumps = self.assumptions_of(m_id)
            if assumps:
                fragile_assumptions[m_id] = assumps
            kern_mods.update(self.kern_modules_for(m_id))
            narvi_all.extend(self.narvi_links(m_id))

        dedup_narvi = tuple(dict.fromkeys(narvi_all))
        return ScmDiagnosis(
            pathology_id=nid,
            pathology_label=self._nodes[nid]["label"],
            causes=causes,
            measured_by=measured_by,
            mitigated_by=mitigated_by,
            mitigation_tradeoffs=mitigation_tradeoffs,
            fragile_assumptions=fragile_assumptions,
            kern_modules=tuple(sorted(kern_mods)),
            narvi_links=dedup_narvi,
        )
