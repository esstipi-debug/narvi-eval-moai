"""Oraculo 1 (spec tronco seccion 5.1): contrato de conservacion, estatico (AST) + en ejecucion.

Recorre por ``ast`` ``src/trunk/`` y ``src/negotiation/`` y por registro
(``scm_agent.tools.build_default_registry()``) toda capacidad que EMITE una decision sobre
``Q``, ``LT``, ``DPO``, ``MOQ``, ``promo`` o ``budget``, y falla mecanicamente si:

1. su contrato no pasa por el tronco: no retorna ``CoupledDecisionDossier`` ni lo recibe,
   ni llama a ``evaluate_intent`` / ``OperationalConstraintDAG`` (directa o
   transitivamente dentro del modulo);
2. un dossier trae menos de 7 ``LawVerdict`` o no cubre exactamente ``ALL_LAWS`` en orden;
3. un ``LawVerdict(status="NOT_EVALUABLE")`` trae ``missing_columns == ()``,
   ``risk_if_skipped == ""`` o ``metric_value is not None`` -- sea en el codigo fuente
   (literal en la llamada) o en un dossier real emitido en ejecucion.

**Que cuenta como "emitir una decision".** Una funcion publica que construye la salida
que un humano o un sistema ejecuta: ``GuidedOutcome`` (``as_options``/``as_handoff``/
``as_executed``/``escalate``), ``HandoffPacket``, un ``Changeset`` (``stage``) o una tarjeta
de mesa (``NegotiationTableOutcome``), Y que recibe un insumo de decision (cantidades,
ofertas, plan de adjudicacion, MOQ, DPO, lead time, promo, presupuesto). Los sub-solvers
puros (MILP, Shapley, Cachon) devuelven numeros y no son puntos de entrada: los consume
la mesa, que si lo es.

**La frontera humana.** La funcion que APLICA un ``Changeset`` con ``Approval`` firmada
(``apply(..., approval=...)``) es el limite T15-T19, no una decision del motor: queda
exenta del requisito 1 solo si exige un parametro ``approval``.
"""

from __future__ import annotations

import ast
import itertools
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from src.trunk.dag import TOPOLOGICAL_ORDERS, OperationalConstraintDAG
from src.trunk.types import (
    ALL_LAWS,
    VALID_INTENT_KINDS,
    CoupledDecisionDossier,
    LawVerdict,
    PerturbationIntent,
)
from src.trunk.world_state import (
    CanonicalWorldState,
    CashWeekRecord,
    DockFlowRecord,
    GovernanceRecord,
    SkuRecord,
    SupplierContractRecord,
    WarehouseSpaceRecord,
)

WT = Path(__file__).resolve().parents[1]
PACKAGES = (WT / "src" / "trunk", WT / "src" / "negotiation")

SPEC_LAWS = (
    "L1_MASA_FISICA",
    "L2_TIEMPO_COBERTURA",
    "L3_ESPACIO_M3",
    "L4_ABSORCION_ENTROPIA",
    "L5_COLAS_BYPASS",
    "L6_CAJA_SEMANAL",
    "L7_INCENTIVOS_AUTORIDAD",
)

EMITTER_CALLS = frozenset({
    "as_options", "as_handoff", "as_executed", "escalate", "HandoffPacket", "GuidedOutcome",
    "stage", "Changeset", "NegotiationTableOutcome",
})
EMITTER_RETURNS = ("GuidedOutcome", "Changeset", "NegotiationTableOutcome", "CoupledDecisionDossier",
                   "ApplyResult")
COUPLING_NAMES = frozenset({"evaluate_intent", "OperationalConstraintDAG", "CoupledDecisionDossier"})
DECISION_TOKENS = ("qty", "quantity", "demand_units", "order", "bid", "award", "moq", "dpo", "lead_time",
                   "promo", "budget", "cash_cap", "intent", "allocation")
LLM_MODULES = ("openai", "anthropic", "google.generativeai", "nosilo_core.llm", "litellm", "langchain")


# ------------------------------------------------------------------------- AST


def _modules() -> list[Path]:
    out = []
    for pkg in PACKAGES:
        assert pkg.is_dir(), f"falta el paquete {pkg}"
        out.extend(sorted(p for p in pkg.glob("*.py")))
    return out


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _functions(tree: ast.Module) -> list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    """(nombre calificado, nodo) de funciones de modulo y metodos de clase."""
    out = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.append((node.name, node))
        elif isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    out.append((f"{node.name}.{sub.name}", sub))
    return out


def _call_name(call: ast.Call) -> str | None:
    f = call.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        return f.attr
    return None


def _names_in(node: ast.AST) -> set[str]:
    out: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            out.add(sub.id)
        elif isinstance(sub, ast.Attribute):
            out.add(sub.attr)
        elif isinstance(sub, ast.Constant) and isinstance(sub.value, str) and sub.value in COUPLING_NAMES:
            out.add(sub.value)  # anotaciones diferidas como cadena
    return out


def _annotation_text(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    parts = [ast.unparse(fn.returns)] if fn.returns is not None else []
    for a in itertools.chain(fn.args.posonlyargs, fn.args.args, fn.args.kwonlyargs):
        if a.annotation is not None:
            parts.append(ast.unparse(a.annotation))
    return " ".join(parts)


def _param_names(fn) -> list[str]:
    return [a.arg for a in itertools.chain(fn.args.posonlyargs, fn.args.args, fn.args.kwonlyargs)]


def _is_emitter(fn) -> bool:
    ret = ast.unparse(fn.returns) if fn.returns is not None else ""
    if any(tok in ret for tok in EMITTER_RETURNS):
        return True
    return any(isinstance(n, ast.Call) and _call_name(n) in EMITTER_CALLS for n in ast.walk(fn))


def _takes_decision_input(fn) -> bool:
    text = " ".join(_param_names(fn)).lower() + " " + _annotation_text(fn).lower()
    return any(tok in text for tok in DECISION_TOKENS)


def _is_human_boundary(fn) -> bool:
    calls_apply = any(isinstance(n, ast.Call) and _call_name(n) == "apply" for n in ast.walk(fn))
    return calls_apply and "approval" in _param_names(fn)


def _coupled_set(tree: ast.Module) -> set[str]:
    """Funciones del modulo acopladas al tronco, cerradas transitivamente por llamadas internas."""
    funcs = dict(_functions(tree))
    short = {q.split(".")[-1]: q for q in funcs}
    coupled = {q for q, fn in funcs.items() if COUPLING_NAMES & _names_in(fn)}
    changed = True
    while changed:
        changed = False
        for q, fn in funcs.items():
            if q in coupled:
                continue
            callees = {_call_name(n) for n in ast.walk(fn) if isinstance(n, ast.Call)}
            if any(short.get(c) in coupled for c in callees if c):
                coupled.add(q)
                changed = True
    return coupled


def decision_entrypoints() -> list[tuple[str, str, bool, bool]]:
    """(modulo, funcion, acoplada, frontera_humana) de cada punto de entrada de decision."""
    out = []
    for path in _modules():
        tree = _parse(path)
        coupled = _coupled_set(tree)
        for qual, fn in _functions(tree):
            if fn.name.startswith("_"):
                continue
            if not (_is_emitter(fn) and _takes_decision_input(fn)):
                continue
            out.append((path.relative_to(WT).as_posix(), qual, qual in coupled, _is_human_boundary(fn)))
    return out


def test_all_laws_literal_is_exactly_the_spec_tuple_in_canonical_order():
    tree = _parse(WT / "src" / "trunk" / "types.py")
    found = None
    for node in tree.body:
        targets = []
        if isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            value = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target.id]
            value = node.value
        if "ALL_LAWS" in targets:
            found = ast.literal_eval(value)
    assert found == SPEC_LAWS
    assert ALL_LAWS == SPEC_LAWS


def test_decision_entrypoints_exist_in_both_packages():
    eps = decision_entrypoints()
    mods = {m for m, *_ in eps}
    assert "src/trunk/dag.py" in mods, eps
    assert "src/trunk/adapters.py" in mods, eps
    assert any(m.startswith("src/negotiation/") for m in mods), eps
    assert ("src/negotiation/mesa.py", "prepare_negotiation_table", True, False) in eps, eps
    for adapter_fn in (
        "evaluate_sop_integrated_plan",
        "evaluate_hat_decision",
        "evaluate_compra_paths_coupled",
        "evaluate_negotiation_coupled",
    ):
        assert ("src/trunk/adapters.py", adapter_fn, True, False) in eps, (adapter_fn, eps)


def _has_llm_call(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    """Return any forbidden LLM call/attribute references inside a single function AST."""
    forbidden = frozenset({"narrative_rewrite", "_narrative", "provider"})
    hits: list[str] = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Name) and node.id in forbidden:
            hits.append(node.id)
        elif isinstance(node, ast.Attribute) and node.attr in forbidden:
            hits.append(node.attr)
    return hits


def test_orchestrator_run_coupled_is_ast_coupled_and_zero_llm():
    """Oracle 1 AST extension (Phase 2): Orchestrator.run_coupled MUST route through the 7-law DAG with 0 LLM."""
    orch_path = WT / "scm_agent" / "orchestrator.py"
    tree = _parse(orch_path)
    funcs = dict(_functions(tree))
    assert "Orchestrator.run_coupled" in funcs, "Orchestrator.run_coupled missing from scm_agent/orchestrator.py"
    fn = funcs["Orchestrator.run_coupled"]
    assert _is_emitter(fn), "Orchestrator.run_coupled must declare CoupledDecisionDossier output"
    assert _takes_decision_input(fn), "Orchestrator.run_coupled must accept a decision input (intent)"
    assert "Orchestrator.run_coupled" in _coupled_set(tree), (
        "Orchestrator.run_coupled is not coupled to OperationalConstraintDAG / evaluate_intent"
    )
    assert not _has_llm_call(fn), f"Orchestrator.run_coupled references LLM primitives: {_has_llm_call(fn)}"


def test_manifest_capabilities_are_valid_ast_coupled_and_complete():
    """Oracle 1 AST + Manifest contract (Phase 3): single source of truth eliminates manual mirror drift."""
    from nosilo_core.writeback import TIER_IRREVERSIBLE
    from src.trunk.manifest import COUPLED_CAPABILITY_MANIFEST, validate_manifest

    assert validate_manifest() == []
    assert len(COUPLED_CAPABILITY_MANIFEST) >= 9

    registered_eps: set[tuple[str, str]] = set()
    for spec in COUPLED_CAPABILITY_MANIFEST:
        assert spec.required_laws == SPEC_LAWS, spec.capability_id
        if spec.risk_tier == TIER_IRREVERSIBLE:
            assert spec.autonomy_tier != "T1", spec.capability_id

        rel_path = spec.entrypoint_module.replace(".", "/") + ".py"
        src_path = WT / rel_path
        assert src_path.is_file(), f"{spec.capability_id}: missing source file {rel_path}"
        tree = _parse(src_path)
        funcs = dict(_functions(tree))
        assert spec.entrypoint_callable in funcs, (
            f"{spec.capability_id}: {spec.entrypoint_callable} not found in {rel_path}"
        )
        coupled = _coupled_set(tree)
        assert spec.entrypoint_callable in coupled, (
            f"{spec.capability_id}: {rel_path}::{spec.entrypoint_callable} is not AST-coupled to the 7-law trunk"
        )
        llm_hits = _has_llm_call(funcs[spec.entrypoint_callable])
        assert not llm_hits, f"{spec.capability_id}: forbidden LLM refs {llm_hits}"
        registered_eps.add((rel_path, spec.entrypoint_callable))

    # Bidirectional anti-drift: every coupled non-human decision entrypoint in trunk/negotiation + run_coupled
    # MUST be declared in COUPLED_CAPABILITY_MANIFEST.
    expected_eps = {
        (m, f) for m, f, coupled, human in decision_entrypoints() if coupled and not human
    }
    expected_eps.add(("scm_agent/orchestrator.py", "Orchestrator.run_coupled"))
    unregistered = expected_eps - registered_eps
    assert not unregistered, (
        f"coupled decision entrypoints missing from src/trunk/manifest.py: {sorted(unregistered)}"
    )


def test_every_decision_entrypoint_is_coupled_to_the_trunk():
    """Requisito 1: nada decide Q/LT/DPO/MOQ/promo/budget sin pasar por las 7 leyes."""
    uncoupled = [(m, f) for m, f, coupled, human in decision_entrypoints() if not coupled and not human]
    assert not uncoupled, (
        "puntos de entrada que emiten una decision sin CoupledDecisionDossier / evaluate_intent: "
        f"{uncoupled}"
    )


def test_human_boundary_functions_require_an_approval_parameter():
    for m, f, coupled, human in decision_entrypoints():
        if human:
            assert not coupled or True  # la frontera puede o no tocar el dossier
            tree = _parse(WT / m)
            fn = dict(_functions(tree))[f]
            assert "approval" in _param_names(fn), (m, f)


def _literal_kw(call: ast.Call, name: str):
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    return None


def test_no_not_evaluable_verdict_literal_carries_a_value_or_omits_columns_or_risk():
    """Requisito 3, en el fuente: toda llamada ``LawVerdict(status="NOT_EVALUABLE", ...)``."""
    offenders = []
    seen = 0
    for path in _modules():
        for node in ast.walk(_parse(path)):
            if not (isinstance(node, ast.Call) and _call_name(node) == "LawVerdict"):
                continue
            status = _literal_kw(node, "status")
            if not (isinstance(status, ast.Constant) and status.value == "NOT_EVALUABLE"):
                continue
            seen += 1
            where = f"{path.relative_to(WT).as_posix()}:{node.lineno}"
            metric = _literal_kw(node, "metric_value")
            if metric is None or not (isinstance(metric, ast.Constant) and metric.value is None):
                offenders.append((where, "metric_value no es None literal"))
            cols = _literal_kw(node, "missing_columns")
            if cols is None or (isinstance(cols, (ast.Tuple, ast.List)) and not cols.elts):
                offenders.append((where, "missing_columns vacio u omitido"))
            risk = _literal_kw(node, "risk_if_skipped")
            if risk is None or (isinstance(risk, ast.Constant) and not str(risk.value).strip()):
                offenders.append((where, "risk_if_skipped vacio u omitido"))
    assert seen >= 7, f"solo {seen} construcciones NOT_EVALUABLE encontradas: el escaneo no esta mirando las leyes"
    assert not offenders, offenders


def test_zero_llm_imports_in_trunk_and_negotiation_math():
    offenders = []
    for path in _modules():
        for node in ast.walk(_parse(path)):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for n in names:
                if any(n == m or n.startswith(m + ".") for m in LLM_MODULES):
                    offenders.append((path.name, n))
    assert not offenders, offenders


def test_registry_tools_wired_to_trunk_or_negotiation_are_coupled():
    """Por registro: las 60 tools siguen ahi (aditivo) y toda tool que delegue en
    ``src.trunk`` / ``src.negotiation`` lo hace por un punto de entrada acoplado."""
    from scm_agent.tools import build_default_registry

    tools = build_default_registry().list()
    assert len(tools) == 61
    coupled_eps = {(m, f.split(".")[-1]) for m, f, c, _ in decision_entrypoints() if c}
    for tool in tools:
        for fn in (tool.prepare, tool.run, tool.options):
            mod = getattr(fn, "__module__", "") or ""
            if mod.startswith(("src.trunk", "src.negotiation")):
                rel = mod.replace(".", "/") + ".py"
                assert (rel, fn.__name__) in coupled_eps, (tool.key, mod, fn.__name__)


# ---------------------------------------------------------------------- en ejecucion


def _full_state() -> CanonicalWorldState:
    """Un estado con los cinco dominios cargados: todas las leyes tienen insumo."""
    return CanonicalWorldState.from_records(
        skus=[
            SkuRecord(sku_id="A", book_on_hand=120.0, on_order=0.0, daily_demand=40.0, demand_std_daily=6.0,
                      reorder_point=200.0, days_since_last_sale=0.0, unit_cost_e6=10_000_000,
                      list_price_e6=16_000_000, shelf_life_days=21.0, physical_count_qty=118.0),
            SkuRecord(sku_id="B", book_on_hand=900.0, on_order=0.0, daily_demand=1.5, days_since_last_sale=210.0,
                      unit_cost_e6=12_000_000, list_price_e6=18_000_000, physical_count_qty=900.0),
        ],
        suppliers=[
            SupplierContractRecord(sku_id=s, supplier_id=f"SUP-{s}", agreed_price_e6=10_000_000, moq=100.0,
                                   order_multiple=10.0, dpo_days=30, payment_terms_source="stated",
                                   lead_time_measured_mean=5.0, lead_time_std=1.0, lead_time_p90=6.0,
                                   lead_time_declared=4.0, kraljic_quadrant="leverage", capacity_units=5000.0,
                                   qualified_alternates=3, switching_cost_e6=500_000_000)
            for s in ("A", "B")
        ],
        warehouse_spaces=[WarehouseSpaceRecord(location_id="WH-1", used_volume_m3=880.0, available_volume_m3=1000.0,
                                               overflow_3pl_cost_m3_day_e6=965_400)],
        sku_volumes_m3={"A": 0.15, "B": 0.05},
        dock_flows=[DockFlowRecord(location_id="WH-1", arrival_rate_lambda=120.0, exception_prob_pe=0.16,
                                   service_rate_h=16.0, staff_n=2, cv_arrival=1.0, cv_service=1.0)],
        cash_weeks=[CashWeekRecord(week_index=w, committed_outflow_week_e6=1_000_000_000,
                                   cash_cap_week_e6=8_000_000_000) for w in range(14)],
        budget_cap_total_e6=50_000_000_000,
        wacc_annual="0.12",
        governance=GovernanceRecord(hat_thresholds={"comprador": 0.10, "planner": 0.05, "cfo": 0.10,
                                                    "comercial": 0.05, "transporte": 0.10, "merma": 0.05},
                                    incentive_scheme="tco_aligned"),
    )


def _two_csv_state() -> CanonicalWorldState:
    from src.simworld.coupled_shocks import level0_two_csv_state

    return level0_two_csv_state()


INTENT_DELTAS = {
    "negotiation": {"order_qty": 1680, "moq_qty": 1680, "unit_price_e6": 9_000_000},
    "replenishment": {"order_qty": 300},
    "promo_markdown": {"demand_lift_pct": Decimal("0.4")},
    "lead_time_shock": {"lead_time_delta_days": 14},
    "cash_cut": {"cash_cap_cut_pct": Decimal("0.25"), "order_qty": 300},
    "freight_consolidation": {"trucks_consolidated": 4},
}


def _assert_dossier_contract(dossier, where: str) -> None:
    assert isinstance(dossier, CoupledDecisionDossier), where
    assert len(dossier.verdicts) == 7, where
    assert tuple(v.law_id for v in dossier.verdicts) == ALL_LAWS, where
    assert set(dossier.evaluation_order) == set(ALL_LAWS), where
    assert dossier.conservation_delta_e6 == 0, where
    for v in dossier.verdicts:
        if v.status == "NOT_EVALUABLE":
            assert v.metric_value is None, (where, v.law_id)
            assert v.missing_columns and all(c.strip() for c in v.missing_columns), (where, v.law_id)
            assert v.risk_if_skipped.strip(), (where, v.law_id)
        else:
            assert v.status in ("PASSED", "VIOLATIONS"), (where, v.law_id)
            assert v.metric_value is not None and v.metric_value.is_finite(), (where, v.law_id)


def test_every_intent_kind_has_a_topological_order_over_the_seven_laws():
    assert set(TOPOLOGICAL_ORDERS) == set(VALID_INTENT_KINDS)
    for kind, order in TOPOLOGICAL_ORDERS.items():
        assert len(order) == 7 and set(order) == set(ALL_LAWS), kind


@pytest.mark.parametrize("kind", VALID_INTENT_KINDS)
@pytest.mark.parametrize("state_name", ["full", "two_csv"])
def test_runtime_dossier_contract_every_kind_full_and_degraded(kind, state_name):
    state = _full_state() if state_name == "full" else _two_csv_state()
    skus = tuple(s for i, s in enumerate(state.skus.sku_ids) if bool(state.skus.has_book_on_hand[i]))
    intent = PerturbationIntent(kind=kind, sku_ids=skus, proposed_delta=dict(INTENT_DELTAS[kind]))
    _assert_dossier_contract(OperationalConstraintDAG().evaluate_intent(state, intent), f"{kind}/{state_name}")


MASKS = (
    ("skus", "has_cycle_count"), ("skus", "has_book_bias"), ("skus", "has_shelf_life"), ("skus", "has_on_order"),
    ("skus", "has_daily_demand"), ("skus", "has_unit_cost"), ("suppliers", "has_lead_time_measured"),
    ("suppliers", "has_lead_time_p90"), ("suppliers", "has_lead_time_std"), ("suppliers", "has_dpo"),
    ("space", "has_unit_volume"), ("space", "has_available_volume"), ("dock", "has_arrival_rate"),
    ("dock", "has_staff_n"), ("cash", "has_cash_cap_week"), ("cash", "has_committed_outflow"),
    ("governance", "has_hat_thresholds"), ("governance", "has_incentive_scheme"),
)


@pytest.mark.parametrize("view,mask", MASKS)
def test_switching_off_any_mask_never_breaks_the_contract(view, mask):
    state = _full_state().with_mask_disabled(view, mask)
    dag = OperationalConstraintDAG()
    for kind in VALID_INTENT_KINDS:
        intent = PerturbationIntent(kind=kind, sku_ids=("A", "B"), proposed_delta=dict(INTENT_DELTAS[kind]))
        _assert_dossier_contract(dag.evaluate_intent(state, intent), f"{view}.{mask}/{kind}")


def test_not_evaluable_with_a_value_or_without_columns_or_risk_cannot_be_built():
    with pytest.raises((ValueError, TypeError)):
        LawVerdict("L3_ESPACIO_M3", "NOT_EVALUABLE", "no_medido", Decimal("0.0"), None, ("unit_volume_m3",), "riesgo")
    with pytest.raises((ValueError, TypeError)):
        LawVerdict("L3_ESPACIO_M3", "NOT_EVALUABLE", "no_medido", None, None, (), "riesgo")
    with pytest.raises((ValueError, TypeError)):
        LawVerdict("L3_ESPACIO_M3", "NOT_EVALUABLE", "no_medido", None, None, ("unit_volume_m3",), "  ")
    with pytest.raises((ValueError, TypeError)):
        LawVerdict("L3_ESPACIO_M3", "PASSED", "medido", None, None)


def test_a_dossier_with_six_laws_or_out_of_order_cannot_be_built():
    state = _full_state()
    dossier = OperationalConstraintDAG().evaluate_intent(
        state, PerturbationIntent(kind="replenishment", sku_ids=("A",), proposed_delta={"order_qty": 300}))
    with pytest.raises((ValueError, TypeError)):
        replace(dossier, verdicts=dossier.verdicts[:6])
    with pytest.raises((ValueError, TypeError)):
        replace(dossier, verdicts=tuple(reversed(dossier.verdicts)))
    with pytest.raises((ValueError, TypeError)):
        replace(dossier, conservation_delta_e6=1)


def test_mesa_entrypoint_emits_a_full_dossier_at_runtime():
    """El punto de entrada de negociacion, llamado de verdad, sale con las 7 leyes."""
    from src.negotiation.contracts import NegotiationContext, PrivateReservationVault, TcoBid
    from src.negotiation.mesa import prepare_negotiation_table

    ctx = NegotiationContext(sku="A", kraljic_quadrant="leverage", qualified_alternates=3,
                             lead_time_source="measured", lead_time_std_days=Decimal("1"),
                             bypass_pressure_b=None, participants_include_horizontal_competitors=False)
    vault = PrivateReservationVault.create(sku="A", walk_away_tco_e6=11_000_000, batna_supplier_key="SUP-2",
                                           switching_cost_e6=500_000_000, minimum_dpo_days=30,
                                           salt="oracle-1-salt-0001")
    bids = [
        TcoBid(supplier_key=f"SUP-{i}", sku="A", unit_price_e6=p, landed_per_unit_e6=p, dpo_days=30, moq_units=10,
               order_multiple=10, capacity_units=5000, measured_lead_time_std_days=Decimal("1"),
               expected_spoilage_e6=None, kingman_queue_penalty_e6=None, switching_cost_e6=500_000_000,
               contains_untrusted_text=False)
        for i, p in ((1, 10_000_000), (2, 10_400_000))
    ]
    out = prepare_negotiation_table(context=ctx, vault=vault, bids=bids, demand_units=300, world_state=_full_state())
    assert out.dossier is not None
    _assert_dossier_contract(out.dossier, "mesa.prepare_negotiation_table")
    assert out.guided_outcome.status != "executed"


def test_award_staging_refuses_a_plan_that_never_went_through_the_trunk():
    """Requisito 1 en ejecucion: un ``AwardPlan`` armado a mano, sin dossier, no se escenifica."""
    import inspect

    from nosilo_core.writeback import InMemoryStore
    from src.negotiation import mesa
    from src.negotiation.contracts import AwardPlan, SupplierAllocation

    sig = inspect.signature(mesa.stage_award_changeset)
    plan = AwardPlan(
        sku="A", demand_units=300,
        allocations=(SupplierAllocation("SUP-1", "A", 300, True, 10_000_000, 3_000_000_000, 0, 0, 0, False, 4),),
        total_allocated_units=300, volume_conservation_delta=0, total_tco_e6=3_000_000_000,
        monetary_conservation_delta_e6=0, feasible=True, status="OPTIMAL",
    )
    with pytest.raises((ValueError, TypeError, PermissionError)):
        mesa.stage_award_changeset(InMemoryStore(), plan)
    assert any(
        "dossier" in name or "outcome" in name for name in sig.parameters
    ), f"stage_award_changeset{sig} no recibe el dossier/outcome del tronco"
